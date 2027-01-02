// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"time"
)

// DeviceAuthorizationPrompt is what a person needs to approve a device sign-in
// (authorization.device.DeviceAuthorizationPrompt): the code to enter and the
// page to enter it on. VerificationURIComplete is "" when the server sent
// none. The device code itself stays unexported.
type DeviceAuthorizationPrompt struct {
	UserCode                string
	VerificationURI         string
	VerificationURIComplete string
	ExpiresIn               int
	Interval                int
	deviceCode              string
}

// String never shows the device code.
func (p DeviceAuthorizationPrompt) String() string {
	return fmt.Sprintf("DeviceAuthorizationPrompt(user_code=%q, verification_uri=%q, expires_in=%d, interval=%d)",
		p.UserCode, p.VerificationURI, p.ExpiresIn, p.Interval)
}

// GoString never shows the device code.
func (p DeviceAuthorizationPrompt) GoString() string { return p.String() }

// DevicePresenter shows a device prompt to the person. An error it returns
// ends the sign-in with that error, as a raising Python presenter does.
type DevicePresenter func(DeviceAuthorizationPrompt) error

// PrintDeviceAuthorization is the connection-hub command line's device
// presenter: the verification URL, the code, and the direct URL when there is
// one, written to w.
func PrintDeviceAuthorization(w io.Writer) DevicePresenter {
	return func(prompt DeviceAuthorizationPrompt) error {
		text := "Open this verification URL in a browser on any device:\n" + prompt.VerificationURI + "\n" +
			"Enter this code:\n" + prompt.UserCode + "\n"
		if prompt.VerificationURIComplete != "" {
			text += "Direct verification URL:\n" + prompt.VerificationURIComplete + "\n"
		}
		_, err := io.WriteString(w, text)
		return err
	}
}

func deviceInvalid(code string) error {
	return authorizationError(code, "The device authorization response is invalid.")
}

// deviceRequiredText is device._required_text.
func deviceRequiredText(value any, code string, maximum int) (string, error) {
	candidate := ""
	if pyTruthy(value) {
		candidate = pyStrip(pyStr(value))
	}
	bad := candidate == "" || runeLen(candidate) > maximum
	for _, r := range candidate {
		if r < 0x20 || r == 0x7f {
			bad = true
		}
	}
	if bad {
		return "", deviceInvalid(code)
	}
	return candidate, nil
}

// boundedPositiveInt is device._bounded_positive_int.
func boundedPositiveInt(value any, code string, defaultValue, maximum int64) (int, error) {
	if value == nil && defaultValue > 0 {
		return int(defaultValue), nil
	}
	if _, isBool := value.(bool); isBool {
		return 0, deviceInvalid(code)
	}
	result, ok := pyInt(value)
	if !ok || result < 1 || result > maximum {
		return 0, deviceInvalid(code)
	}
	return int(result), nil
}

// deviceAuthorizationPromptFromMapping is DeviceAuthorizationPrompt.from_mapping.
func deviceAuthorizationPromptFromMapping(value map[string]any) (DeviceAuthorizationPrompt, error) {
	var none DeviceAuthorizationPrompt
	if value == nil {
		return none, authorizationError("oauth_device_response_invalid", "The device authorization response is invalid.")
	}
	completeRaw := ""
	if raw := value["verification_uri_complete"]; pyTruthy(raw) {
		completeRaw = pyStrip(pyStr(raw))
	}
	deviceCode, err := deviceRequiredText(value["device_code"], "oauth_device_code_missing", 65536)
	if err != nil {
		return none, err
	}
	userCode, err := deviceRequiredText(value["user_code"], "oauth_user_code_missing", 128)
	if err != nil {
		return none, err
	}
	verification, err := validateWebURL(value["verification_uri"], "oauth_verification_uri_invalid", true, false)
	if err != nil {
		return none, err
	}
	complete := ""
	if completeRaw != "" {
		if complete, err = validateWebURL(completeRaw, "oauth_verification_uri_invalid", true, false); err != nil {
			return none, err
		}
	}
	expiresIn, err := boundedPositiveInt(value["expires_in"], "oauth_device_expiry_invalid", 0, 86_400)
	if err != nil {
		return none, err
	}
	interval, err := boundedPositiveInt(value["interval"], "oauth_device_interval_invalid", 5, 300)
	if err != nil {
		return none, err
	}
	return DeviceAuthorizationPrompt{UserCode: userCode, VerificationURI: verification, VerificationURIComplete: complete,
		ExpiresIn: expiresIn, Interval: interval, deviceCode: deviceCode}, nil
}

