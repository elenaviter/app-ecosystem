// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

// These tests read ../testdata/signin.json, written by
// ../conformance/signin_fixtures.py from the Python caller. Every token, code
// and secret in it is made up.

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// recordedCall is one OAuth request as the Python fixture's recording
// transport saw it: get_json, post_json or post_form, its URL and payload.
type recordedCall struct {
	Kind    string         `json:"kind"`
	URL     string         `json:"url"`
	Payload map[string]any `json:"payload"`
}

// scriptedOAuth is an http.RoundTripper that records each OAuth request and
// answers it from a script, in process: no request leaves the test.
type scriptedOAuth struct {
	mu     sync.Mutex
	calls  []recordedCall
	answer func(call recordedCall) (int, any)
}

func (s *scriptedOAuth) RoundTrip(request *http.Request) (*http.Response, error) {
	call := recordedCall{URL: request.URL.String()}
	switch {
	case request.Method == http.MethodGet:
		call.Kind = "get_json"
	case strings.HasPrefix(request.Header.Get("Content-Type"), "application/json"):
		call.Kind = "post_json"
		body, _ := io.ReadAll(request.Body)
		decoded, _ := decodeJSON(body)
		call.Payload, _ = decoded.(map[string]any)
	default:
		call.Kind = "post_form"
		body, _ := io.ReadAll(request.Body)
		pairs, _ := pyParseQSL(string(body), true, false, 0)
		call.Payload = map[string]any{}
		for _, pair := range pairs {
			call.Payload[pair[0]] = pair[1]
		}
	}
	s.mu.Lock()
	s.calls = append(s.calls, call)
	s.mu.Unlock()
	status, body := 200, any(map[string]any{})
	if s.answer != nil {
		status, body = s.answer(call)
	}
	encoded, _ := json.Marshal(body)
	return &http.Response{StatusCode: status, Status: http.StatusText(status), Header: http.Header{"Content-Type": {"application/json"}},
		Body: io.NopCloser(bytes.NewReader(encoded)), ContentLength: int64(len(encoded)), Request: request}, nil
}

func scriptedClient(script *scriptedOAuth, now int64) *oauthClient {
	return &oauthClient{transport: &oauthTransport{client: &http.Client{Transport: script}},
		now: func() time.Time { return time.Unix(now, 0) }}
}

func TestSigninPKCE(t *testing.T) {
	var fixture struct {
		Pkce struct {
			Challenges []struct {
				Verifier  string `json:"verifier"`
				Challenge string `json:"challenge"`
			} `json:"challenges"`
			Generated struct {
				VerifierLength  int `json:"verifier_length"`
				StateLength     int `json:"state_length"`
				ChallengeLength int `json:"challenge_length"`
			} `json:"generated"`
		} `json:"pkce"`
	}
	loadFixture(t, "signin.json", &fixture)
	for _, c := range fixture.Pkce.Challenges {
		if got := CodeChallenge(c.Verifier); got != c.Challenge {
			t.Errorf("CodeChallenge(%q) = %q, want %q", c.Verifier, got, c.Challenge)
		}
	}
	generated, err := GeneratePKCE()
	if err != nil {
		t.Fatal(err)
	}
	want := fixture.Pkce.Generated
	if len(generated.codeVerifier) != want.VerifierLength || len(generated.State) != want.StateLength ||
		len(generated.CodeChallenge) != want.ChallengeLength {
		t.Errorf("generated lengths %d/%d/%d, want %d/%d/%d", len(generated.codeVerifier), len(generated.State),
			len(generated.CodeChallenge), want.VerifierLength, want.StateLength, want.ChallengeLength)
	}
	if CodeChallenge(generated.codeVerifier) != generated.CodeChallenge {
		t.Errorf("the generated challenge is not the verifier's")
	}
	if strings.Contains(generated.String(), generated.codeVerifier) {
		t.Errorf("PKCEParameters.String shows the verifier")
	}
}

