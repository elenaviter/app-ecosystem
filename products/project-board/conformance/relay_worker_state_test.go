package conformance

import (
	"bytes"
	"encoding/json"
	"testing"
	"time"
)

// The worker's state commands: the line everyone must know about an agent
// (worker info), out of work (worker idle), the expected finish (worker
// busy-until), an assignment's report (worker report) and any canonical
// operation (coordinate). Each runs over the relay fixture: a command that
// waits for the board's answer runs while the relay cycles, and the case reads
// what the relay published on the Card's worker stream.

// commandResult is one finished command of runWhileRelaying.
type commandResult struct {
	out      []byte
	err      error
	timedOut error
}

// runWhileRelaying runs one command of the client while the relay under test
// cycles, for a command that waits for the board's answer through the relay.
func runWhileRelaying(t *testing.T, fixture relayFixture, args ...string) ([]byte, error) {
	t.Helper()
	done := make(chan commandResult, 1)
	go func() {
		// Never t.Fatal here: FailNow from another goroutine ends only that goroutine, and the wait below would hang.
		out, err, timedOut := fixture.runBounded(fixture.bin, args...)
		done <- commandResult{out, err, timedOut}
	}()
	finish := func(result commandResult) ([]byte, error) {
		if result.timedOut != nil {
			t.Fatalf("%v (the command did not answer while the relay ran)", result.timedOut)
		}
		return result.out, result.err
	}
	for cycle := 0; cycle < 12; cycle++ {
		select {
		case result := <-done:
			return finish(result)
		default:
		}
		if out, err := fixture.relayOnce(t); err != nil {
			t.Fatalf("relay cycle while %s: %v\n%s", commandName(args), err, out)
		}
	}
	select {
	case result := <-done:
		return finish(result)
	case <-time.After(70 * time.Second):
		t.Fatalf("%s did not answer after 12 relay cycles", commandName(args))
		return nil, nil
	}
}

// workerArgs is a command of the fixture's admitted worker.
func workerArgs(fixture relayFixture, command ...string) []string {
	return append(command, "--config", fixture.config,
		"--runtime-kind", "codex", "--runtime-session-id", "conformance-session")
}

// envelope is a command's reply: ok with a result, or an error with its code.
type envelope struct {
	OK     bool           `json:"ok"`
	Result map[string]any `json:"result"`
	Error  struct {
		Code string `json:"code"`
	} `json:"error"`
}

func readEnvelope(t *testing.T, out []byte) envelope {
	t.Helper()
	var reply envelope
	if err := json.Unmarshal(lastJSON(out), &reply); err != nil {
		t.Fatalf("the reply is not a JSON envelope: %v\n%s", err, out)
	}
	return reply
}

// refusal reads the error envelope of a command that must fail, from stdout
// or, when the client writes its error there, from stderr. It is curried so a
// command's two results pass straight in: refusal(t)(fixture.run(...)).
func refusal(t *testing.T) func([]byte, error) envelope {
	return func(out []byte, err error) envelope {
		t.Helper()
		if err == nil {
			t.Fatalf("the command should be refused, it answered\n%s", out)
		}
		text := bytes.TrimSpace(out)
		if !bytes.HasPrefix(lastJSON(text), []byte("{")) {
			text = []byte(err.Error())
			if index := bytes.IndexByte(text, '{'); index >= 0 {
				text = text[index:]
			}
		}
		return readEnvelope(t, text)
	}
}

// publishedSince is every publish of operation after the first skip publishes.
func publishedSince(fixture relayFixture, skip int, operation string) []busPublish {
	_, _, publishes, _ := fixture.board.bus.snapshot()
	var found []busPublish
	for _, message := range publishes[min(skip, len(publishes)):] {
		if message.Payload["operation"] == operation {
			found = append(found, message)
		}
	}
	return found
}

func publishCount(fixture relayFixture) int {
	_, _, publishes, _ := fixture.board.bus.snapshot()
	return len(publishes)
}

func innerPayload(message busPublish) map[string]any {
	payload, _ := message.Payload["payload"].(map[string]any)
	return payload
}