// deviceRefusals maps a token endpoint's device error to the caller's code.
var deviceRefusals = map[string]string{
	"access_denied":                         "oauth_device_access_denied",
	"expired_token":                         "oauth_device_expired",
	"device_code_replayed":                  "oauth_device_replayed",
	"device_client_mismatch":                "oauth_device_client_mismatch",
	"device_card_mismatch":                  "oauth_device_card_mismatch",
	"device_card_revision_conflict":         "oauth_device_card_revision_conflict",
	"card_continuity_required":              "oauth_device_card_continuity_required",
	"device_authorization_restart_required": "oauth_device_authorization_restart_required",
}

func deviceExpired() error {
	return authorizationError("oauth_device_expired", "The device authorization request expired before approval.")
}

// deviceClock is the device flow's sleep and monotonic clock (seconds), so a
// test can run the polling without waiting.
type deviceClock struct {
	sleep     func(ctx context.Context, seconds float64) error
	monotonic func() float64
}

var processStart = time.Now()

func realDeviceClock() deviceClock {
	return deviceClock{
		sleep: func(ctx context.Context, seconds float64) error {
			timer := time.NewTimer(time.Duration(seconds * float64(time.Second)))
			defer timer.Stop()
			select {
			case <-timer.C:
				return nil
			case <-ctx.Done():
				return ctx.Err()
			}
		},
		monotonic: func() float64 { return time.Since(processStart).Seconds() },
	}
}

// maxAwayWaitSeconds: while the server is away the client asks less and less
// often, up to this wait (RFC 8628, section 3.5).
const maxAwayWaitSeconds = 30.0

// A person who needs longer than a minute isn't asked after every few seconds:
// servers count these calls by the hour too.
const (
	patientAfterSeconds    = 60.0
	patientIntervalSeconds = 10.0
)

// serverAway is device._server_away: a poll got no answer from the token
// endpoint itself: the connection failed, or a gateway answered for a server
// that restarts or asks for fewer calls (429). It decides nothing about the
// request, which the server still holds, so the client goes on asking, less and
// less often, until the request expires.
func serverAway(e *Error) bool {
	switch e.HTTPStatus {
	case 429, 502, 503, 504:
		return true
	case 0:
		kind, _ := e.Details["failure_kind"].(string)
		return kind != ""
	}
	return false
}

