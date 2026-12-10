package conformance

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"sync"
	"testing"
	"time"
)

const mailProject = "work:project:mail-example"
const mailSession = "mail-reader"
const mailPeer = "codex-mail-sender"
const mailRef = "work:mail:20261210T201355782361Z:mail_072c1b2c5d60408aae15a04faa43c093:synthetic-question"

type mailObject = map[string]any

func seedMailJSON(t *testing.T, root, name string, value mailObject) {
	t.Helper()
	path := filepath.Join(root, name)
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
}

func seedWorkerMailbox(t *testing.T, field string) {
	t.Helper()
	const schema = "problem-board.shared-field.v1"
	root := filepath.Join(field, ".problem-board")
	seedMailJSON(t, root, "manifest.json", mailObject{"schema": schema, "field_id": "mail-fixture", "revision": 1})
	seedMailJSON(t, root, "projects/mail-example/project.json", mailObject{
		"schema": schema, "project_id": "mail-example", "project_ref": mailProject,
		"title": "Mail example", "owner": "operator", "status": "planning", "revision": 1,
	})
	for _, session := range []string{mailSession, "mail-sender"} {
		name := "codex-" + session
		seedMailJSON(t, root, "workers/"+name+".json", mailObject{
			"schema": schema, "worker_name": name, "worker_identity": "codex:" + session,
			"runtime_kind": "codex", "runtime_session_id": session, "revision": 1,
			"attended_project_refs": []string{mailProject}, "pool_status": "active",
			"control_plane_state": "local_only",
			"listener":            mailObject{"session_id": session, "state": "waiting", "revision": 1},
		})
	}
	const id = "mail_072c1b2c5d60408aae15a04faa43c093"
	mailbox := filepath.Join(root, "projects/mail-example/mail/codex-mail-reader")
	attachment := seedMailAttachment(t, mailbox)
	seedMailJSON(t, mailbox, "inbox/"+id+".json", mailObject{
		"schema": "problem-board.local-mail.v1", "project_ref": mailProject,
		"message_id": id, "message_ref": mailRef, "sender": mailPeer, "recipient": "codex-" + mailSession,
		"kind": "request", "subject": "Synthetic question", "body": "Synthetic body.", "payload": mailObject{},
		"created_at": "2026-12-10T20:13:55.782361Z", "state": "pending", "delivery_status": "pending",
		"content_hash":    "3094ef127c647e1ec17465bacfa47a44ddd1f35cd1497730321567789f2b6616",
		"idempotency_key": "inbound-example", "correlation_id": id, "attachments": []mailObject{attachment}, "attachment_count": 1,
	})
}

func mailCommand(ctx context.Context, bin, home, config, subcommand string, args ...string) *exec.Cmd {
	flags := []string{"--format", "json", "worker", subcommand, "--config", config,
		"--runtime-kind", "codex", "--runtime-session-id", mailSession}
	cmd := exec.CommandContext(ctx, bin, append(flags, args...)...)
	cmd.Dir = home
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + home, "XDG_CONFIG_HOME=" + filepath.Join(home, "config"),
		"XDG_STATE_HOME=" + filepath.Join(home, "xdg-state"), "NO_PROXY=127.0.0.1"}
	return cmd
}

func runMailCommand(t *testing.T, bin, home, config string, wantExit int, subcommand string, args ...string) mailObject {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	cmd := mailCommand(ctx, bin, home, config, subcommand, args...)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, err := cmd.Output()
	if ctx.Err() != nil {
		t.Fatal(ctx.Err())
	}
	if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != wantExit {
		t.Fatalf("%s exit mismatch (want %d): %v\n%s\n%s", subcommand, wantExit, err, out, stderr.String())
	}
	var envelope struct {
		OK     bool       `json:"ok"`
		Result mailObject `json:"result"`
		Error  mailObject `json:"error"`
	}
	if wantExit != 0 && len(out) == 0 {
		out = stderr.Bytes()
	}
	if err := json.Unmarshal(out, &envelope); err != nil {
		t.Fatalf("%s did not return JSON: %v\n%s", subcommand, err, out)
	}
	if envelope.OK != (wantExit == 0) {
		t.Fatalf("%s returned unexpected envelope: %s", subcommand, out)
	}
	if wantExit != 0 {
		return envelope.Error
	}
	return envelope.Result
}

