package conformance

import (
	"encoding/json"
	"testing"
)

// cardRefreshLeewaySeconds: the caller layer refreshes an OAuth token that lapses within this many seconds before it
// presents it (connection_hub.caller's access_token, and its Go port).
const cardRefreshLeewaySeconds = 60

// A Card whose token lapses within the refresh leeway is refreshed before the relay presents it: the board, which
// admits only the newest bearer, admits the channel at once and refuses nothing. The refreshed token is stored where
// both clients read it, so the next cycle, run by PB_CLIENT's relay (another client in a dual-client run), presents
// it without refreshing again: one rotated refresh token is never spent twice.
func TestRelayRefreshesACardBeforeItLapses(t *testing.T) {
	fixture, worker := newAdmittedRelayFixtureWith(t, func(board *fakeBoard) {
		board.expiresIn = []int{cardRefreshLeewaySeconds / 2}
		board.rotate = true
	})
	board := fixture.board
	board.mu.Lock()
	issued := board.issued
	board.mu.Unlock()
	if issued != 1 {
		t.Fatalf("device login should take one token and authorize should not refresh it, took %d", issued)
	}
	board.bus.answer(map[string]map[string]any{
		"worker.publish": {
			"worker_name": worker.name, "worker_ref": "work:worker:" + worker.name,
			"pool_status": "active", "attendances": []any{},
		},
		"control.pull": {"lease_id": "", "items": []any{}},
	})

	cycle := func(name, bin string) {
		t.Helper()
		out, err := fixture.run(t, bin, "relay", "--config", fixture.config, "--once")
		var reply struct {
			OK     bool `json:"ok"`
			Result struct {
				ActiveWorkers int `json:"active_workers"`
			} `json:"result"`
		}
		if err != nil || json.Unmarshal(out, &reply) != nil || !reply.OK || reply.Result.ActiveWorkers != 1 {
			t.Fatalf("%s: the channel should be active after one cycle: %v\n%s", name, err, out)
		}
	}

	cycle("first cycle", fixture.relayBin)
	board.mu.Lock()
	issued = board.issued
	board.mu.Unlock()
	admitted, refused, _, _ := board.bus.snapshot()
	if issued != 2 {
		t.Fatalf("the relay should refresh the lapsing Card once before presenting it, the board issued %d tokens", issued)
	}
	if admitted != 1 || len(refused) != 0 {
		t.Fatalf("the refreshed bearer should be admitted at once, with no refusal first: admitted=%d refused=%v",
			admitted, refused)
	}

	cycle("second cycle", fixture.bin)
	board.mu.Lock()
	issued = board.issued
	board.mu.Unlock()
	admitted, refused, _, _ = board.bus.snapshot()
	if issued != 2 {
		t.Fatalf("the next cycle should present the stored refreshed token, but the board issued %d tokens", issued)
	}
	if admitted != 2 || len(refused) != 0 {
		t.Fatalf("the next cycle should be admitted with the refreshed bearer: admitted=%d refused=%v", admitted, refused)
	}
}
