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
		if message.Subject != "problem_board.command.v1" {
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
	payload, ok := publishes[0].Payload["payload"].(map[string]any)
	if !ok || payload["host_id"] != "example-host" {
		t.Fatalf("the worker should be published from this machine, got payload %v", publishes[0].Payload["payload"])
	}
	for _, message := range publishes {
		if message.ObjectRef != workerPartition("conformance-card") {
			t.Errorf("%v: published on %q, not the Card's worker stream", message.Payload["operation"], message.ObjectRef)
		}
	}
}

// A Card the board refuses on its Data Bus opens no channel. KDCube's ingress
// rejects the connect with no code, so the relay refreshes the Card once and
// presents it again. A revoked Card's refresh is refused by the authorization
// server (400 invalid_grant): the relay names that, and the channel ends. A
// Card refused although its refresh succeeded stays pending for the next try.
func TestRelayNamesTheBoardsRefusalOfTheCard(t *testing.T) {
	for _, tc := range []struct {
		name              string
		revoked           bool
		code              string
		terminal          bool
		presented, issued int
		authorizationSaid []string
	}{
		{"revoked", true, "delegated_card_refresh_refused", true, 1, 1, []string{"invalid_grant"}},
		{"refused_after_refresh", false, refusedAfterRefreshCode, false, 2, 2, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fixture, worker := newAdmittedRelayFixture(t)
			fixture.board.bus.refuseCards()
			fixture.board.mu.Lock()
			fixture.board.cardRevoked = tc.revoked
			fixture.board.mu.Unlock()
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
			issued, said := fixture.board.issued, append([]string(nil), fixture.board.refused...)
			fixture.board.mu.Unlock()
			if admitted != 0 || len(publishes) != 0 {
				t.Fatalf("nothing should pass a refused Card: admitted=%d publishes=%d", admitted, len(publishes))
			}
			if len(refused) != tc.presented || issued != tc.issued || !slices.Equal(said, tc.authorizationSaid) {
				t.Fatalf("presented %d times (%v), %d tokens issued, authorization refused %v; want %d, %d, %v",
					len(refused), refused, issued, said, tc.presented, tc.issued, tc.authorizationSaid)
			}
		})
	}
}

// refusedAfterRefreshCode is what the client names a Card the board's Data
// Bus rejects again after a good refresh.
const refusedAfterRefreshCode = "data_bus_connect_refused"

// The fake board admits a Card only as KDCube's ingress does, so a client
// that sends the wrong scope or resource fails here as it would live.
func TestTheFakeBoardAdmitsOnlyWhatKDCubeAdmits(t *testing.T) {
	good := func() map[string]any {
		return map[string]any{
			"delegated_bearer_token": "b", "client_role": "service",
			"tenant": busTenant, "project": busProject, "bundle_id": busBundle,
			"delegated_resource": "http://127.0.0.1:1" + endpointPath,
		}
	}
	if problem := admissionProblem(good(), "b"); problem != "" {
		t.Fatalf("the client's own connect should pass, refused for %s", problem)
	}
	for _, tc := range []struct {
		change func(map[string]any)
		want   string
	}{
		{func(a map[string]any) { a["delegated_bearer_token"] = "other" }, "bearer"},
		{func(a map[string]any) { a["federated_token"] = "f" }, "ambiguous_credentials"},
		{func(a map[string]any) { a["federated_data_bus_token"] = "f" }, "ambiguous_credentials"},
		{func(a map[string]any) { a["data_bus_token"] = "f" }, "ambiguous_credentials"},
		{func(a map[string]any) { a["user_session_id"] = "s" }, "ambiguous_credentials"},
		{func(a map[string]any) { a["bundle_id"] = "other@1-0" }, "bundle_scope"},
		{func(a map[string]any) { delete(a, "tenant") }, "bundle_scope"},
		{func(a map[string]any) {
			a["delegated_resource"] = "http://127.0.0.1:1/api/integrations/bundles/example/sample/other@1-0/x"
		}, "delegated_resource"},
		{func(a map[string]any) {
			a["delegated_resource"] = "http://127.0.0.1:1/api/integrations/bundles/example/sample"
		}, "delegated_resource"},
		{func(a map[string]any) { a["delegated_resource"] = "http://127.0.0.1:1" + endpointPath + "?x=1" }, "delegated_resource"},
		{func(a map[string]any) { delete(a, "delegated_resource") }, "delegated_resource"},
		// what the server admits: empty credentials are absent, client_role is only stored, the resource may end
		// at the bundle or be percent-encoded
		{func(a map[string]any) { a["federated_token"] = ""; a["user_session_id"] = "" }, ""},
		{func(a map[string]any) { a["client_role"] = "user" }, ""},
		{func(a map[string]any) {
			a["delegated_resource"] = "http://127.0.0.1:1/api/integrations/bundles/example/sample/problem-board@1-0"
		}, ""},
		{func(a map[string]any) {
			a["delegated_resource"] = "http://127.0.0.1:1/api/integrations/bundles/example/sample/problem-board%401-0/public"
		}, ""},
	} {
		auth := good()
		tc.change(auth)
		if got := admissionProblem(auth, "b"); got != tc.want {
			t.Errorf("%v: refused for %q, want %q", auth, got, tc.want)
		}
	}
}

// A Card publishing outside its own worker stream is refused as the board
// refuses it: a 403 in details.domain_status, which the client reads as the
// status (without it the client would read 500).
func TestTheFakeBoardRefusesAnotherPartitionWith403(t *testing.T) {
	bus := newDataBus(t, "b")
	batch, _ := json.Marshal(map[string]any{"bundle_id": busBundle, "messages": []map[string]any{
		{"message_id": "m-1", "subject": "problem_board.command.v1", "object_ref": "work:worker-stream:other"},
	}})
	ack, outcomes := bus.event("data_bus.publish", []json.RawMessage{batch})
	if status := ack.(map[string]any)["status"]; status != "accepted" || len(outcomes) != 1 {
		t.Fatalf("the publish is accepted and answered once: ack=%v outcomes=%v", ack, outcomes)
	}
	data := outcomes[0]["data"].(map[string]any)["data"].(map[string]any)
	details, _ := data["details"].(map[string]any)
	if outcomes[0]["type"] != "kdcube.data_bus.error" || data["code"] != "work_worker_stream_partition_denied" ||
		details["domain_status"] != 403 {
		t.Fatalf("want a 403 partition refusal, got %v", outcomes[0])
	}
}