func TestSigninQuery(t *testing.T) {
	var fixture struct {
		Query struct {
			ParseQSL []struct {
				Qs        string     `json:"qs"`
				KeepBlank bool       `json:"keep_blank"`
				Strict    bool       `json:"strict"`
				MaxFields int        `json:"max_fields"`
				Value     [][]string `json:"value"`
				Error     string     `json:"error"`
			} `json:"parse_qsl"`
			Unquote []struct {
				Input string `json:"input"`
				Value string `json:"value"`
			} `json:"unquote"`
			URLEncode []struct {
				Pairs [][]string `json:"pairs"`
				Value string     `json:"value"`
			} `json:"urlencode"`
		} `json:"query"`
	}
	loadFixture(t, "signin.json", &fixture)
	for _, c := range fixture.Query.ParseQSL {
		got, err := pyParseQSL(c.Qs, c.KeepBlank, c.Strict, c.MaxFields)
		label := c.Qs
		if c.Error != "" {
			if err == nil {
				t.Errorf("parse_qsl(%q, keep=%v strict=%v max=%d): want ValueError, got %v", label, c.KeepBlank, c.Strict, c.MaxFields, got)
			}
			continue
		}
		if err != nil {
			t.Errorf("parse_qsl(%q, keep=%v strict=%v max=%d): %v", label, c.KeepBlank, c.Strict, c.MaxFields, err)
			continue
		}
		pairs := make([][]string, 0, len(got))
		for _, pair := range got {
			pairs = append(pairs, []string{pair[0], pair[1]})
		}
		if !jsonEqual(c.Value, pairs) {
			t.Errorf("parse_qsl(%q, keep=%v strict=%v max=%d) = %q, want %q", label, c.KeepBlank, c.Strict, c.MaxFields, pairs, c.Value)
		}
	}
	for _, c := range fixture.Query.Unquote {
		if got := pyUnquote(c.Input); got != c.Value {
			t.Errorf("unquote(%q) = %q, want %q", c.Input, got, c.Value)
		}
	}
	for _, c := range fixture.Query.URLEncode {
		pairs := make([][2]string, 0, len(c.Pairs))
		for _, pair := range c.Pairs {
			pairs = append(pairs, [2]string{pair[0], pair[1]})
		}
		if got := pyURLEncode(pairs); got != c.Value {
			t.Errorf("urlencode(%q) = %q, want %q", c.Pairs, got, c.Value)
		}
	}
}

func serverView(server authorizationServerMetadata) map[string]any {
	scopes := server.ScopesSupported
	if scopes == nil {
		scopes = []string{}
	}
	return map[string]any{
		"issuer": server.Issuer, "authorization_endpoint": server.AuthorizationEndpoint,
		"token_endpoint": server.TokenEndpoint, "registration_endpoint": server.RegistrationEndpoint,
		"revocation_endpoint": server.RevocationEndpoint, "scopes_supported": scopes,
		"supports_refresh":                       server.SupportsRefresh,
		"authorization_response_issuer_required": server.AuthorizationResponseIssuerRequired,
		"client_id_metadata_document_supported":  server.ClientIDMetadataDocumentSupported,
		"device_authorization_endpoint":          server.DeviceAuthorizationEndpoint,
		"supports_device_authorization":          server.SupportsDeviceAuthorization,
	}
}

// fixtureGoodServer is signin_fixtures.GOOD_SERVER.
func fixtureGoodServer() map[string]any {
	return map[string]any{
		"issuer": "https://hub.example/", "authorization_endpoint": "https://hub.example/authorize",
		"token_endpoint": "https://hub.example/oauth/token", "revocation_endpoint": "https://hub.example/oauth/revoke",
		"registration_endpoint":                          "https://hub.example/oauth/register",
		"grant_types_supported":                          []any{"authorization_code", "refresh_token", deviceGrantType},
		"device_authorization_endpoint":                  "https://hub.example/oauth/device",
		"response_types_supported":                       []any{"code"},
		"code_challenge_methods_supported":               []any{"S256"},
		"token_endpoint_auth_methods_supported":          []any{"none"},
		"scopes_supported":                               []any{"mcp:tools", "mcp:admin"},
		"authorization_response_iss_parameter_supported": true,
		"client_id_metadata_document_supported":          true,
	}
}