// pollDeviceToken is the polling loop of DeviceAuthorizationFlow.authorize_discovered:
// wait the interval, ask, and continue on authorization_pending, five seconds
// longer on slow_down, and less and less often while the server is away, until
// a token, a refusal or the deadline. timeout < 0 means none (Python's
// timeout_seconds=None).
func pollDeviceToken(ctx context.Context, clock deviceClock, prompt DeviceAuthorizationPrompt, started, timeoutSeconds float64,
	exchange func(context.Context) (OAuthTokenSet, error)) (OAuthTokenSet, error) {
	interval := float64(prompt.Interval)
	pace := func() float64 {
		if clock.monotonic()-started >= patientAfterSeconds {
			return math.Max(interval, patientIntervalSeconds)
		}
		return interval
	}
	wait := pace()
	deadline := started + float64(prompt.ExpiresIn)
	if timeoutSeconds >= 0 {
		deadline = math.Min(deadline, clock.monotonic()+math.Max(1.0, timeoutSeconds))
	}
	for {
		remaining := deadline - clock.monotonic()
		if remaining <= 0 {
			return OAuthTokenSet{}, deviceExpired()
		}
		if err := clock.sleep(ctx, math.Min(wait, remaining)); err != nil {
			return OAuthTokenSet{}, err
		}
		if clock.monotonic() >= deadline {
			return OAuthTokenSet{}, deviceExpired()
		}
		pollContext, cancel := context.WithTimeout(ctx, time.Duration((deadline-clock.monotonic())*float64(time.Second)))
		token, err := exchange(pollContext)
		expired := errors.Is(pollContext.Err(), context.DeadlineExceeded) || clock.monotonic() >= deadline
		cancel()
		if ctx.Err() != nil {
			return OAuthTokenSet{}, ctx.Err()
		}
		if expired {
			return OAuthTokenSet{}, deviceExpired()
		}
		if err == nil {
			return token, nil
		}
		e, ok := AsError(err)
		if !ok {
			return OAuthTokenSet{}, err
		}
		oauthError, _ := e.Details["oauth_error"].(string)
		if oauthError == "" && serverAway(e) {
			// A 429 that names its wait is asked again exactly then, never sooner than the usual pace.
			if e.HTTPStatus == 429 && e.RetryAfterSeconds != nil && *e.RetryAfterSeconds > 0 {
				wait = math.Max(pace(), float64(*e.RetryAfterSeconds))
			} else {
				wait = math.Min(wait*2, math.Max(pace(), maxAwayWaitSeconds))
			}
			continue
		}
		switch oauthError {
		case "authorization_pending":
			wait = pace()
			continue
		case "slow_down":
			interval += 5
			wait = pace()
			continue
		}
		if code, refused := deviceRefusals[oauthError]; refused {
			message := "The device authorization request was refused."
			if oauthError == "device_authorization_restart_required" {
				message = "Token issuance failed after approval; restart device authorization."
			}
			return OAuthTokenSet{}, authorizationError(code, message)
		}
		return OAuthTokenSet{}, err
	}
}

// oauthGrant is BrowserAuthorizationGrant and DeviceAuthorizationGrant.
type oauthGrant struct {
	protectedResourceMetadataURL string
	resource                     protectedResourceMetadata
	server                       authorizationServerMetadata
	registration                 oauthClientRegistration
	token                        OAuthTokenSet
}

type deviceAuthorization struct {
	protectedResourceMetadataURL string
	resource                     protectedResourceMetadata
	server                       authorizationServerMetadata
	authorizationResource        string
	scope                        string
	registration                 registrationRequest
	requestedAccessID            string
	continuityRefreshToken       string
	succession                   *successionProof
	presenter                    DevicePresenter
	timeoutSeconds               float64
	wait                         *signInWait
}

// authorizeDevice is DeviceAuthorizationFlow.authorize_discovered.
func (c *oauthClient) authorizeDevice(ctx context.Context, clock deviceClock, request deviceAuthorization) (oauthGrant, error) {
	server := request.server
	if !server.SupportsDeviceAuthorization || server.DeviceAuthorizationEndpoint == "" {
		return oauthGrant{}, authorizationError("oauth_device_authorization_unsupported", "The authorization server does not support device login.")
	}
	registration, err := askPatiently(ctx, request.wait, false, func(ctx context.Context) (oauthClientRegistration, error) {
		return c.registerDeviceClient(ctx, server, request.registration)
	})
	if err != nil {
		return oauthGrant{}, err
	}
	prompt, err := askPatiently(ctx, request.wait, false, func(ctx context.Context) (DeviceAuthorizationPrompt, error) {
		return c.requestDeviceAuthorization(ctx, server, registration, deviceAuthorizationRequest{
			resource: request.authorizationResource, scope: request.scope,
			requestedAccessID: request.requestedAccessID, continuityRefreshToken: request.continuityRefreshToken,
			succession: request.succession,
		})
	})
	if err != nil {
		return oauthGrant{}, err
	}
	started := clock.monotonic()
	if err := request.presenter(prompt); err != nil {
		return oauthGrant{}, err
	}
	token, err := pollDeviceToken(ctx, clock, prompt, started, request.timeoutSeconds, func(ctx context.Context) (OAuthTokenSet, error) {
		return c.exchangeDeviceCode(ctx, server, registration, prompt.deviceCode, request.scope)
	})
	if err != nil {
		return oauthGrant{}, err
	}
	return oauthGrant{protectedResourceMetadataURL: request.protectedResourceMetadataURL, resource: request.resource,
		server: server, registration: registration, token: token}, nil
}