// The info line is the agent's own: write and clear record it on the machine,
// the relay's heartbeat carries it as worker_info, and show says on_board only
// once the board's heartbeat answer has echoed the same line.
func TestWorkerInfoRidesTheHeartbeatUntilTheBoardEchoesIt(t *testing.T) {
	fixture, _, answers := mailReadyRelay(t)
	const line = "Paused by choice: conformance"

	out, err := fixture.run(t, fixture.bin, workerArgs(fixture, "worker", "info", "show")...)
	if err != nil {
		t.Fatalf("info show: %v\n%s", err, out)
	}
	if shown := readEnvelope(t, out); !shown.OK || shown.Result["info_text"] != "" || shown.Result["on_board"] != false {
		t.Fatalf("an agent that never set a line shows none, got %s", lastJSON(out))
	}

	if code := refusal(t)(fixture.run(t, fixture.bin, workerArgs(fixture, "worker", "info", "write")...)).Error.Code; code != "field_worker_info_arguments" {
		t.Errorf("write without its line is refused as field_worker_info_arguments, got %q", code)
	}

	out, err = fixture.run(t, fixture.bin, workerArgs(fixture, "worker", "info", "write", line)...)
	if err != nil {
		t.Fatalf("info write: %v\n%s", err, out)
	}
	if written := readEnvelope(t, out); !written.OK || written.Result["info_text"] != line || written.Result["on_board"] != false {
		t.Fatalf("a written line is recorded and not yet on the board, got %s", lastJSON(out))
	}

	skip := publishCount(fixture)
	heartbeat := answers["worker.heartbeat"]
	heartbeat["info_text"] = line
	fixture.board.bus.answer(answers)
	if out, err := fixture.relayOnce(t); err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}
	if !heartbeatCarries(publishedSince(fixture, skip, "worker.heartbeat"), line) {
		t.Fatalf("the next heartbeat should carry worker_info.text %q", line)
	}
	out, err = fixture.run(t, fixture.bin, workerArgs(fixture, "worker", "info", "show")...)
	if err != nil {
		t.Fatalf("info show: %v\n%s", err, out)
	}
	if shown := readEnvelope(t, out); shown.Result["info_text"] != line || shown.Result["on_board"] != true {
		t.Fatalf("once the board echoes the line, show says on_board, got %s", lastJSON(out))
	}

	out, err = fixture.run(t, fixture.bin, workerArgs(fixture, "worker", "info", "clear")...)
	if err != nil {
		t.Fatalf("info clear: %v\n%s", err, out)
	}
	if cleared := readEnvelope(t, out); cleared.Result["info_text"] != "" || cleared.Result["on_board"] != false {
		t.Fatalf("a cleared line is empty and not yet cleared on the board, got %s", lastJSON(out))
	}
	skip = publishCount(fixture)
	heartbeat["info_text"] = ""
	fixture.board.bus.answer(answers)
	if out, err := fixture.relayOnce(t); err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}
	if !heartbeatCarries(publishedSince(fixture, skip, "worker.heartbeat"), "") {
		t.Fatalf("after clear the next heartbeat should carry an empty worker_info.text")
	}
}

func heartbeatCarries(heartbeats []busPublish, text string) bool {
	for _, message := range heartbeats {
		info, ok := innerPayload(message)["worker_info"].(map[string]any)
		if ok && info["text"] == text {
			return true
		}
	}
	return false
}

// Out of work is said, not inferred: idle records it on the machine and queues
// a worker.idle project event in the outbox, and the relay carries it to the
// board once, keyed by the worker and the moment it went idle.
func TestIdleQueuesAWorkerIdleEventTheRelayCarries(t *testing.T) {
	fixture, worker, answers := mailReadyRelay(t)

	out, err := fixture.run(t, fixture.bin, append(workerArgs(fixture, "worker", "idle", "--reason", "finished",
		"--summary", "conformance done"), "--project-ref", mailProject)...)
	if err != nil {
		t.Fatalf("idle: %v\n%s", err, out)
	}
	reply := readEnvelope(t, out)
	idle, _ := reply.Result["idle"].(map[string]any)
	notice, _ := reply.Result["notice"].(map[string]any)
	if !reply.OK || idle["reason"] != "finished" || idle["summary"] != "conformance done" || idle["since"] == "" {
		t.Fatalf("idle should record the reason, the summary and since when, got %s", lastJSON(out))
	}
	noticePayload, _ := notice["payload"].(map[string]any)
	outboxID, _ := notice["outbox_id"].(string)
	if notice["kind"] != "event.publish" || notice["state"] != "pending" || outboxID == "" || noticePayload["kind"] != "worker.idle" {
		t.Fatalf("idle should queue a worker.idle event in the outbox, got %v", notice)
	}

	skip := publishCount(fixture)
	answers["event.publish"] = map[string]any{"accepted": true}
	fixture.board.bus.answer(answers)
	if out, err := fixture.relayOnce(t); err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}
	carried := publishedSince(fixture, skip, "event.publish")
	if len(carried) != 1 {
		t.Fatalf("the relay should carry the idle event once, carried %d", len(carried))
	}
	event := carried[0]
	payload := innerPayload(event)
	if event.Payload["object_ref"] != mailProject || payload["kind"] != "worker.idle" {
		t.Errorf("the idle event goes to its project as worker.idle, got %v", event.Payload)
	}
	if want := "idle:" + worker.name + ":" + idle["since"].(string); payload["source_event_ref"] != want {
		t.Errorf("the idle event is keyed by the worker and since when: want %q, got %v", want, payload["source_event_ref"])
	}
	if event.ObjectRef != workerPartition("conformance-card") {
		t.Errorf("event.publish went out on %q, not the Card's worker stream", event.ObjectRef)
	}

	out, err = fixture.run(t, fixture.bin, append(workerArgs(fixture, "worker", "outbox-status"), "--outbox-id", outboxID)...)
	if err != nil {
		t.Fatalf("outbox-status: %v\n%s", err, out)
	}
	if status := readEnvelope(t, out); status.Result["state"] != "sent" {
		t.Fatalf("the board's receipt should mark the idle event sent, got %s", lastJSON(out))
	}
}