// sameCalls compares recorded calls, none and an empty list alike.
func sameCalls(want, got []recordedCall) bool {
	if len(want) == 0 && len(got) == 0 {
		return true
	}
	return jsonEqual(want, got)
}

func TestSigninServerMetadata(t *testing.T) {
	var fixture struct {
		ServerMetadata []struct {
			Payload        map[string]any `json:"payload"`
			ExpectedIssuer string         `json:"expected_issuer"`
			outcomeCase
		} `json:"server_metadata"`
	}
	loadFixture(t, "signin.json", &fixture)
	for index, c := range fixture.ServerMetadata {
		server, err := authorizationServerFromMapping(c.Payload, c.ExpectedIssuer)
		var got any
		if err == nil {
			got = serverView(server)
		}
		checkOutcome(t, "server metadata case "+itoa(index), c.outcomeCase, got, err)
	}
}

func itoa(value int) string {
	b, _ := json.Marshal(value)
	return string(b)
}

func registrationView(registration oauthClientRegistration) map[string]any {
	return map[string]any{"client_id": registration.ClientID, "redirect_uris": registration.RedirectURIs,
		"token_endpoint_auth_method": registration.TokenEndpointAuthMethod, "source": registration.Source,
		"client_metadata_url": registration.ClientMetadataURL}
}

// signinServer is the fixture's authorization server metadata, as the
// Python case built it from its payload.
func signinServer(t *testing.T, payload map[string]any) authorizationServerMetadata {
	t.Helper()
	server, err := authorizationServerFromMapping(payload, "https://hub.example")
	if err != nil {
		t.Fatalf("fixture server: %v", err)
	}
	return server
}

func TestSigninRegistration(t *testing.T) {
	var fixture struct {
		Registration []struct {
			Name        string         `json:"name"`
			Server      map[string]any `json:"server"`
			Options     map[string]any `json:"options"`
			RedirectURI string         `json:"redirect_uri"`
			Calls       []recordedCall `json:"calls"`
			outcomeCase
		} `json:"registration"`
	}
	loadFixture(t, "signin.json", &fixture)
	for _, c := range fixture.Registration {
		request := registrationRequest{redirectURI: c.RedirectURI, clientName: DefaultClientName}
		for key, value := range c.Options {
			switch key {
			case "client_name":
				request.clientName = value.(string)
			case "client_metadata":
				request.clientMetadata = value.(map[string]any)
			case "provisioned_client_id":
				request.provisionedClientID = value.(string)
			case "client_metadata_url":
				request.clientMetadataURL = value.(string)
			case "device_authorization":
				request.deviceAuthorization = value.(bool)
			case "redirect_uri":
				request.redirectURI = value.(string)
			default:
				t.Fatalf("%s: unknown option %s", c.Name, key)
			}
		}
		script := &scriptedOAuth{answer: func(call recordedCall) (int, any) {
			switch c.Name {
			case "registration_refused":
				return 400, map[string]any{"error": "invalid_client_metadata"}
			case "response_other_redirect":
				return 201, map[string]any{"client_id": "c", "redirect_uris": []any{"http://127.0.0.1:9/other"}}
			case "response_secret_method":
				return 201, map[string]any{"client_id": "c", "redirect_uris": []any{"http://127.0.0.1:8765/callback"},
					"token_endpoint_auth_method": "client_secret_basic"}
			case "response_no_client":
				return 201, map[string]any{"redirect_uris": []any{"http://127.0.0.1:8765/callback"}}
			case "response_remote_redirect":
				return 201, map[string]any{"client_id": "c", "redirect_uris": []any{"https://hub.example/cb"}}
			case "response_extra_redirects":
				return 201, map[string]any{"client_id": "c", "redirect_uris": []any{"http://localhost:1/x", "http://127.0.0.1:8765/callback"}}
			}
			return 201, map[string]any{"client_id": "client-dcr-1", "redirect_uris": call.Payload["redirect_uris"],
				"token_endpoint_auth_method": "none"}
		}}
		client := scriptedClient(script, 1_800_000_000)
		registration, err := client.registerNativeClient(context.Background(), signinServer(t, c.Server), request)
		var got any
		if err == nil {
			got = registrationView(registration)
		}
		checkOutcome(t, "registration "+c.Name, c.outcomeCase, got, err)
		if !sameCalls(c.Calls, script.calls) {
			t.Errorf("registration %s: calls %#v, want %#v", c.Name, script.calls, c.Calls)
		}
	}
}

