package conformance

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

// A channel that can't carry mail is said, never shown as an empty inbox: receive names it first and exits 3, and the
// watch says it once when it goes down and once when it is back. On 12 Dec 2026 three agents' channels were
// reconnecting for about five hours while every receive printed "items 0" and the watch stayed quiet.

const channelDownReason = "oauth_credential_custody_timeout"
const channelDownCode = "work_coordinate_channel_reconnecting"

// failChannel records one reconnect failure for the fixture's session in the relay's pacing file, as the relay's
// RelayPacing.record_failure leaves it; clearChannel removes it, as a successful reconnect does.
func failChannel(t *testing.T, config string, attempts int) {
	t.Helper()
	seedMailJSON(t, filepath.Dir(config), "relay-pacing.json", mailObject{"channels": mailObject{
		"codex-" + mailSession: mailObject{
			"attempts": attempts, "reason": channelDownReason, "schedule": "backoff",
			"next_at": float64(time.Now().Add(10 * time.Minute).Unix()),
		},
	}})
}

func clearChannel(t *testing.T, config string) {
	t.Helper()
	seedMailJSON(t, filepath.Dir(config), "relay-pacing.json", mailObject{"channels": mailObject{}})
}

// runReceive runs pb worker receive in the given format and returns its standard output and exit code.
func runReceive(t *testing.T, bin, home, config, format string) (string, int) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	cmd := mailCommand(ctx, bin, home, config, "receive")
	cmd.Args[2] = format // mailCommand starts with --format json
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, _ := cmd.Output()
	if ctx.Err() != nil {
		t.Fatal(ctx.Err())
	}
	if cmd.ProcessState == nil {
		t.Fatalf("receive did not run: %s", stderr.String())
	}
	return string(out), cmd.ProcessState.ExitCode()
}

func TestReceiveSaysTheChannelIsDownFirstAndExits3(t *testing.T) {
	bin := client(t)
	home, config := setupLocalWatch(t, bin)
	failChannel(t, config, 1)

	out, code := runReceive(t, bin, home, config, "brief")
	if code != 3 {
		t.Fatalf("receive on a down channel: exit %d, want 3\n%s", code, out)
	}
	lines := strings.Split(strings.TrimRight(out, "\n"), "\n")
	if len(lines) < 3 || lines[0] != "OK" {
		t.Fatalf("receive brief output does not start with OK:\n%s", out)
	}
	first := lines[1]
	want := "CHANNEL DOWN: reconnecting · " + channelDownReason + " · attempt 1, next attempt "
	if !strings.HasPrefix(first, want) || !strings.HasSuffix(first, "(work_coordinate_channel_reconnecting)") {
		t.Fatalf("receive's first line names the channel:\n got %q\nwant %q…(%s)", first, want, channelDownCode)
	}
	if !strings.HasPrefix(lines[2], "channel.explain: ") {
		t.Fatalf("receive explains the channel on the second line, got %q", lines[2])
	}

	out, code = runReceive(t, bin, home, config, "json")
	if code != 3 {
		t.Fatalf("receive --format json on a down channel: exit %d, want 3\n%s", code, out)
	}
	var envelope struct {
		OK     bool       `json:"ok"`
		Result mailObject `json:"result"`
	}
	if err := json.Unmarshal([]byte(out), &envelope); err != nil || !envelope.OK {
		t.Fatalf("receive json: ok=%v err=%v\n%s", envelope.OK, err, out)
	}
	down, _ := envelope.Result["channel_down"].(map[string]any)
	if down["code"] != channelDownCode || down["state"] != "reconnecting" || down["reason"] != channelDownReason ||
		down["attempts"] != float64(1) {
		t.Fatalf("receive json channel_down: %+v", down)
	}

	clearChannel(t, config)
	out, code = runReceive(t, bin, home, config, "brief")
	if code != 0 || strings.Contains(out, "CHANNEL DOWN") {
		t.Fatalf("receive on a channel that is back: exit %d, want 0 and no CHANNEL DOWN\n%s", code, out)
	}
}

func TestWatchSaysTheChannelIsDownOnceAndThenBack(t *testing.T) {
	bin := client(t)
	home, config := setupLocalWatch(t, bin)
	failChannel(t, config, 1)

	probe := runMailCommand(t, bin, home, config, 0, "watch", "--once")
	if down, _ := probe["channel_down"].(map[string]any); down["code"] != channelDownCode {
		t.Fatalf("watch --once carries the channel: %+v", probe)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 40*time.Second)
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
	defer stopWatch(cmd)
	events := make(chan mailObject)
	go func() {
		defer close(events)
		lines := bufio.NewScanner(stdout)
		for lines.Scan() {
			var event mailObject
			if json.Unmarshal(lines.Bytes(), &event) == nil {
				events <- event
			}
		}
	}()
	// quiet reads for one check interval and fails on anything but availability.
	quiet := func(window time.Duration) {
		t.Helper()
		timer := time.NewTimer(window)
		defer timer.Stop()
		for {
			select {
			case event, ok := <-events:
				if !ok {
					t.Fatalf("watch ended: %s", stderr.String())
				}
				if event["event"] != "problem_board.inbox_available" {
					t.Fatalf("watch emitted %v on a retry that changed only the attempt: %+v", event["event"], event)
				}
			case <-timer.C:
				return
			}
		}
	}
	next := func(name string) mailObject {
		t.Helper()
		for {
			select {
			case event, ok := <-events:
				if !ok {
					t.Fatalf("watch ended before %s: %s", name, stderr.String())
				}
				switch event["event"] {
				case name:
					return event
				case "problem_board.inbox_available":
					continue
				default:
					t.Fatalf("watch emitted %v while waiting for %s: %+v", event["event"], name, event)
				}
			case <-ctx.Done():
				t.Fatalf("no %s before the deadline: %s", name, stderr.String())
			}
		}
	}

	down := next("problem_board.channel_down")
	if down["worker"] != "codex-"+mailSession || down["state"] != "reconnecting" || down["code"] != channelDownCode ||
		down["reason"] != channelDownReason || down["instruction"] == "" {
		t.Fatalf("channel_down event: %+v", down)
	}
	if _, ok := down["message"]; ok {
		t.Fatalf("channel_down carries no message text: %+v", down)
	}
	// The relay's next retry moves next_attempt_at and the attempt count; that alone is not a new event.
	failChannel(t, config, 2)
	quiet(7 * time.Second)
	clearChannel(t, config)
	restored := next("problem_board.channel_restored")
	if restored["worker"] != "codex-"+mailSession || restored["instruction"] == "" {
		t.Fatalf("channel_restored event: %+v", restored)
	}
}

// stopWatch ends a watch the case started, by its own process.
func stopWatch(cmd *exec.Cmd) {
	if cmd.Process == nil || cmd.ProcessState != nil {
		return
	}
	_ = cmd.Process.Signal(syscall.SIGTERM)
	done := make(chan struct{})
	go func() { _ = cmd.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		_ = cmd.Process.Kill()
		<-done
	}
}
