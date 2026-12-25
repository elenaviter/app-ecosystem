// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"testing"
)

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