func TestSigninRegistrationResponses(t *testing.T) {
	var fixture struct {
		Responses []struct {
			Response map[string]any `json:"response"`
			Expected string         `json:"expected"`
			outcomeCase
		} `json:"registration_responses"`
	}
	loadFixture(t, "signin.json", &fixture)
	for index, c := range fixture.Responses {
		registration, err := registrationFromMapping(c.Response, c.Expected)
		var got any
		if err == nil {
			got = registrationView(registration)
		}
		checkOutcome(t, "registration response "+itoa(index)+" for "+c.Expected, c.outcomeCase, got, err)
	}
}

var fixturePKCE = PKCEParameters{codeVerifier: "verifier-" + strings.Repeat("v", 40), CodeChallenge: "challenge-abc", State: "state-xyz"}

var fixtureRegistration = oauthClientRegistration{ClientID: "client-1", RedirectURIs: []string{"http://127.0.0.1:8765/callback"},
	TokenEndpointAuthMethod: "none", Source: "dcr"}

func TestSigninAuthorizationURL(t *testing.T) {
	var fixture struct {
		URLs []struct {
			Endpoint    string     `json:"endpoint"`
			Resource    string     `json:"resource"`
			Scope       string     `json:"scope"`
			RedirectURI string     `json:"redirect_uri"`
			Extra       [][]string `json:"extra"`
			outcomeCase
		} `json:"authorization_urls"`
	}
	loadFixture(t, "signin.json", &fixture)
	for index, c := range fixture.URLs {
		server := authorizationServerMetadata{Issuer: "https://hub.example", AuthorizationEndpoint: c.Endpoint,
			TokenEndpoint: "https://hub.example/oauth/token", SupportsRefresh: true}
		extra := make([][2]string, 0, len(c.Extra))
		for _, pair := range c.Extra {
			extra = append(extra, [2]string{pair[0], pair[1]})
		}
		value, err := authorizationURL(server, fixtureRegistration, c.RedirectURI, c.Resource, fixturePKCE, c.Scope, extra)
		var got any
		if err == nil {
			got = value
		}
		checkOutcome(t, "authorization URL case "+itoa(index), c.outcomeCase, got, err)
	}
}

var fixtureTokenResponse = map[string]any{"access_token": "access-1", "refresh_token": "refresh-1", "token_type": "Bearer",
	"expires_in": json.Number("3600"), "access_id": "acc_42", "card_kind": "agent"}

// formAnswer is the Python form cases' transport: the token response for the
// token endpoint, a device prompt for anything else.
func formAnswer(call recordedCall) (int, any) {
	if strings.Contains(call.URL, "token") {
		return 200, fixtureTokenResponse
	}
	return 200, map[string]any{"device_code": "device-1", "user_code": "ABCD", "verification_uri": "https://hub.example/device",
		"expires_in": 600}
}

