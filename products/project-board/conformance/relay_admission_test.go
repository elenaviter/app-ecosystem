package conformance

import (
	"encoding/json"
	"slices"
	"testing"
)

// The relay opens a worker channel with the Card that device login stored:
// the board admits exactly that Card on its Data Bus, the relay publishes the
// worker and pulls its controls as correlated operations, and the cycle
// reports the channel active.
func TestRelayAdmitsTheCardAndCarriesItsOperations(t *testing.T) {
	fixture, worker := newAdmittedRelayFixture(t)
	board := fixture.board
	board.mu.Lock()
	issued, mcpCalls := board.issued, append([]string(nil), board.mcpCalls...)
	board.mu.Unlock()
	if issued != 1 {
		t.Fatalf("device login should take one token, took %d", issued)
	}
	if !slices.Contains(mcpCalls, "initialize") {
		t.Fatalf("authorize should prove the Card on the board's MCP endpoint, called %v", mcpCalls)
	}

	board.bus.answer(map[string]map[string]any{
		"worker.publish": {
			"worker_name": worker.name, "worker_ref": "work:worker:" + worker.name,
			"pool_status": "active", "attendances": []any{},
		},
		"control.pull": {"lease_id": "", "items": []any{}},
	})
	out, err := fixture.relayOnce(t)
	if err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}
	var cycle struct {
		OK     bool `json:"ok"`
		Result struct {
			ActiveWorkers int `json:"active_workers"`
		} `json:"result"`
	}
	if err := json.Unmarshal(out, &cycle); err != nil || !cycle.OK {
		t.Fatalf("relay should complete a cycle: decode=%v reply=%s", err, out)
	}
	if cycle.Result.ActiveWorkers != 1 {
		t.Fatalf("the admitted channel should be active, got %d active\n%s", cycle.Result.ActiveWorkers, out)
	}

	admitted, refused, publishes, _ := board.bus.snapshot()
	if admitted != 1 || len(refused) != 0 {
		t.Fatalf("the board should admit the Card once and refuse nothing: admitted=%d refused=%v", admitted, refused)
	}
	var operations []string
	messageIDs := map[string]bool{}
	for _, message := range publishes {
		operation, _ := message.Payload["operation"].(string)
		operations = append(operations, operation)
		if message.Subject != "problem_board.command.v1" || message.ObjectRef == "" {
			t.Errorf("%s: subject %q, object_ref %q", operation, message.Subject, message.ObjectRef)
		}
		if message.MessageID == "" || message.IdempotencyKey == "" || messageIDs[message.MessageID] {
			t.Errorf("%s: each operation needs its own message id and an idempotency key, got %q and %q",
				operation, message.MessageID, message.IdempotencyKey)
		}
		messageIDs[message.MessageID] = true
		if message.Payload["object_ref"] != "work:worker:self" {
			t.Errorf("%s targets %v, want the worker itself", operation, message.Payload["object_ref"])
		}
	}
	if len(operations) < 2 || operations[0] != "worker.publish" || operations[1] != "control.pull" {
		t.Fatalf("the cycle should publish the worker, then pull its controls; it sent %v", operations)
	}
	if host := publishes[0].Payload["payload"].(map[string]any)["host_id"]; host != "example-host" {
		t.Fatalf("the worker should be published from this machine, got host %v", host)
	}
}

// A Card the board refuses on its Data Bus opens no channel: the relay
// refreshes the Card once and presents it again, publishes nothing, and names
// the board's refusal. A revoked Card ends the channel; a Card refused for
// another reason stays pending for the next attempt.
func TestRelayNamesTheBoardsRefusalOfTheCard(t *testing.T) {
	for _, tc := range []struct {
		code     string
		terminal bool
	}{
		{"delegated_card_revoked", true},
		{"delegated_card_refused", false},
	} {
		t.Run(tc.code, func(t *testing.T) {
			fixture, worker := newAdmittedRelayFixture(t)
			fixture.board.bus.revoke(tc.code)
			out, err := fixture.relayOnce(t)
			if err != nil {
				t.Fatalf("a refused Card should not fail the cycle: %v\n%s", err, out)
			}
			var cycle struct {
				OK     bool `json:"ok"`
				Result struct {
					ActiveWorkers int `json:"active_workers"`
					Pending       []struct {
						WorkerName  string `json:"worker_name"`
						Observation struct {
							ErrorCode string `json:"error_code"`
							Terminal  bool   `json:"terminal_channel"`
						} `json:"observation"`
					} `json:"pending_authorization"`
				} `json:"result"`
			}
			if err := json.Unmarshal(out, &cycle); err != nil || !cycle.OK {
				t.Fatalf("relay should report the cycle: decode=%v reply=%s", err, out)
			}
			if cycle.Result.ActiveWorkers != 0 || len(cycle.Result.Pending) != 1 {
				t.Fatalf("the refused channel should stay pending, not active\n%s", out)
			}
			observed := cycle.Result.Pending[0]
			if observed.WorkerName != worker.name || observed.Observation.ErrorCode != tc.code ||
				observed.Observation.Terminal != tc.terminal {
				t.Fatalf("want %s with terminal=%v for %s, got %+v", tc.code, tc.terminal, worker.name, observed)
			}

			admitted, refused, publishes, _ := fixture.board.bus.snapshot()
			fixture.board.mu.Lock()
			issued := fixture.board.issued
			fixture.board.mu.Unlock()
			if admitted != 0 || len(publishes) != 0 {
				t.Fatalf("nothing should pass a refused Card: admitted=%d publishes=%d", admitted, len(publishes))
			}
			if len(refused) != 2 || issued != 2 {
				t.Fatalf("the relay should refresh once and present the Card again: presented %d times, %d tokens issued",
					len(refused), issued)
			}
		})
	}
}
