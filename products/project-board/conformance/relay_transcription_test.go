package conformance

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

// Transcription in the relay: the machine's relay runs the transcription jobs
// the board sends it, with no agent woken. The board's contract, as the
// relay meets it on the Data Bus:
//
//   - the relay publishes its readiness among the worker's capabilities:
//     "transcriber" when it can run a job, "transcriber-preparing" while the
//     model downloads, "transcriber-off" when the machine's switch is off
//     (`pb host configure --transcribe off`);
//   - on a connection, and on a quiet transcription_job_available notice
//     (routed mail the relay settles itself, never an inbox file), the relay
//     drains the project: transcriber.job.claim until it answers no dispatch,
//     and transcriber.job.result once per claimed job;
//   - a dispatch's recording_url reaches the speech program only, as the
//     job's audio.url on stdin; the relay never publishes, logs or stores it.
//
// The speech programs are a deterministic stand-in (speechStub), so no model,
// audio or network is involved.

// speechJobID and speechRecording are what the stand-in board dispatches.
const (
	speechJobID      = "conformance-job-1"
	speechTranscript = "conformance transcript"
	// speechRecordingToken marks the recording URL, so a leak of it anywhere is found by a search.
	speechRecordingToken = "conformance-recording-token-7c1e"
)

// speechStub stands in for the kdcube-speech wheel pb ships the programs with:
// the same layout (kdcube_speech/bin/speech, whisper-server, ffmpeg) and the
// same paths() contract, on PYTHONPATH ahead of an installed wheel. Its speech
// program records each command line in log/argv and each job read from stdin
// in log/jobs.
//
// A client that finds the programs another way needs this one helper changed;
// the cases read only the log.
type speechStub struct {
	root, log string
}

// speechTranscribes and speechCrashes are what the stand-in's transcribe-job does.
const (
	speechTranscribes = "transcribes"
	speechCrashes     = "crashes"
)

