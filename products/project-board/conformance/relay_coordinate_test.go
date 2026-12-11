package conformance

import (
	"encoding/json"
	"io"
	"os/exec"
	"testing"
)

func TestRelayCoordinatesPlanItem(t *testing.T) {
	fixture, worker := newAdmittedRelayFixture(t)
	const (
		operation  = "project.plan.item"
		projectRef = "work:project:conformance"
		itemKey    = "W42"
		itemTitle  = "Read through the relay"
	)
	fixture.board.bus.answer(map[string]map[string]any{
		"worker.publish": {
			"worker_name": worker.name, "worker_ref": "work:worker:" + worker.name,
			"pool_status": "active", "attendances": []any{},
		},
		"control.pull": {"lease_id": "", "items": []any{}},
		operation:      {"item_key": itemKey, "title": itemTitle},
	})

	// Device authorization stores the Card. A completed relay cycle activates it.
	if out, err := fixture.relayOnce(t); err != nil {
		t.Fatalf("first relay cycle: %v\n%s", err, out)
	}

	relay := exec.Command(fixture.relayBin, "relay", "--config", fixture.config)
	relay.Dir, relay.Env = fixture.home, fixture.env
	relay.Stdout, relay.Stderr = io.Discard, io.Discard
	if err := relay.Start(); err != nil {
		t.Fatalf("start foreground relay: %v", err)
	}
	t.Cleanup(func() {
		_ = relay.Process.Kill()
		_ = relay.Wait()
	})

	out, err := fixture.run(t, fixture.bin, "coordinate", operation,
		"--config", fixture.config, "--runtime-kind", "codex",
		"--runtime-session-id", "conformance-session", "--object-ref", projectRef,
		"--payload-json", `{"item_key":"W42"}`, "--timeout-seconds", "20")
	if err != nil {
		t.Fatalf("coordinate plan item: %v\n%s", err, out)
	}
	var reply struct {
		OK     bool `json:"ok"`
		Result struct {
			OK     bool `json:"ok"`
			Object struct {
				ItemKey string `json:"item_key"`
				Title   string `json:"title"`
			} `json:"object"`
		} `json:"result"`
	}
	if err := json.Unmarshal(out, &reply); err != nil || !reply.OK || !reply.Result.OK ||
		reply.Result.Object.ItemKey != itemKey || reply.Result.Object.Title != itemTitle {
		t.Fatalf("coordinate should return the scripted plan item: decode=%v reply=%s", err, out)
	}

	admitted, refused, publishes, _ := fixture.board.bus.snapshot()
	if admitted == 0 || len(refused) != 0 {
		t.Fatalf("relay admission: accepted=%d refused=%v", admitted, refused)
	}
	reads := 0
	for _, publish := range publishes {
		if publish.Payload["operation"] != operation {
			continue
		}
		reads++
		payload, _ := publish.Payload["payload"].(map[string]any)
		if publish.Subject != "problem_board.command.v1" || publish.ObjectRef == "" ||
			publish.MessageID == "" || publish.IdempotencyKey == "" ||
			publish.Payload["object_ref"] != projectRef || payload["item_key"] != itemKey {
			t.Errorf("unexpected plan item publish: %+v", publish)
		}
	}
	if reads != 1 {
		t.Fatalf("expected one plan item publish, got %d", reads)
	}
}
