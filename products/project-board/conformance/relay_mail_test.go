package conformance

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"sync/atomic"
	"testing"
)

// runningAgent starts a stand-in for the channel's agent program for the
// test's lifetime. A relay heartbeats a project only while the agent's program
// runs on the machine (it reads the process table for "codex ... resume
// <session>"); with no program it shows the agent stopped and sends nothing.
func runningAgent(t *testing.T, session string) {
	t.Helper()
	cmd := exec.Command("/bin/sh", "-c", "while :; do sleep 1; done")
	cmd.Args = []string{"codex", "-c", "while :; do sleep 1; done", "resume", session}
	if err := cmd.Start(); err != nil {
		t.Fatalf("start the stand-in agent: %v", err)
	}
	t.Cleanup(func() {
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
	})
}

// mailReadyRelay admits one Codex channel and runs the relay until the client
// can mail in mailProject. The send is refused until the board has said this
// worker attends the project (field_mail_sender_not_attending), and a recipient
// must be in the project's directory (field_worker_not_found). The first cycle
// learns the attendance; the second heartbeats the project, whose answer
// carries the project and its directory. The answers stay the case's to extend.
func mailReadyRelay(t *testing.T) (relayFixture, admittedWorker, map[string]map[string]any) {
	t.Helper()
	fixture, worker := newAdmittedRelayFixture(t)
	// A mail case transcribes nothing. On a machine whose client ships the speech
	// programs, a relay with transcription on prepares its model when a channel
	// connects, and a foreground cycle would wait for that download.
	if out, err := fixture.run(t, fixture.bin, "host", "configure", "--config", fixture.config, "--transcribe", "off"); err != nil {
		t.Fatalf("host configure --transcribe off: %v\n%s", err, out)
	}
	runningAgent(t, "conformance-session")
	answers := map[string]map[string]any{
		"worker.publish": {
			"worker_name": worker.name, "worker_ref": "work:worker:" + worker.name, "pool_status": "active",
			"attendances": []any{map[string]any{"project_ref": mailProject}},
		},
		"control.pull": {"lease_id": "", "items": []any{}},
		"worker.heartbeat": {
			// the project this worker attends, as the board describes it: the relay
			// materializes it locally before it keeps its recipient directory
			"assignment_project": map[string]any{"project_id": "mail-example", "title": "Mail example"},
			"mail_recipients": []any{
				map[string]any{"worker_name": worker.name, "worker_alias": "conformance"},
				map[string]any{"worker_name": "conformance-peer", "worker_alias": "peer"},
			},
		},
	}
	fixture.board.bus.answer(answers)
	for cycle := 1; cycle <= 2; cycle++ {
		out, err := fixture.relayOnce(t)
		if err != nil {
			t.Fatalf("relay cycle %d: %v\n%s", cycle, err, out)
		}
	}
	return fixture, worker, answers
}

// A mail the worker sends waits in its outbox until the relay carries it: the
// next cycle publishes it as mail.route on the Card's worker stream, aimed at
// the project, with the send's idempotency key, and the board's receipt marks
// the outbox row sent.
func TestRelayCarriesASentMailOutOfTheOutbox(t *testing.T) {
	fixture, _, answers := mailReadyRelay(t)

	out, err := fixture.run(t, fixture.bin, "worker", "send", "--config", fixture.config,
		"--runtime-kind", "codex", "--runtime-session-id", "conformance-session",
		"--project-ref", mailProject, "--recipient", "conformance-peer", "--kind", "update",
		"--subject", "conformance subject", "--body", "conformance body",
		"--idempotency-key", "conformance-send-1")
	var send struct {
		OK     bool `json:"ok"`
		Result struct {
			OutboxID       string `json:"outbox_id"`
			DeliveryStatus string `json:"delivery_status"`
		} `json:"result"`
	}
	if err != nil || json.Unmarshal(lastJSON(out), &send) != nil || !send.OK {
		t.Fatalf("send should queue the mail: %v\n%s", err, out)
	}
	if send.Result.OutboxID == "" || send.Result.DeliveryStatus != "queued" {
		t.Fatalf("a sent mail waits in the outbox until the relay carries it, got %s", lastJSON(out))
	}

	answers["mail.route"] = map[string]any{
		"message_ref": "work:mail:20261211T000000000000Z:mail_conformance:conformance-subject",
		"state":       "queued",
	}
	fixture.board.bus.answer(answers)
	out, err = fixture.relayOnce(t)
	if err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}

	_, _, publishes, _ := fixture.board.bus.snapshot()
	var routed []busPublish
	for _, message := range publishes {
		if message.Payload["operation"] == "mail.route" {
			routed = append(routed, message)
		}
	}
	if len(routed) != 1 {
		t.Fatalf("the relay should publish the queued mail once, published %d", len(routed))
	}
	route := routed[0]
	if route.Payload["object_ref"] != mailProject {
		t.Errorf("the mail should be routed in its project, targets %v", route.Payload["object_ref"])
	}
	payload, _ := route.Payload["payload"].(map[string]any)
	if payload["recipient"] != "conformance-peer" || payload["subject"] != "conformance subject" ||
		payload["body"] != "conformance body" || payload["kind"] != "update" {
		t.Errorf("the routed mail should carry what was sent, got %v", payload)
	}
	if route.Payload["object_ref"] == mailProject && payload["idempotency_key"] != "conformance-send-1" {
		t.Errorf("the routed mail should keep the send's idempotency key, got %v", payload["idempotency_key"])
	}
	if route.ObjectRef != workerPartition("conformance-card") {
		t.Errorf("mail.route went out on %q, not the Card's worker stream", route.ObjectRef)
	}

	out, err = fixture.run(t, fixture.bin, "worker", "outbox-status", "--config", fixture.config,
		"--runtime-kind", "codex", "--runtime-session-id", "conformance-session", "--outbox-id", send.Result.OutboxID)
	var status struct {
		OK     bool           `json:"ok"`
		Result map[string]any `json:"result"`
	}
	if err != nil || json.Unmarshal(lastJSON(out), &status) != nil || !status.OK {
		t.Fatalf("outbox-status should read the sent row: %v\n%s", err, out)
	}
	if status.Result["state"] != "sent" || status.Result["remote_disposition"] != "accepted" ||
		status.Result["kind"] != "mail.route" {
		t.Fatalf("the board's receipt should mark the row sent and accepted, got %s", lastJSON(out))
	}
}