func newSpeechStub(t *testing.T, transcribe string, modelPresent bool) speechStub {
	t.Helper()
	root := t.TempDir()
	stub := speechStub{root: root, log: filepath.Join(root, "log")}
	bin := filepath.Join(root, "kdcube_speech", "bin")
	for _, dir := range []string{bin, stub.log} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	paths := `"""A stand-in for the kdcube-speech wheel: the programs its paths() names."""
from pathlib import Path


def paths():
    bin_dir = Path(__file__).resolve().parent / "bin"
    return {"speech": str(bin_dir / "speech"), "whisper_server": str(bin_dir / "whisper-server"),
            "ffmpeg": str(bin_dir / "ffmpeg")}
`
	if err := os.WriteFile(filepath.Join(root, "kdcube_speech", "__init__.py"), []byte(paths), 0o644); err != nil {
		t.Fatal(err)
	}
	outcome := map[string]any{
		"schema": "speech.job-outcome.v1", "job_id": speechJobID, "state": "transcribed",
		"transcript": map[string]any{"text": speechTranscript, "language": "en", "segments": []any{}},
	}
	encoded, err := json.Marshal(outcome)
	if err != nil {
		t.Fatal(err)
	}
	run := fmt.Sprintf("printf '%%s\\n' '%s'", encoded)
	if transcribe == speechCrashes {
		run = "echo 'the stand-in speech crashed' >&2; exit 3"
	}
	speech := fmt.Sprintf(`#!/bin/sh
log='%s'
printf '%%s\n' "$*" >> "$log/argv"
case "$1" in
models)
	case "$*" in *--download=true*) : > "$log/model"; exit 0 ;; esac
	[ -e "$log/model" ] && exit 0
	exit 1 ;;
transcribe-job)
	cat >> "$log/jobs"
	printf '\n' >> "$log/jobs"
	%s ;;
esac
exit 2
`, stub.log, run)
	programs := map[string]string{"speech": speech, "whisper-server": "#!/bin/sh\nexit 0\n", "ffmpeg": "#!/bin/sh\nexit 0\n"}
	for name, body := range programs {
		if err := os.WriteFile(filepath.Join(bin, name), []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if modelPresent {
		if err := os.WriteFile(filepath.Join(stub.log, "model"), nil, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return stub
}

// env is what the relay needs to find the stand-in.
func (s speechStub) env() []string { return []string{"PYTHONPATH=" + s.root} }

// commands are the stand-in speech's command lines, in order.
func (s speechStub) commands(t *testing.T) []string {
	t.Helper()
	return s.lines(t, "argv")
}

// jobs are the speech.job.v1 documents the stand-in read from stdin.
func (s speechStub) jobs(t *testing.T) []map[string]any {
	t.Helper()
	var jobs []map[string]any
	for _, line := range s.lines(t, "jobs") {
		var job map[string]any
		if err := json.Unmarshal([]byte(line), &job); err != nil {
			t.Fatalf("speech read a job that is not JSON: %v: %s", err, line)
		}
		jobs = append(jobs, job)
	}
	return jobs
}

func (s speechStub) lines(t *testing.T, name string) []string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(s.log, name))
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		t.Fatal(err)
	}
	var lines []string
	for _, line := range strings.Split(string(data), "\n") {
		if strings.TrimSpace(line) != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

// transcriptionRelay admits one Codex channel attending mailProject, with the
// speech stand-in on the relay's path. The answers stay the case's to extend.
func transcriptionRelay(t *testing.T, stub speechStub) (relayFixture, map[string]map[string]any) {
	t.Helper()
	fixture, worker := newAdmittedRelayFixture(t)
	fixture.env = append(fixture.env, stub.env()...)
	runningAgent(t, "conformance-session")
	answers := map[string]map[string]any{
		"worker.publish": {
			"worker_name": worker.name, "worker_ref": "work:worker:" + worker.name, "pool_status": "active",
			"attendances": []any{map[string]any{"project_ref": mailProject}},
		},
		"control.pull": {"lease_id": "", "items": []any{}},
		"worker.heartbeat": {
			"assignment_project": map[string]any{"project_id": "mail-example", "title": "Mail example"},
			"mail_recipients":    []any{map[string]any{"worker_name": worker.name, "worker_alias": "conformance"}},
		},
		"control.acknowledge":    {"state": "acknowledged"},
		"control.refuse":         {"state": "refused"},
		"transcriber.job.result": {"state": "accepted"},
	}
	return fixture, answers
}

// speechDispatch is a pb.transcriber.dispatch.v1 the stand-in board hands out.
func speechDispatch(fixture relayFixture, leaseSeconds int) map[string]any {
	return map[string]any{
		"schema": "pb.transcriber.dispatch.v1", "dispatch_id": "conformance-dispatch-1",
		"lease_id": "conformance-dispatch-lease", "job_id": speechJobID,
		"recording_url":           fixture.board.origin() + "/conformance-recording/" + speechRecordingToken,
		"language":                "en",
		"lease_seconds_remaining": leaseSeconds,
		"lease_expires_at":        "2026-12-11T00:10:00Z",
	}
}

// claimAnswer is the board's answer to transcriber.job.claim: one dispatch, or none (null).
func claimAnswer(dispatch map[string]any) busOutcome {
	var value any
	if dispatch != nil {
		value = dispatch
	}
	return busOutcome{Data: map[string]any{"ok": true, "operation": "transcriber.job.claim",
		"object": map[string]any{"state": "claimed", "dispatch": value}}}
}

// transcriptionNotice is the board's quiet notice, as one leased control: routed
// mail from the board whose mail payload is {"transcription_job_available": {...}}.
func transcriptionNotice(t *testing.T, worker string) map[string]any {
	t.Helper()
	payload := map[string]any{
		"subject": "Transcription job", "body": "A recording waits for a transcriber.",
		"mail": map[string]any{
			"kind": "update", "subject": "Transcription job", "body": "A recording waits for a transcriber.",
			"payload": map[string]any{"transcription_job_available": map[string]any{"project_ref": mailProject}},
		},
	}
	return map[string]any{
		"lease_id": "conformance-notice-lease",
		"items": []any{map[string]any{
			"ref": transcriptionNoticeRef, "kind": "mail", "sender": "control-plane",
			"project_ref": mailProject, "recipient": worker, "subject": "Transcription job",
			"payload": payload, "payload_hash": controlHash(t, payload), "created_at": "2026-12-11T00:00:00Z",
		}},
	}
}

const transcriptionNoticeRef = "work:control:20261211T000000000000Z:command_conformance:transcription-job"

// lockedBuffer collects a running process's output for reading while it runs.
type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) Bytes() []byte {
	b.mu.Lock()
	defer b.mu.Unlock()
	return append([]byte(nil), b.buf.Bytes()...)
}

// runningRelay is the relay under test as the service runs it: cycle after
// cycle, until it is stopped. A transcription drain runs beside the channel's
// turn, so a one-cycle relay (`--once`) ends before it.
type runningRelay struct {
	cmd      *exec.Cmd
	output   *lockedBuffer
	exited   chan struct{} // closed once cmd.Wait has returned; nothing else reads the process state
	waitErr  error         // cmd.Wait's result, written before exited is closed and read only after
	stopOnce sync.Once
}

func (f relayFixture) startRelay(t *testing.T) *runningRelay {
	t.Helper()
	cmd := exec.Command(f.relayBin, "relay", "--config", f.config)
	cmd.Dir, cmd.Env = f.home, f.env
	output := &lockedBuffer{}
	cmd.Stdout, cmd.Stderr = output, output
	if err := cmd.Start(); err != nil {
		t.Fatalf("start the relay: %v", err)
	}
	relay := &runningRelay{cmd: cmd, output: output, exited: make(chan struct{})}
	go func() {
		relay.waitErr = cmd.Wait()
		close(relay.exited)
	}()
	t.Cleanup(func() { relay.stop(t) })
	return relay
}

// stop ends the relay by its own PID: SIGTERM, then SIGKILL if it outlives 20 s. It is idempotent: the first call
// signals and waits for the goroutine running cmd.Wait to finish, and every call returns once that has happened.
func (r *runningRelay) stop(t *testing.T) []byte {
	t.Helper()
	r.stopOnce.Do(func() {
		select {
		case <-r.exited:
			return
		default:
		}
		_ = r.cmd.Process.Signal(syscall.SIGTERM)
		select {
		case <-r.exited:
		case <-time.After(20 * time.Second):
			_ = r.cmd.Process.Kill()
			<-r.exited
			t.Errorf("the relay outlived SIGTERM by 20 s")
		}
	})
	<-r.exited
	return r.output.Bytes()
}

// waitFor polls until ready holds, or fails the case naming what it waited for.
func (r *runningRelay) waitFor(t *testing.T, what string, ready func() bool) {
	t.Helper()
	deadline := time.Now().Add(90 * time.Second)
	for !ready() {
		select {
		case <-r.exited:
			t.Fatalf("the relay ended while waiting for %s: %v\n%s", what, r.waitErr, tail(r.output.Bytes()))
		default:
		}
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s\n%s", what, tail(r.output.Bytes()))
		}
		time.Sleep(200 * time.Millisecond)
	}
}

func tail(out []byte) string {
	if len(out) > 4000 {
		out = out[len(out)-4000:]
	}
	return string(out)
}

// published are the publishes of one operation, in order.
func published(f relayFixture, operation string) []busPublish {
	_, _, publishes, _ := f.board.bus.snapshot()
	var found []busPublish
	for _, message := range publishes {
		if message.Payload["operation"] == operation {
			found = append(found, message)
		}
	}
	return found
}

// capabilitiesPublished is every capability set the relay published for the worker, in order.
func capabilitiesPublished(f relayFixture) [][]string {
	var sets [][]string
	for _, message := range published(f, "worker.publish") {
		payload, _ := message.Payload["payload"].(map[string]any)
		values, _ := payload["capabilities"].([]any)
		var set []string
		for _, value := range values {
			if text, ok := value.(string); ok {
				set = append(set, text)
			}
		}
		sets = append(sets, set)
	}
	return sets
}

func publishedCapability(f relayFixture, capability string) bool {
	for _, set := range capabilitiesPublished(f) {
		if slices.Contains(set, capability) {
			return true
		}
	}
	return false
}

// settledNotice is the relay's settlement of the transcription notice, or nil.
func settledNotice(f relayFixture) *busPublish {
	for _, operation := range []string{"control.acknowledge", "control.refuse"} {
		for _, message := range published(f, operation) {
			if message.Payload["object_ref"] == transcriptionNoticeRef {
				return &message
			}
		}
	}
	return nil
}

// noRecordingURL checks that the recording URL reached nothing but speech: no
// publish, no relay output and no file under the client's home holds it.
func noRecordingURL(t *testing.T, f relayFixture, output []byte) {
	t.Helper()
	_, _, publishes, _ := f.board.bus.snapshot()
	for _, message := range publishes {
		raw, _ := json.Marshal(message)
		if bytes.Contains(raw, []byte(speechRecordingToken)) {
			t.Errorf("%v published the recording URL", message.Payload["operation"])
		}
	}
	if bytes.Contains(output, []byte(speechRecordingToken)) {
		t.Errorf("the relay printed the recording URL")
	}
	_ = filepath.WalkDir(f.home, func(path string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() || !entry.Type().IsRegular() {
			return nil
		}
		data, readErr := os.ReadFile(path)
		if readErr == nil && bytes.Contains(data, []byte(speechRecordingToken)) {
			t.Errorf("the client stored the recording URL in %s", strings.TrimPrefix(path, f.home))
		}
		return nil
	})
}

// workerName is the admitted channel's worker, from the board's answers.
func workerName(answers map[string]map[string]any) string {
	name, _ := answers["worker.publish"]["worker_name"].(string)
	return name
}

// Switched off, the machine offers nothing: its capability says "off", it
// claims no job, its speech never runs, and a notice that reaches it anyway is
// refused, so the board ends that dispatch at once.
func TestRelayTranscriptionOffClaimsNothingAndDeclinesTheNotice(t *testing.T) {
	stub := newSpeechStub(t, speechTranscribes, true)
	fixture, answers := transcriptionRelay(t, stub)
	if out, err := fixture.run(t, fixture.bin, "host", "configure", "--config", fixture.config, "--transcribe", "off"); err != nil {
		t.Fatalf("host configure --transcribe off: %v\n%s", err, out)
	}
	answer := answerWith(answers)
	var mu sync.Mutex
	noticeSent := false
	fixture.board.bus.script(func(message busPublish) busOutcome {
		if message.Payload["operation"] == "transcriber.job.claim" {
			return claimAnswer(speechDispatch(fixture, 600))
		}
		if message.Payload["operation"] == "control.pull" && publishedCapability(fixture, "transcriber-off") {
			mu.Lock()
			first := !noticeSent
			noticeSent = true
			mu.Unlock()
			if first {
				return busOutcome{Data: map[string]any{"ok": true, "operation": "control.pull",
					"object": transcriptionNotice(t, workerName(answers))}}
			}
		}
		return answer(message)
	})

	relay := fixture.startRelay(t)
	relay.waitFor(t, "the notice's settlement", func() bool { return settledNotice(fixture) != nil })
	// The connection's drain would claim by now; give it two more seconds to show it doesn't.
	time.Sleep(2 * time.Second)
	output := relay.stop(t)

	if !publishedCapability(fixture, "transcriber-off") {
		t.Errorf("the switched-off machine should publish transcriber-off, published %v", capabilitiesPublished(fixture))
	}
	for _, capability := range []string{"transcriber", "transcriber-preparing"} {
		if publishedCapability(fixture, capability) {
			t.Errorf("a switched-off machine offered %q", capability)
		}
	}
	settle := settledNotice(fixture)
	if settle.Payload["operation"] != "control.refuse" {
		t.Errorf("the notice should be refused while switched off, got %v", settle.Payload["operation"])
	}
	payload, _ := settle.Payload["payload"].(map[string]any)
	result, _ := payload["result"].(map[string]any)
	if declined, _ := result["transcriber"].(map[string]any); declined["declined"] != "switched_off" {
		t.Errorf("the refusal should name the switch, got result %v", payload["result"])
	}
	if claims := published(fixture, "transcriber.job.claim"); len(claims) != 0 {
		t.Errorf("a switched-off machine claimed %d jobs", len(claims))
	}
	if commands := stub.commands(t); len(commands) != 0 {
		t.Errorf("a switched-off machine ran speech: %q", commands)
	}
	noRecordingURL(t, fixture, output)
	out, err := fixture.run(t, fixture.bin, "worker", "receive", "--config", fixture.config,
		"--runtime-kind", "codex", "--runtime-session-id", "conformance-session")
	var received struct {
		OK     bool `json:"ok"`
		Result struct {
			Items []any `json:"items"`
		} `json:"result"`
	}
	if err != nil || json.Unmarshal(lastJSON(out), &received) != nil || !received.OK || len(received.Result.Items) != 0 {
		t.Errorf("the notice should never reach the agent's inbox: %v\n%s", err, lastJSON(out))
	}
}

// On with the model ready, a connection drains the attended project: one
// claim answers a dispatch, speech runs that job with the recording as its
// audio URL on stdin, and the outcome goes back once as transcriber.job.result
// with the dispatch's ids; the next claim answers none and the drain ends.
func TestRelayTranscribesOneJobAndReturnsOneResult(t *testing.T) {
	stub := newSpeechStub(t, speechTranscribes, true)
	fixture, answers := transcriptionRelay(t, stub)
	answer := answerWith(answers)
	var mu sync.Mutex
	claims := 0
	fixture.board.bus.script(func(message busPublish) busOutcome {
		if message.Payload["operation"] == "transcriber.job.claim" {
			mu.Lock()
			claims++
			first := claims == 1
			mu.Unlock()
			if first {
				return claimAnswer(speechDispatch(fixture, 600))
			}
			return claimAnswer(nil)
		}
		return answer(message)
	})

	relay := fixture.startRelay(t)
	relay.waitFor(t, "the result and the claim that ends the drain", func() bool {
		return len(published(fixture, "transcriber.job.result")) == 1 && len(published(fixture, "transcriber.job.claim")) >= 2
	})
	output := relay.stop(t)

	if !publishedCapability(fixture, "transcriber") {
		t.Errorf("a ready machine should publish transcriber, published %v", capabilitiesPublished(fixture))
	}
	for _, claim := range published(fixture, "transcriber.job.claim") {
		if claim.Payload["object_ref"] != mailProject {
			t.Errorf("the claim should be in the attended project, targets %v", claim.Payload["object_ref"])
		}
	}
	results := published(fixture, "transcriber.job.result")
	if len(results) != 1 {
		t.Fatalf("one job should give one result, published %d", len(results))
	}
	result := results[0]
	if result.Payload["object_ref"] != mailProject {
		t.Errorf("the result should be in the job's project, targets %v", result.Payload["object_ref"])
	}
	if result.ObjectRef != workerPartition("conformance-card") {
		t.Errorf("the result went out on %q, not the Card's worker stream", result.ObjectRef)
	}
	payload, _ := result.Payload["payload"].(map[string]any)
	if payload["dispatch_id"] != "conformance-dispatch-1" || payload["lease_id"] != "conformance-dispatch-lease" {
		t.Errorf("the result should name the dispatch and its lease, got %v", payload)
	}
	outcome, _ := payload["outcome"].(map[string]any)
	transcript, _ := outcome["transcript"].(map[string]any)
	if outcome["schema"] != "speech.job-outcome.v1" || outcome["job_id"] != speechJobID ||
		outcome["state"] != "transcribed" || transcript["text"] != speechTranscript {
		t.Errorf("the result should carry speech's outcome as it was, got %v", outcome)
	}

	jobs := stub.jobs(t)
	if len(jobs) != 1 {
		t.Fatalf("speech should run the one job, ran %d", len(jobs))
	}
	audio, _ := jobs[0]["audio"].(map[string]any)
	wantURL := fixture.board.origin() + "/conformance-recording/" + speechRecordingToken
	if jobs[0]["schema"] != "speech.job.v1" || jobs[0]["id"] != speechJobID || audio["url"] != wantURL ||
		jobs[0]["language"] != "en" {
		t.Errorf("speech should read the dispatch as a speech.job.v1 with the recording as audio.url, got %v", jobs[0])
	}
	var ran, probed bool
	for _, command := range stub.commands(t) {
		fields := strings.Fields(command)
		switch {
		case len(fields) > 0 && fields[0] == "transcribe-job":
			ran = true
			if !slices.Contains(fields, "--download=false") || fields[len(fields)-1] != "-" {
				t.Errorf("a job runs without a model download and reads stdin, got %q", command)
			}
		case strings.Contains(command, "--download=true"):
			t.Errorf("a present model should not be downloaded: %q", command)
		case len(fields) > 1 && fields[0] == "models" && fields[1] == "ensure":
			probed = true
		}
	}
	if !probed || !ran {
		t.Errorf("the relay should check the model, then run the job, ran %q", stub.commands(t))
	}
	noRecordingURL(t, fixture, output)
}

// A notice for the project is the relay's to settle while the machine is
// ready: it acknowledges it (no inbox file, no wake) and drains that project,
// whose claim then answers the job.
func TestRelaySettlesATranscriptionNoticeAndDrainsItsProject(t *testing.T) {
	stub := newSpeechStub(t, speechTranscribes, true)
	fixture, answers := transcriptionRelay(t, stub)
	answer := answerWith(answers)
	var mu sync.Mutex
	noticeSent, dispatched := false, false
	fixture.board.bus.script(func(message busPublish) busOutcome {
		switch message.Payload["operation"] {
		case "control.pull":
			// The notice waits until the board has seen the machine ready, as the board offers jobs only then.
			if publishedCapability(fixture, "transcriber") {
				mu.Lock()
				first := !noticeSent
				noticeSent = true
				mu.Unlock()
				if first {
					return busOutcome{Data: map[string]any{"ok": true, "operation": "control.pull",
						"object": transcriptionNotice(t, workerName(answers))}}
				}
			}
		case "transcriber.job.claim":
			// The job is the notice's: until the relay acknowledged it, the project has none.
			if settle := settledNotice(fixture); settle != nil && settle.Payload["operation"] == "control.acknowledge" {
				mu.Lock()
				first := !dispatched
				dispatched = true
				mu.Unlock()
				if first {
					return claimAnswer(speechDispatch(fixture, 600))
				}
			}
			return claimAnswer(nil)
		}
		return answer(message)
	})

	relay := fixture.startRelay(t)
	relay.waitFor(t, "the notice's job result", func() bool { return len(published(fixture, "transcriber.job.result")) == 1 })
	output := relay.stop(t)

	settle := settledNotice(fixture)
	if settle == nil || settle.Payload["operation"] != "control.acknowledge" {
		t.Fatalf("a ready machine should acknowledge the notice, got %v", settle)
	}
	if payload, _ := settle.Payload["payload"].(map[string]any); payload["lease_id"] != "conformance-notice-lease" {
		t.Errorf("the settlement should hold the notice's lease, got %v", payload)
	}
	if jobs := stub.jobs(t); len(jobs) != 1 {
		t.Errorf("the notice's job should run once, ran %d", len(jobs))
	}
	out, err := fixture.run(t, fixture.bin, "worker", "receive", "--config", fixture.config,
		"--runtime-kind", "codex", "--runtime-session-id", "conformance-session")
	var received struct {
		OK     bool `json:"ok"`
		Result struct {
			Items []any `json:"items"`
		} `json:"result"`
	}
	if err != nil || json.Unmarshal(lastJSON(out), &received) != nil || !received.OK || len(received.Result.Items) != 0 {
		t.Errorf("the notice should never reach the agent's inbox: %v\n%s", err, lastJSON(out))
	}
	noRecordingURL(t, fixture, output)
}

// A job this machine could not run is handed back at once, never left to its
// lease: a speech that ends without an outcome, and a lease too short to run
// in, each return a failed outcome marked machine_not_run, so the service
// hands the job to its next provider. The short lease runs no speech at all.
func TestRelayHandsBackAJobItCouldNotRun(t *testing.T) {
	cases := []struct {
		name, transcribe string
		leaseSeconds     int
		speechRuns       bool
	}{
		{"speech crashes", speechCrashes, 600, true},
		// lease_seconds_remaining less the 30 s kept for the result leaves under the 10 s a run needs
		{"lease too short", speechTranscribes, 35, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			stub := newSpeechStub(t, c.transcribe, true)
			fixture, answers := transcriptionRelay(t, stub)
			answer := answerWith(answers)
			var mu sync.Mutex
			claims := 0
			fixture.board.bus.script(func(message busPublish) busOutcome {
				if message.Payload["operation"] == "transcriber.job.claim" {
					mu.Lock()
					claims++
					first := claims == 1
					mu.Unlock()
					if first {
						return claimAnswer(speechDispatch(fixture, c.leaseSeconds))
					}
					return claimAnswer(nil)
				}
				return answer(message)
			})
			relay := fixture.startRelay(t)
			relay.waitFor(t, "the handed-back result", func() bool { return len(published(fixture, "transcriber.job.result")) == 1 })
			output := relay.stop(t)

			payload, _ := published(fixture, "transcriber.job.result")[0].Payload["payload"].(map[string]any)
			outcome, _ := payload["outcome"].(map[string]any)
			errorText, _ := outcome["error"].(string)
			if outcome["state"] != "failed" || outcome["job_id"] != speechJobID || !strings.HasPrefix(errorText, "machine_not_run: ") {
				t.Errorf("the job should come back failed as machine_not_run, got %v", outcome)
			}
			if ran := len(stub.jobs(t)) > 0; ran != c.speechRuns {
				t.Errorf("speech ran=%v, want %v", ran, c.speechRuns)
			}
			noRecordingURL(t, fixture, output)
		})
	}
}