// busy-until states the worker's expected finish on the board as
// worker.estimate, and answers what the board stored; a time without the note
// naming the work is refused before anything is sent, and --clear sends an
// empty estimate.
func TestBusyUntilSetsAndClearsTheBoardsEstimate(t *testing.T) {
	fixture, _, answers := mailReadyRelay(t)
	answers["worker.estimate"] = map[string]any{
		"busy_until": "2026-12-31T10:00:00Z", "busy_note": "conformance work", "busy_set_at": "2026-12-12T00:00:00Z",
	}
	fixture.board.bus.answer(answers)

	skip := publishCount(fixture)
	code := refusal(t)(runWhileRelaying(t, fixture, append(workerArgs(fixture, "worker", "busy-until", "2026-12-31T10:00Z"),
		"--project-ref", mailProject)...)).Error.Code
	if code != "work_worker_estimate_note_required" {
		t.Errorf("a time without --note is refused as work_worker_estimate_note_required, got %q", code)
	}
	if sent := publishedSince(fixture, skip, "worker.estimate"); len(sent) != 0 {
		t.Fatalf("a refused estimate sends nothing, sent %d", len(sent))
	}

	out, err := runWhileRelaying(t, fixture, append(workerArgs(fixture, "worker", "busy-until", "2026-12-31T10:00Z",
		"--note", "conformance work"), "--project-ref", mailProject)...)
	if err != nil {
		t.Fatalf("busy-until: %v\n%s", err, out)
	}
	reply := readEnvelope(t, out)
	if !reply.OK || reply.Result["busy_until"] != "2026-12-31T10:00:00Z" || reply.Result["busy_note"] != "conformance work" {
		t.Fatalf("busy-until answers what the board stored, got %s", lastJSON(out))
	}
	sent := publishedSince(fixture, skip, "worker.estimate")
	if len(sent) != 1 {
		t.Fatalf("busy-until sends one worker.estimate, sent %d", len(sent))
	}
	payload := innerPayload(sent[0])
	if sent[0].Payload["object_ref"] != "work:worker:self" || !sameInstant(payload["busy_until"], "2026-12-31T10:00:00Z") ||
		payload["note"] != "conformance work" || payload["project_ref"] != mailProject {
		t.Errorf("the estimate names the worker itself, the time, the note and the project, got %v", sent[0].Payload)
	}
	if sent[0].ObjectRef != workerPartition("conformance-card") {
		t.Errorf("worker.estimate went out on %q, not the Card's worker stream", sent[0].ObjectRef)
	}

	skip = publishCount(fixture)
	out, err = runWhileRelaying(t, fixture, append(workerArgs(fixture, "worker", "busy-until", "--clear"),
		"--project-ref", mailProject)...)
	if err != nil || !readEnvelope(t, out).OK {
		t.Fatalf("busy-until --clear: %v\n%s", err, out)
	}
	sent = publishedSince(fixture, skip, "worker.estimate")
	if len(sent) != 1 || innerPayload(sent[0])["busy_until"] != "" {
		t.Fatalf("--clear sends one estimate with an empty time, got %v", sent)
	}
}