// controlHash is the hash a leased control declares over its payload: sha256
// of the payload's canonical JSON (sorted keys, no spaces, ASCII).
func controlHash(t *testing.T, payload map[string]any) string {
	t.Helper()
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

// A mail the board delivers reaches the worker as a leased control, and the
// worker's settle goes back to the board as control.worker_settle on that
// control, with the outcome and summary the worker gave and the delivered
// message as its result.
func TestRelayCarriesASettlementReceiptToTheBoard(t *testing.T) {
	fixture, worker, answers := mailReadyRelay(t)
	const command = "work:control:20261211T000000000000Z:command_conformance:conformance-request"
	controlPayload := map[string]any{"body": "conformance request body"}
	answers["control.pull"] = map[string]any{
		"lease_id": "conformance-control-lease",
		"items": []any{map[string]any{
			"ref": command, "kind": "request", "project_ref": mailProject, "recipient": worker.name,
			"subject": "conformance request", "payload": controlPayload,
			"payload_hash": controlHash(t, controlPayload), "created_at": "2026-12-11T00:00:00Z",
		}},
	}
	answers["control.acknowledge"] = map[string]any{"state": "acknowledged"}
	fixture.board.bus.answer(answers)
	if out, err := fixture.relayOnce(t); err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}

	out, err := fixture.run(t, fixture.bin, "worker", "receive", "--config", fixture.config,
		"--runtime-kind", "codex", "--runtime-session-id", "conformance-session")
	var received struct {
		OK     bool `json:"ok"`
		Result struct {
			Items []struct {
				Message struct {
					MessageRef string `json:"message_ref"`
					Subject    string `json:"subject"`
					Body       string `json:"body"`
					Kind       string `json:"kind"`
					Lease      struct {
						LeaseID string `json:"lease_id"`
					} `json:"lease"`
				} `json:"message"`
			} `json:"items"`
		} `json:"result"`
	}
	if err != nil || json.Unmarshal(lastJSON(out), &received) != nil || !received.OK {
		t.Fatalf("receive should lease the delivered request: %v\n%s", err, out)
	}
	if len(received.Result.Items) != 1 {
		t.Fatalf("receive should return the one delivered request, got %s", lastJSON(out))
	}
	item := received.Result.Items[0].Message
	if item.Subject != "conformance request" || item.Body != "conformance request body" || item.Kind != "request" ||
		item.Lease.LeaseID == "" {
		t.Fatalf("the delivered request should arrive leased, as the board sent it, got %s", lastJSON(out))
	}

	answers["control.pull"] = map[string]any{"lease_id": "", "items": []any{}}
	answers["control.worker_settle"] = map[string]any{"state": "settled"}
	fixture.board.bus.answer(answers)
	out, err = fixture.run(t, fixture.bin, "worker", "settle", "--config", fixture.config,
		"--runtime-kind", "codex", "--runtime-session-id", "conformance-session",
		"--project-ref", mailProject, "--message-ref", item.MessageRef, "--lease-id", item.Lease.LeaseID,
		"--outcome", "acknowledged", "--summary", "conformance handled")
	if err != nil {
		t.Fatalf("settle: %v\n%s", err, out)
	}
	if out, err := fixture.relayOnce(t); err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}

	_, _, publishes, _ := fixture.board.bus.snapshot()
	var settles []busPublish
	for _, message := range publishes {
		if message.Payload["operation"] == "control.worker_settle" {
			settles = append(settles, message)
		}
	}
	if len(settles) != 1 {
		t.Fatalf("the relay should carry the settlement once, published %d", len(settles))
	}
	settle := settles[0]
	if settle.Payload["object_ref"] != command {
		t.Errorf("the settlement should name the delivered control, targets %v", settle.Payload["object_ref"])
	}
	payload, _ := settle.Payload["payload"].(map[string]any)
	if payload["outcome"] != "acknowledged" || payload["result_summary"] != "conformance handled" ||
		payload["result_ref"] != item.MessageRef || payload["session_id"] != "conformance-session" {
		t.Errorf("the settlement should carry the worker's outcome, summary and message, got %v", payload)
	}
}