// Without the model, the machine says it is preparing while speech downloads
// it, once, then says it is ready.
func TestRelayPublishesPreparingWhileTheModelDownloads(t *testing.T) {
	stub := newSpeechStub(t, speechTranscribes, false)
	fixture, answers := transcriptionRelay(t, stub)
	answer := answerWith(answers)
	fixture.board.bus.script(func(message busPublish) busOutcome {
		if message.Payload["operation"] == "transcriber.job.claim" {
			return claimAnswer(nil)
		}
		return answer(message)
	})
	relay := fixture.startRelay(t)
	relay.waitFor(t, "the ready capability", func() bool { return publishedCapability(fixture, "transcriber") })
	relay.stop(t)

	preparing, ready := -1, -1
	for index, set := range capabilitiesPublished(fixture) {
		if preparing < 0 && slices.Contains(set, "transcriber-preparing") {
			preparing = index
		}
		if ready < 0 && slices.Contains(set, "transcriber") {
			ready = index
		}
	}
	if preparing < 0 || ready < 0 || preparing >= ready { // one publication holding both is not "before"
		t.Errorf("transcriber-preparing should come before transcriber, published %v", capabilitiesPublished(fixture))
	}
	downloads := 0
	scanner := bufio.NewScanner(strings.NewReader(strings.Join(stub.commands(t), "\n")))
	for scanner.Scan() {
		if strings.HasPrefix(scanner.Text(), "models ensure") && strings.Contains(scanner.Text(), "--download=true") {
			downloads++
		}
	}
	if downloads != 1 {
		t.Errorf("speech should download the model once, ran %q", stub.commands(t))
	}
}