func TestWorkerMailLifecycle(t *testing.T) {
	bin := client(t)
	home := t.TempDir()
	var mu sync.Mutex
	var requests []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		requests = append(requests, r.Method+" "+r.URL.Path)
		mu.Unlock()
		switch {
		case r.Method == http.MethodPost && r.URL.Path == endpointPath:
			w.Header().Set("WWW-Authenticate", fmt.Sprintf(`Bearer resource_metadata="http://%s/metadata"`, r.Host))
			w.WriteHeader(http.StatusUnauthorized)
		case r.Method == http.MethodGet && r.URL.Path == "/metadata":
			_ = json.NewEncoder(w).Encode(map[string]string{"resource": "http://" + r.Host + endpointPath})
		default:
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	out, config, err := setup(t, bin, home, server.URL+endpointPath)
	if err != nil {
		t.Fatalf("setup: %v\n%s", err, out)
	}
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
	call := func(exit int, command string, args ...string) mailObject {
		return runMailCommand(t, bin, home, config, exit, command, args...)
	}

	received := call(0, "receive")
	items, ok := received["items"].([]any)
	if !ok || len(items) != 1 {
		t.Fatalf("expected one received message, got %+v", received["items"])
	}
	item := items[0].(map[string]any)
	message := item["message"].(map[string]any)
	if message["message_ref"] != mailRef || message["body"] != "Synthetic body." || message["sender"] != mailPeer {
		t.Fatalf("unexpected received message: %+v", message)
	}
	lease := message["lease"].(map[string]any)["lease_id"].(string)
	args := []string{"--project-ref", mailProject, "--message-ref", mailRef, "--lease-id", lease}
	if leases := call(0, "leases"); leases["total"] != float64(1) {
		t.Fatalf("expected one held lease: %+v", leases)
	}
	if read := call(0, "lease-read", args...); read["message"].(map[string]any)["body"] != "Synthetic body." {
		t.Fatalf("lease replay did not return the same body: %+v", read)
	}
	checkLeasedAttachment(t, call, args)
	sendArgs := []string{"--project-ref", mailProject, "--recipient", mailPeer,
		"--kind", "reply", "--subject", "Synthetic reply", "--body", "Reply body.",
		"--reply-to", mailRef, "--idempotency-key", "example-reply"}
	sent := call(0, "send", sendArgs...)
	if sent["delivery_status"] != "queued" || sent["delivery_route"] != "remote" || sent["outbox_id"] == "" || sent["outbox_id"] == nil {
		t.Fatalf("expected an accepted outbound queue record: %+v", sent)
	}
	if replay := call(0, "send", sendArgs...); replay["outbox_id"] != sent["outbox_id"] || replay["replayed"] != true {
		t.Fatalf("send did not reuse the original outbox entry: %+v", replay)
	}
	if queued := call(0, "outbox-status", "--outbox-id", sent["outbox_id"].(string)); queued["state"] != "pending" || queued["kind"] != "mail.route" {
		t.Fatalf("expected a pending board mail operation: %+v", queued)
	}
	settled := call(0, "settle", append(args, "--outcome", "acknowledged", "--summary", "Handled synthetic message.")...)
	if settled["state"] != "acknowledged" {
		t.Fatalf("unexpected settlement: %+v", settled)
	}
	if leases := call(0, "leases"); leases["total"] != float64(0) {
		t.Fatalf("settled lease is still held: %+v", leases)
	}
	if read := call(1, "lease-read", args...); read["code"] != "field_mail_already_settled" {
		t.Fatalf("unexpected settled lease refusal: %+v", read)
	}
	if again := call(0, "receive"); len(again["items"].([]any)) != 0 {
		t.Fatalf("settled message was delivered again: %+v", again["items"])
	}
	mu.Lock()
	defer mu.Unlock()
	want := []string{"POST " + endpointPath, "GET /metadata"}
	if !reflect.DeepEqual(requests, want) {
		t.Fatalf("board requests = %v, want setup discovery only: %v", requests, want)
	}
}