// A file sent with a mail goes up before the mail: the relay asks the board
// for an upload slot in the mail's project (attachment.request_upload), posts
// the file's bytes there, and the mail.route it publishes names the staged
// ref instead of the file.
func TestRelayUploadsASentAttachmentBeforeItsMail(t *testing.T) {
	fixture, _, answers := mailReadyRelay(t)
	attachment := filepath.Join(t.TempDir(), "notes.txt")
	content := []byte("conformance attachment\n")
	if err := os.WriteFile(attachment, content, 0o600); err != nil {
		t.Fatal(err)
	}
	out, err := fixture.run(t, fixture.bin, "worker", "send", "--config", fixture.config,
		"--runtime-kind", "codex", "--runtime-session-id", "conformance-session",
		"--project-ref", mailProject, "--recipient", "conformance-peer", "--kind", "update",
		"--subject", "conformance attachment", "--body", "see the file",
		"--idempotency-key", "conformance-send-attachment", "--attach", attachment)
	if err != nil {
		t.Fatalf("send with a file should queue the mail: %v\n%s", err, out)
	}

	const staged = "work:staged:conformance-slot"
	answers["attachment.request_upload"] = map[string]any{
		"upload_url": fixture.board.origin() + uploadPath + "conformance-slot",
		"staged_ref": staged,
	}
	answers["mail.route"] = map[string]any{
		"message_ref": "work:mail:20261211T000000000000Z:mail_conformance:conformance-attachment",
		"state":       "queued",
	}
	// The board checks the order where it would matter: when mail.route
	// arrives, the staged file it names must already be uploaded, or the
	// board refuses the mail as naming a missing file.
	var routedBeforeUpload atomic.Bool
	answer := answerWith(answers)
	fixture.board.bus.script(func(message busPublish) busOutcome {
		if message.Payload["operation"] == "mail.route" {
			fixture.board.mu.Lock()
			posted := len(fixture.board.uploads["conformance-slot"])
			fixture.board.mu.Unlock()
			if posted == 0 {
				routedBeforeUpload.Store(true)
				return busOutcome{Error: true, Data: map[string]any{"code": "conformance_staged_missing",
					"message": "The mail names a staged file that was not uploaded yet."}}
			}
		}
		return answer(message)
	})
	if out, err := fixture.relayOnce(t); err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}
	if routedBeforeUpload.Load() {
		t.Fatalf("the relay routed the mail before its file was uploaded")
	}

	_, _, publishes, _ := fixture.board.bus.snapshot()
	var slots, routed []busPublish
	for _, message := range publishes {
		switch message.Payload["operation"] {
		case "attachment.request_upload":
			slots = append(slots, message)
		case "mail.route":
			routed = append(routed, message)
		}
	}
	if len(slots) != 1 || len(routed) != 1 {
		t.Fatalf("the relay should ask one slot and route one mail, asked %d and routed %d", len(slots), len(routed))
	}
	if slots[0].Payload["object_ref"] != mailProject {
		t.Errorf("the slot should be asked in the mail's project, targets %v", slots[0].Payload["object_ref"])
	}
	if slot, _ := slots[0].Payload["payload"].(map[string]any); slot["filename"] != "notes.txt" {
		t.Errorf("the slot should be asked for the file's name, got %v", slots[0].Payload["payload"])
	}
	fixture.board.mu.Lock()
	posts := append([]boardUpload(nil), fixture.board.uploads["conformance-slot"]...)
	fixture.board.mu.Unlock()
	if len(posts) != 1 || !bytes.Equal(posts[0].body, content) {
		t.Fatalf("the file's bytes should be posted to the slot exactly once, posted %d times", len(posts))
	}
	payload, _ := routed[0].Payload["payload"].(map[string]any)
	refs, _ := payload["attachments"].([]any)
	if len(refs) != 1 || refs[0] != staged {
		t.Errorf("the routed mail should name the staged file, got attachments=%v", payload["attachments"])
	}
	if _, leaked := payload["attachment_files"]; leaked {
		t.Errorf("the routed mail should not carry the machine's file paths, got %v", payload["attachment_files"])
	}
}
