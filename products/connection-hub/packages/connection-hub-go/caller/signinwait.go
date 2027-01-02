// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"fmt"
	"math"
)

// Until the person has their link, nothing of a sign-in exists that a second
// try could harm. So a gateway that answers for a server that restarts (502,
// 503, 504) or asks for fewer calls (429) is asked again, as long as it says,
// within a budget shared by the steps of one sign-in. After the link,
// pollDeviceToken waits for the approval by its own rules.
const (
	signInWaitAtMost  = 60.0
	rateLimitAtMost   = 120.0
	signInFirstWait   = 2.0
	signInLongestWait = 10.0
	codeServerAway    = "oauth_server_away"
)

func awayStatus(status int) bool {
	return status == 429 || status == 502 || status == 503 || status == 504
}

// signInWait is sign_in_wait.SignInWait: the deadlines all steps of a
// sign-in up to its link share.
type signInWait struct {
	clock             deviceClock
	deadline          float64
	rateLimitDeadline float64
	told              func(status int, seconds float64)
}

func newSignInWait(clock deviceClock, told func(status int, seconds float64)) *signInWait {
	return &signInWait{clock: clock, deadline: clock.monotonic() + signInWaitAtMost, told: told}
}

// nextSignInWait is sign_in_wait.next_wait: the seconds until the next try
// after tries refused ones; false when it would come after the time is over.
func nextSignInWait(status int, retryAfter *int, tries int, remaining float64) (float64, bool) {
	wait := math.Min(signInFirstWait*math.Pow(2, float64(tries-1)), signInLongestWait)
	if status == 429 {
		wait = math.Min(5*math.Pow(2, float64(tries-1)), 30)
	}
	if retryAfter != nil && *retryAfter > 0 {
		wait = float64(*retryAfter)
	}
	return wait, wait <= remaining
}

// serverAwayError is sign_in_wait.server_away.
func serverAwayError(status int, retryAfter *int, details map[string]any) *Error {
	message := fmt.Sprintf("The server doesn't answer right now (HTTP %d). Nothing was changed. ", status)
	if status == 429 {
		message = "The server is still busy (HTTP 429). Nothing was changed. "
	}
	if retryAfter != nil && *retryAfter > 0 {
		message += fmt.Sprintf("Run the same command again in %d seconds.", *retryAfter)
	} else {
		message += "Run the same command again."
	}
	away := authorizationError(codeServerAway, message)
	away.HTTPStatus, away.RetryAfterSeconds = status, retryAfter
	away.Details = map[string]any{}
	for key, value := range details {
		away.Details[key] = value
	}
	away.Details["status"] = status
	if retryAfter != nil {
		away.Details["retry_after_seconds"] = *retryAfter
	}
	return away
}

// askPatiently is SignInWait.ask: the step, repeated while the server is away.
func askPatiently[T any](ctx context.Context, wait *signInWait, step func() (T, error)) (T, error) {
	if wait == nil {
		return step()
	}
	for tries := 1; ; tries++ {
		result, err := step()
		if err == nil {
			return result, nil
		}
		refused, ok := AsError(err)
		if !ok || !awayStatus(refused.HTTPStatus) {
			return result, err
		}
		now := wait.clock.monotonic()
		deadline := wait.deadline
		if refused.HTTPStatus == 429 {
			if wait.rateLimitDeadline == 0 {
				wait.rateLimitDeadline = now + rateLimitAtMost
			}
			deadline = wait.rateLimitDeadline
		}
		seconds, again := nextSignInWait(refused.HTTPStatus, refused.RetryAfterSeconds, tries, deadline-now)
		if !again {
			return result, serverAwayError(refused.HTTPStatus, refused.RetryAfterSeconds, refused.Details).withCause(err)
		}
		if wait.told != nil {
			wait.told(refused.HTTPStatus, seconds)
		}
		if err := wait.clock.sleep(ctx, seconds); err != nil {
			return result, err
		}
	}
}
