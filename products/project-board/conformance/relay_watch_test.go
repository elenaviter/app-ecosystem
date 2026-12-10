package conformance

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestLocalWatchDoesNotLeasePendingInput(t *testing.T) {
	bin := client(t)
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	config := setupSourceFixture(t, bin, home)
	data, err := os.ReadFile(config)
	if err != nil {
		t.Fatal(err)
	}
	var settings mailObject
	if err := json.Unmarshal(data, &settings); err != nil {
		t.Fatal(err)
	}
	field, ok := settings["field_root"].(string)
	if !ok || field == "" {
		t.Fatal("setup did not declare field_root")
	}
	settings["workers"] = []mailObject{{
		"runtime_kind": "codex", "runtime_session_id": mailSession,
		"profile": "mail-fixture", "state": "active",
	}}
	seedMailJSON(t, home, filepath.Base(config), settings)
	seedWorkerMailbox(t, field)

	watch := func(want int) {
		t.Helper()
		probe := runMailCommand(t, bin, home, config, 0, "watch", "--once")
		if probe["pending_count"] != float64(want) || probe["held_lease_count"] != float64(0) {
			t.Fatalf("watch result: %+v; want %d pending and no leases", probe, want)
		}
	}
	watch(1)
	watch(1)
	received := runMailCommand(t, bin, home, config, 0, "receive")
	items, ok := received["items"].([]any)
	if !ok || len(items) != 1 {
		t.Fatalf("expected one received message after watching: %+v", received["items"])
	}
	item, _ := items[0].(map[string]any)
	message, _ := item["message"].(map[string]any)
	if message["message_ref"] != mailRef || message["body"] != "Synthetic body." || message["sender"] != mailPeer {
		t.Fatalf("watch did not preserve the complete message: %+v", message)
	}
}