func promptView(prompt DeviceAuthorizationPrompt) map[string]any {
	return map[string]any{"device_code": prompt.deviceCode, "user_code": prompt.UserCode,
		"verification_uri": prompt.VerificationURI, "verification_uri_complete": prompt.VerificationURIComplete,
		"expires_in": prompt.ExpiresIn, "interval": prompt.Interval}
}

func tokenView(t *testing.T, token OAuthTokenSet) any {
	t.Helper()
	encoded, err := token.ToSecretJSON()
	if err != nil {
		t.Fatalf("ToSecretJSON: %v", err)
	}
	return encoded
}

func TestSigninForms(t *testing.T) {
	type formCase struct {
		Calls []recordedCall `json:"calls"`
		outcomeCase
	}
	var fixture struct {
		Forms struct {
			ExchangeCode []struct {
				RedirectURI string `json:"redirect_uri"`
				Resource    string `json:"resource"`
				Code        string `json:"code"`
				Verifier    string `json:"verifier"`
				Scope       string `json:"scope"`
				formCase
			} `json:"exchange_code"`
			DeviceAuthorization []struct {
				Server     string `json:"server"`
				Resource   string `json:"resource"`
				Scope      string `json:"scope"`
				AccessID   string `json:"access_id"`
				Continuity string `json:"continuity"`
				formCase
			} `json:"device_authorization"`
			DeviceCode []struct {
				DeviceCode string `json:"device_code"`
				Scope      string `json:"scope"`
				formCase
			} `json:"device_code"`
			Revoke []struct {
				Server string `json:"server"`
				Token  string `json:"token"`
				Hint   string `json:"hint"`
				formCase
			} `json:"revoke"`
		} `json:"forms"`
	}
	loadFixture(t, "signin.json", &fixture)
	server := signinServer(t, fixtureGoodServer())
	noDevice := server
	noDevice.SupportsDeviceAuthorization, noDevice.DeviceAuthorizationEndpoint = false, ""
	noRevocation := server
	noRevocation.RevocationEndpoint = ""
	ctx := context.Background()
	check := func(label string, want formCase, script *scriptedOAuth, got any, err error) {
		t.Helper()
		checkOutcome(t, label, want.outcomeCase, got, err)
		if !sameCalls(want.Calls, script.calls) {
			t.Errorf("%s: calls %#v, want %#v", label, script.calls, want.Calls)
		}
	}
	for index, c := range fixture.Forms.ExchangeCode {
		script := &scriptedOAuth{answer: formAnswer}
		token, err := scriptedClient(script, 1_800_000_000).exchangeCode(ctx, server, fixtureRegistration, c.RedirectURI,
			c.Resource, c.Code, c.Verifier, c.Scope)
		var got any
		if err == nil {
			got = tokenView(t, token)
		}
		check("exchange_code case "+itoa(index), c.formCase, script, got, err)
	}
	for index, c := range fixture.Forms.DeviceAuthorization {
		metadata := server
		if c.Server != "device" {
			metadata = noDevice
		}
		script := &scriptedOAuth{answer: formAnswer}
		prompt, err := scriptedClient(script, 1_800_000_000).requestDeviceAuthorization(ctx, metadata, fixtureRegistration,
			deviceAuthorizationRequest{resource: c.Resource, scope: c.Scope, requestedAccessID: c.AccessID, continuityRefreshToken: c.Continuity})
		var got any
		if err == nil {
			got = promptView(prompt)
		}
		check("device authorization case "+itoa(index), c.formCase, script, got, err)
	}
	for index, c := range fixture.Forms.DeviceCode {
		script := &scriptedOAuth{answer: formAnswer}
		token, err := scriptedClient(script, 1_800_000_000).exchangeDeviceCode(ctx, server, fixtureRegistration, c.DeviceCode, c.Scope)
		var got any
		if err == nil {
			got = tokenView(t, token)
		}
		check("device code case "+itoa(index), c.formCase, script, got, err)
	}
	for index, c := range fixture.Forms.Revoke {
		metadata := server
		if c.Server != "server" {
			metadata = noRevocation
		}
		script := &scriptedOAuth{answer: formAnswer}
		err := scriptedClient(script, 1_800_000_000).revoke(ctx, metadata, fixtureRegistration, c.Token, c.Hint)
		check("revoke case "+itoa(index), c.formCase, script, nil, err)
	}
}

