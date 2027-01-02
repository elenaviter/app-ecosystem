// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"testing"
	"time"
)

func TestSignInRetryRequestUsesTheRemainingBudget(t *testing.T) {
	clock := &fakeDeviceClock{}
	wait := newSignInWait(clock.clock(), nil)
	retryAfter := 65
	calls := 0
	_, err := askPatiently(context.Background(), wait, true, func(ctx context.Context) (string, error) {
		calls++
		if calls == 1 {
			return "", serverAwayError(429, &retryAfter, nil, false)
		}
		deadline, ok := ctx.Deadline()
		if !ok || time.Until(deadline) > 55*time.Second {
			t.Fatalf("retry exceeded the remaining budget: %v", deadline)
		}
		clock.now += 56
		return "late", nil
	})
	if refused, ok := AsError(err); !ok || refused.Code != codeServerAway || calls != 2 {
		t.Fatalf("a response after the deadline was accepted: %v after %d calls", err, calls)
	}
}

func TestDevicePollCannotFinishAfterTheCodeExpires(t *testing.T) {
	clock := &fakeDeviceClock{}
	_, err := pollDeviceToken(context.Background(), clock.clock(), DeviceAuthorizationPrompt{Interval: 5, ExpiresIn: 6},
		0, -1, func(ctx context.Context) (OAuthTokenSet, error) {
			deadline, ok := ctx.Deadline()
			if !ok || time.Until(deadline) > time.Second {
				t.Fatalf("poll exceeded the code lifetime: %v", deadline)
			}
			clock.now += 2
			return OAuthTokenSet{}, nil
		})
	if refused, ok := AsError(err); !ok || refused.Code != "oauth_device_expired" {
		t.Fatalf("a token received after expiry was accepted: %v", err)
	}
}

// The caller hears of each wait before it begins, and a cancelled sign-in
// doesn't wait on. What is asked again, when, and what is said at the end is
// in the shared cases (signin_flows.json).
func TestSignInWaitTellsAndStops(t *testing.T) {
	for _, cancelled := range []bool{false, true} {
		fake := newFakeAuthorizationServer(t)
		fake.use(flowScenario{Away: map[string][]string{"/mcp": {"503:7", "502"}}})
		run := newFlowRun(t)
		run.services.OAuthProfileSessions.probe = fixtureProbe(false)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		var told [][2]float64
		var opened []string
		_, err := run.services.OAuthProfileSessions.Authorize(ctx, AuthorizeOptions{Name: "relay", Endpoint: fake.server.URL + "/mcp",
			BrowserOpener: fixtureOpener(t, fake.server.URL, false, &opened),
			OnServerAway: func(status int, seconds float64) {
				told = append(told, [2]float64{float64(status), seconds})
				if cancelled {
					cancel()
				}
			}})
		if cancelled {
			if err == nil || len(told) != 1 || len(opened) != 0 {
				t.Fatalf("cancelled: %v, told %v", err, told)
			}
		} else if err != nil || len(told) != 2 || told[0] != [2]float64{503, 7} || told[1] != [2]float64{502, 4} {
			t.Fatalf("%v, told %v", err, told)
		}
	}
}
