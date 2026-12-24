package caller

import (
	"context"
	"testing"
)

// TestDeviceLoginNamesThePredecessor: a caller that takes over from another
// proves the Card it runs with and names the other's in the device request,
// and nothing is asked when it can't.
func TestDeviceLoginNamesThePredecessor(t *testing.T) {
	fake := newFakeAuthorizationServer(t)
	fake.use(flowScenario{})
	run := newFlowRun(t)
	sessions := run.services.OAuthProfileSessions
	sessions.probe = fixtureProbe(false)
	ctx, endpoint, whole := context.Background(), fake.server.URL+"/mcp", true
	options := AuthorizeOptions{Name: "own", Endpoint: endpoint, WholeCard: &whole, Device: true,
		DevicePresenter: func(DeviceAuthorizationPrompt) error { return nil }}
	if _, err := sessions.Authorize(ctx, options); err != nil {
		t.Fatal(err)
	}
	asked := func() map[string]any {
		fake.mu.Lock()
		defer fake.mu.Unlock()
		for _, request := range fake.requests {
			if request.Path == "/oauth/device" {
				return request.Form
			}
		}
		return nil
	}
	if form := asked(); form["proof_access_id"] != nil || form["succeeds_access_id"] != nil {
		t.Fatalf("an ordinary sign-in names no predecessor: %v", form)
	}

	options.Name = "further"
	for name, wrong := range map[string]struct {
		succeeds Succession
		browser  bool
		older    bool
	}{
		"no such profile":    {succeeds: Succession{ProofProfile: "absent", PredecessorAccessID: "acc_old"}},
		"no predecessor":     {succeeds: Succession{ProofProfile: "own"}},
		"its own Card":       {succeeds: Succession{ProofProfile: "own", PredecessorAccessID: "acc_42"}},
		"not a device login": {succeeds: Succession{ProofProfile: "own", PredecessorAccessID: "acc_old"}, browser: true},
		"an older server":    {succeeds: Succession{ProofProfile: "own", PredecessorAccessID: "acc_old"}, older: true},
	} {
		fake.use(flowScenario{Succession: !wrong.older})
		clearDiscoveryCache()
		refused := options
		refused.Succeeds, refused.Device = &wrong.succeeds, !wrong.browser
		if _, err := sessions.Authorize(ctx, refused); err == nil || asked() != nil {
			t.Errorf("%s: want a refusal before the request, got %v", name, err)
		}
	}

	clearDiscoveryCache()
	fake.use(flowScenario{Succession: true, Token: map[string]any{"access_token": "access-2", "refresh_token": "refresh-2", "token_type": "Bearer",
		"expires_in": 3600, "access_id": "acc_43", "card_kind": "agent"}})
	options.Succeeds = &Succession{ProofProfile: "own", PredecessorAccessID: "acc_old"}
	if _, err := sessions.Authorize(ctx, options); err != nil {
		t.Fatal(err)
	}
	form := asked()
	for key, want := range map[string]string{"proof_access_id": "acc_42", "succeeds_access_id": "acc_old",
		"proof_client_id": "client-dcr-1", "proof_refresh_token": "refresh-1"} {
		if form[key] != want {
			t.Errorf("%s: want %q, got %v", key, want, form[key])
		}
	}
	if form["access_id"] != nil {
		t.Error("a new Card is asked for, never an existing one")
	}
}