func TestSigninDevicePrompts(t *testing.T) {
	var fixture struct {
		Prompts []struct {
			Payload map[string]any `json:"payload"`
			outcomeCase
		} `json:"device_prompts"`
	}
	loadFixture(t, "signin.json", &fixture)
	for index, c := range fixture.Prompts {
		prompt, err := deviceAuthorizationPromptFromMapping(c.Payload)
		var got any
		if err == nil {
			got = promptView(prompt)
			if strings.Contains(prompt.String(), prompt.deviceCode) {
				t.Errorf("DeviceAuthorizationPrompt.String shows the device code")
			}
		}
		checkOutcome(t, "device prompt case "+itoa(index), c.outcomeCase, got, err)
	}
}

// fakeDeviceClock is a device clock that moves only when the flow sleeps.
type fakeDeviceClock struct {
	mu     sync.Mutex
	now    float64
	sleeps []float64
}

func (f *fakeDeviceClock) clock() deviceClock {
	return deviceClock{
		sleep: func(ctx context.Context, seconds float64) error {
			f.mu.Lock()
			defer f.mu.Unlock()
			f.sleeps = append(f.sleeps, seconds)
			f.now += seconds
			return ctx.Err()
		},
		monotonic: func() float64 {
			f.mu.Lock()
			defer f.mu.Unlock()
			return f.now
		},
	}
}

func TestSigninDevicePolling(t *testing.T) {
	var fixture struct {
		Polls []struct {
			Name      string    `json:"name"`
			ExpiresIn int       `json:"expires_in"`
			Interval  int       `json:"interval"`
			Timeout   float64   `json:"timeout"`
			Script    []string  `json:"script"`
			Sleeps    []float64 `json:"sleeps"`
			Exchanges int       `json:"exchanges"`
			Presented int       `json:"presented"`
			outcomeCase
		} `json:"device_polls"`
	}
	loadFixture(t, "signin.json", &fixture)
	for _, c := range fixture.Polls {
		// The Python case's client raises the token endpoint's refusal
		// directly, as _request_error builds it; so does this exchange.
		prompt, err := deviceAuthorizationPromptFromMapping(map[string]any{"device_code": "dev-1", "user_code": "ABCD",
			"verification_uri": "https://hub.example/device", "expires_in": json.Number(itoa(c.ExpiresIn)),
			"interval": json.Number(itoa(c.Interval))})
		if err != nil {
			t.Fatalf("device polling %s: prompt: %v", c.Name, err)
		}
		script := append([]string(nil), c.Script...)
		exchanges := 0
		exchange := func(context.Context) (OAuthTokenSet, error) {
			exchanges++
			step := "authorization_pending"
			if len(script) > 0 {
				step, script = script[0], script[1:]
			}
			failure := requestFailure{failureCode: "oauth_token_request_failed", method: "POST",
				endpoint: "https://hub.example/oauth/token", status: 400, serverReason: step, oauthError: step, requestID: "r1"}
			switch {
			case step == "ok":
				return OAuthTokenSetFromMapping(fixtureTokenResponse, "", "", 1_800_000_000)
			case strings.HasPrefix(step, "status:"):
				code, after, named := strings.Cut(strings.TrimPrefix(step, "status:"), ":")
				status, _ := strconv.Atoi(code)
				failure.status, failure.serverReason, failure.oauthError = status, "", ""
				if named { // status:429:25 names a wait of 25 seconds
					seconds, _ := strconv.Atoi(after)
					failure.retryAfter = &seconds
				}
			case step == "no_answer":
				failure.status, failure.serverReason, failure.oauthError, failure.failureKind = 0, "", "", "ConnectError"
			}
			return OAuthTokenSet{}, requestError(failure)
		}
		clock := &fakeDeviceClock{now: 1000}
		deviceClock := clock.clock()
		token, err := pollDeviceToken(context.Background(), deviceClock, prompt, deviceClock.monotonic(), c.Timeout, exchange)
		var got any
		if err == nil {
			got = tokenView(t, token)
		}
		checkOutcome(t, "device polling "+c.Name, c.outcomeCase, got, err)
		sleeps := clock.sleeps
		if sleeps == nil {
			sleeps = []float64{}
		}
		if !jsonEqual(c.Sleeps, sleeps) || exchanges != c.Exchanges || c.Presented != 1 {
			t.Errorf("device polling %s: sleeps %v exchanges %d, want %v %d (presented %d)", c.Name, sleeps, exchanges,
				c.Sleeps, c.Exchanges, c.Presented)
		}
	}
}

