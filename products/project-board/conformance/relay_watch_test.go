package conformance

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func setupLocalWatch(t *testing.T, bin string) (string, string) {
	t.Helper()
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
	return home, config
}

func TestLocalWatchDoesNotLeasePendingInput(t *testing.T) {
	bin := client(t)
	home, config := setupLocalWatch(t, bin)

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

func TestLocalWatchStreamsAvailabilityAndStopsOnSIGTERM(t *testing.T) {
	bin := client(t)
	home, config := setupLocalWatch(t, bin)
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()
	cmd := mailCommand(ctx, bin, home, config, "watch", "--check-interval", "5", "--coalesce-seconds", "0")
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if cmd.ProcessState == nil {
			_ = cmd.Process.Kill()
			_ = cmd.Wait()
		}
	}()

	lines := bufio.NewScanner(stdout)
	readAvailability := func(pending, held float64) {
		t.Helper()
		if !lines.Scan() {
			t.Fatalf("watch ended before availability event: read=%v deadline=%v", lines.Err(), ctx.Err())
		}
		var event mailObject
		if err := json.Unmarshal(lines.Bytes(), &event); err != nil {
			t.Fatalf("watch did not emit JSON: %v: %s", err, lines.Text())
		}
		if event["event"] != "problem_board.inbox_available" || event["pending_count"] != pending ||
			event["held_lease_count"] != held {
			t.Fatalf("watch event: %+v; want %g pending and %g held", event, pending, held)
		}
		if bytes.Contains(lines.Bytes(), []byte("Synthetic body.")) {
			t.Fatal("notification-only watch exposed the message body")
		}
	}
	readAvailability(1, 0)
	received := runMailCommand(t, bin, home, config, 0, "receive")
	if items, ok := received["items"].([]any); !ok || len(items) != 1 {
		t.Fatalf("receive should acquire the pending message: %+v", received["items"])
	}
	readAvailability(0, 1)
	if err := cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	for lines.Scan() {
		t.Errorf("unexpected event during shutdown: %s", lines.Text())
	}
	if err := lines.Err(); err != nil {
		t.Errorf("read watch output during shutdown: %v", err)
	}
	if err := cmd.Wait(); err != nil || ctx.Err() != nil {
		t.Fatalf("watch did not stop cleanly: wait=%v deadline=%v stderr=%s", err, ctx.Err(), stderr.String())
	}
}