// coordinate passes any canonical operation through the worker's Card: the
// relay publishes it on the Card's worker stream with its object and payload,
// the board's answer comes back as the result, and the board's refusal comes
// back as the command's error with the board's code.
func TestCoordinatePassesAnOperationThroughTheCard(t *testing.T) {
	fixture, _, answers := mailReadyRelay(t)
	item := map[string]any{"item_key": "W1", "title": "Conformance item"}
	answers["project.plan.item"] = item
	fixture.board.bus.answer(answers)

	skip := publishCount(fixture)
	out, err := runWhileRelaying(t, fixture, append(workerArgs(fixture, "coordinate", "project.plan.item"),
		"--object-ref", mailProject, "--payload-json", `{"item_key":"W1"}`)...)
	if err != nil {
		t.Fatalf("coordinate: %v\n%s", err, out)
	}
	reply := readEnvelope(t, out)
	object, _ := reply.Result["object"].(map[string]any)
	if !reply.OK || reply.Result["operation"] != "project.plan.item" || object["title"] != "Conformance item" {
		t.Fatalf("coordinate answers the board's object, got %s", lastJSON(out))
	}
	sent := publishedSince(fixture, skip, "project.plan.item")
	if len(sent) != 1 {
		t.Fatalf("coordinate publishes the operation once, published %d", len(sent))
	}
	if sent[0].Payload["object_ref"] != mailProject || innerPayload(sent[0])["item_key"] != "W1" {
		t.Errorf("the operation carries its object and payload, got %v", sent[0].Payload)
	}
	if sent[0].ObjectRef != workerPartition("conformance-card") {
		t.Errorf("the operation went out on %q, not the Card's worker stream", sent[0].ObjectRef)
	}

	delete(answers, "project.plan.item")
	fixture.board.bus.answer(answers)
	code := refusal(t)(runWhileRelaying(t, fixture, append(workerArgs(fixture, "coordinate", "project.plan.item"),
		"--object-ref", mailProject, "--payload-json", `{"item_key":"W1"}`)...)).Error.Code
	if code != "conformance_unscripted" {
		t.Errorf("the board's refusal comes back with the board's code, got %q", code)
	}
}

// report sends an assignment's report through the outbox as assignment.report,
// waits for the board's receipt, and answers it; the same report again (its
// source event) is a replay that sends nothing new.
func TestReportCarriesAnAssignmentReportThroughTheOutbox(t *testing.T) {
	fixture, _, answers := mailReadyRelay(t)
	const assignment = "work:assignment:conformance-1"
	answers["assignment.report"] = map[string]any{"assignment_ref": assignment, "state": "working", "ownership_version": 3}
	fixture.board.bus.answer(answers)
	report := append(workerArgs(fixture, "worker", "report"), "--project-ref", mailProject,
		"--assignment-ref", assignment, "--ownership-version", "3", "--state", "working",
		"--summary", "conformance progress", "--source-event-ref", "conformance:report:1", "--wait-seconds", "30")

	skip := publishCount(fixture)
	out, err := runWhileRelaying(t, fixture, report...)
	if err != nil {
		t.Fatalf("report: %v\n%s", err, out)
	}
	reply := readEnvelope(t, out)
	if !reply.OK || reply.Result["outbox_state"] != "sent" || reply.Result["remote_disposition"] != "accepted" ||
		reply.Result["state"] != "working" || reply.Result["outbox_id"] == "" || reply.Result["replayed"] != false {
		t.Fatalf("report answers the board's receipt for its outbox row, got %s", lastJSON(out))
	}
	sent := publishedSince(fixture, skip, "assignment.report")
	if len(sent) != 1 {
		t.Fatalf("report publishes assignment.report once, published %d", len(sent))
	}
	payload := innerPayload(sent[0])
	if sent[0].Payload["object_ref"] != assignment || payload["state"] != "working" ||
		payload["summary"] != "conformance progress" || payload["source_event_ref"] != "conformance:report:1" ||
		payload["ownership_version"] != float64(3) {
		t.Errorf("the report names its assignment, state, summary, source event and ownership version, got %v", sent[0].Payload)
	}
	if sent[0].ObjectRef != workerPartition("conformance-card") {
		t.Errorf("assignment.report went out on %q, not the Card's worker stream", sent[0].ObjectRef)
	}

	skip = publishCount(fixture)
	out, err = runWhileRelaying(t, fixture, report...)
	if err != nil {
		t.Fatalf("report again: %v\n%s", err, out)
	}
	again := readEnvelope(t, out)
	if again.Result["replayed"] != true || again.Result["outbox_id"] != reply.Result["outbox_id"] {
		t.Fatalf("the same report again replays its outbox row, got %s", lastJSON(out))
	}
	if resent := publishedSince(fixture, skip, "assignment.report"); len(resent) != 0 {
		t.Fatalf("a replayed report sends nothing new, sent %d", len(resent))
	}
}

// sameInstant is true when value is a time naming the same instant as want, in any of the forms a client may send
// (with or without seconds): the board parses the time, so the contract is the instant, not its spelling.
func sameInstant(value any, want string) bool {
	text, _ := value.(string)
	wanted, err := time.Parse(time.RFC3339, want)
	if err != nil {
		return false
	}
	for _, layout := range []string{time.RFC3339Nano, "2006-01-02T15:04Z07:00"} {
		if parsed, err := time.Parse(layout, text); err == nil {
			return parsed.Equal(wanted)
		}
	}
	return false
}