// TestSigninDeviceRestartOverHTTP: device_authorization_restart_required is
// not a registered token error code, so a token endpoint that answers it over
// HTTP gives oauth_token_request_failed, in Python as here.
func TestSigninDeviceRestartOverHTTP(t *testing.T) {
	server := signinServer(t, fixtureGoodServer())
	transport := &scriptedOAuth{answer: func(call recordedCall) (int, any) {
		switch {
		case strings.HasSuffix(call.URL, "/register"):
			return 201, map[string]any{"client_id": "client-1", "redirect_uris": call.Payload["redirect_uris"]}
		case strings.HasSuffix(call.URL, "/device"):
			return 200, map[string]any{"device_code": "dev-1", "user_code": "ABCD", "verification_uri": "https://hub.example/device",
				"expires_in": 600, "interval": 5}
		}
		return 400, map[string]any{"error": "device_authorization_restart_required"}
	}}
	clock := &fakeDeviceClock{}
	_, err := scriptedClient(transport, 1_800_000_000).authorizeDevice(context.Background(), clock.clock(), deviceAuthorization{
		server: server, registration: registrationRequest{clientName: DefaultClientName},
		presenter: func(DeviceAuthorizationPrompt) error { return nil }, timeoutSeconds: 300,
	})
	if CodeOf(err) != "oauth_token_request_failed" {
		t.Fatalf("want oauth_token_request_failed, got %v", err)
	}
}

func TestSigninTokenResponses(t *testing.T) {
	var fixture struct {
		Tokens []struct {
			Input        any    `json:"input"`
			DefaultScope string `json:"default_scope"`
			outcomeCase
		} `json:"token_responses"`
	}
	loadFixture(t, "signin.json", &fixture)
	for index, c := range fixture.Tokens {
		mapping, ok := c.Input.(map[string]any)
		if !ok {
			continue // a non-mapping is Python's AttributeError; Go's signature takes a mapping
		}
		token, err := OAuthTokenSetFromMapping(mapping, c.DefaultScope, "", 1_800_000_000)
		var got any
		if err == nil {
			got = tokenView(t, token)
		}
		checkOutcome(t, "token response case "+itoa(index), c.outcomeCase, got, err)
	}
}

func TestSigninFullCard(t *testing.T) {
	var fixture struct {
		FullCard []struct {
			Input map[string]any `json:"input"`
			Value bool           `json:"value"`
		} `json:"full_card"`
	}
	loadFixture(t, "signin.json", &fixture)
	for index, c := range fixture.FullCard {
		if got := clientUsesFullCardCatalog(c.Input); got != c.Value {
			t.Errorf("full card case %d (%v): %v, want %v", index, c.Input, got, c.Value)
		}
	}
}
