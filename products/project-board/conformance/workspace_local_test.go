package conformance

// The workspace commands that need no relay. Each case runs in a temporary home with a seeded
// worker (the mail case's fixture) and the loopback fake board, which sees setup discovery only.

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"sync"
	"testing"
)

type localWorker struct {
	home, field string
	call        func(exit int, command string, args ...string) mailObject
}

// newLocalWorker sets up a board in a temporary home and seeds one attending worker. With workspace set, the
// worker's recorded working directory is <home>/agent, which the client takes as its workspace.
func newLocalWorker(t *testing.T, workspace bool) localWorker {
	t.Helper()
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
	t.Cleanup(func() {
		server.Close()
		mu.Lock()
		defer mu.Unlock()
		want := []string{"POST " + endpointPath, "GET /metadata"}
		if !reflect.DeepEqual(requests, want) {
			t.Errorf("board requests = %v, want setup discovery only: %v", requests, want)
		}
	})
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
	worker := mailObject{"runtime_kind": "codex", "runtime_session_id": mailSession, "profile": "mail-fixture", "state": "active"}
	if workspace {
		worker["working_directory"] = filepath.Join(home, "agent")
		if err := os.MkdirAll(filepath.Join(home, "agent"), 0700); err != nil {
			t.Fatal(err)
		}
	}
	settings["workers"] = []mailObject{worker}
	seedMailJSON(t, home, filepath.Base(config), settings)
	seedWorkerMailbox(t, field)
	return localWorker{home: home, field: field, call: func(exit int, command string, args ...string) mailObject {
		return runMailCommand(t, bin, home, config, exit, command, args...)
	}}
}

func declarations(t *testing.T, listed mailObject) []mailObject {
	t.Helper()
	raw, ok := listed["workspaces"].([]any)
	if !ok {
		t.Fatalf("expected a workspaces list: %+v", listed)
	}
	out := make([]mailObject, 0, len(raw))
	for _, entry := range raw {
		out = append(out, entry.(map[string]any))
	}
	return out
}

func TestWorkspaceDeclarationLifecycle(t *testing.T) {
	w := newLocalWorker(t, true)
	if got := declarations(t, w.call(0, "workspace", "--list")); len(got) != 0 {
		t.Fatalf("a new worker has no declarations: %+v", got)
	}
	tree := filepath.Join(w.home, "agent", "tree")
	const assignment = "work:assignment:example"
	declare := []string{"--assignment-ref", assignment, "--repository", "repo:example/repo", "--path", tree, "--item", "W1"}

	refused := w.call(1, "workspace", declare...)
	if refused["code"] != "field_workspace_path_missing" {
		t.Fatalf("a path that is not a directory is refused by name: %+v", refused)
	}
	if got := declarations(t, w.call(0, "workspace", "--list")); len(got) != 0 {
		t.Fatalf("a refused declaration records nothing: %+v", got)
	}

	if err := os.MkdirAll(tree, 0700); err != nil {
		t.Fatal(err)
	}
	declared := w.call(0, "workspace", declare...)
	record, ok := declared["declared"].(map[string]any)
	if !ok {
		t.Fatalf("expected the declared record: %+v", declared)
	}
	resolved, _ := filepath.EvalSymlinks(tree)
	if record["assignment_ref"] != assignment || record["repository_ref"] != "repo:example/repo" ||
		record["kind"] != "implementation" || record["item"] != "W1" || (record["path"] != tree && record["path"] != resolved) {
		t.Fatalf("unexpected declared record: %+v", record)
	}
	if declared["worker"] != "codex-"+mailSession {
		t.Fatalf("the declaration names its worker: %+v", declared)
	}
	if got := declarations(t, w.call(0, "workspace", "--list")); len(got) != 1 || got[0]["assignment_ref"] != assignment {
		t.Fatalf("the declaration is listed: %+v", got)
	}
	if got := declarations(t, w.call(0, "workspace", "--list", "--item", "W2")); len(got) != 0 {
		t.Fatalf("--item filters the list: %+v", got)
	}

	if refused := w.call(1, "workspace", "--clear"); refused["code"] == nil {
		t.Fatalf("--clear without --assignment-ref is refused: %+v", refused)
	}
	if got := declarations(t, w.call(0, "workspace", "--list")); len(got) != 1 {
		t.Fatalf("a refused clear keeps the declaration: %+v", got)
	}
	w.call(0, "workspace", "--clear", "--assignment-ref", assignment)
	if got := declarations(t, w.call(0, "workspace", "--list")); len(got) != 0 {
		t.Fatalf("--clear forgets the declaration: %+v", got)
	}
}

func TestWorkspaceSweepWithoutAWorkspace(t *testing.T) {
	w := newLocalWorker(t, false)
	swept := w.call(0, "workspace", "--sweep")
	if swept["state"] != "no_workspace" || swept["worker"] != "codex-"+mailSession {
		t.Fatalf("a worker with no workspace folder sweeps nothing: %+v", swept)
	}
	if refused := w.call(1, "scratch", "--list"); refused["code"] == nil {
		t.Fatalf("scratch needs a workspace: %+v", refused)
	}
}

func TestScratchRunLifecycle(t *testing.T) {
	w := newLocalWorker(t, true)
	if refused := w.call(1, "scratch", "--new", "--item", "W1"); refused["code"] != "scratch_purpose_required" {
		t.Fatalf("a run needs a purpose: %+v", refused)
	}
	run := w.call(0, "scratch", "--new", "--item", "W1", "--purpose", "conformance")
	id, _ := run["run_id"].(string)
	if run["schema"] != "problem-board.scratch-run.v1" || run["item"] != "W1" || run["purpose"] != "conformance" ||
		run["owner"] != "codex-"+mailSession || run["closed"] != nil || id == "" {
		t.Fatalf("unexpected new run: %+v", run)
	}
	folder := filepath.Join(w.home, "agent", "scratch", "W1", id)
	if info, err := os.Stat(folder); err != nil || !info.IsDir() {
		t.Fatalf("the run folder is scratch/<item>/<run> in the workspace: %v", err)
	}
	listed := w.call(0, "scratch", "--list")
	runs, _ := listed["runs"].([]any)
	if len(runs) != 1 || runs[0].(map[string]any)["action"] != "keep" {
		t.Fatalf("an open run is listed and kept: %+v", listed)
	}

	content := []byte("conformance notes\n")
	if err := os.WriteFile(filepath.Join(folder, "notes.txt"), content, 0600); err != nil {
		t.Fatal(err)
	}
	ref := "W1/" + id
	recorded := w.call(0, "scratch", "--record", "--run", ref, "--file", "notes.txt", "--generated-by", "echo notes")
	file, ok := recorded["files"].(map[string]any)["notes.txt"].(map[string]any)
	sum := sha256.Sum256(content)
	if !ok || file["sha256"] != hex.EncodeToString(sum[:]) || file["size"] != float64(len(content)) || file["generated_by"] != "echo notes" {
		t.Fatalf("the recorded file carries its hash, size and maker: %+v", recorded)
	}

	if refused := w.call(1, "scratch", "--close", "--run", ref, "--reason", "done"); refused["code"] != "scratch_findings_required" {
		t.Fatalf("closing needs where the findings are published: %+v", refused)
	}
	closed := w.call(0, "scratch", "--close", "--run", ref, "--reason", "done", "--findings", "repo:example/repo/notes.md@0123456789abcdef0123456789abcdef01234567")
	if closed["closed"] == nil {
		t.Fatalf("the run is closed: %+v", closed)
	}
}

func TestBackupNeedsARootAndTheCoordinator(t *testing.T) {
	w := newLocalWorker(t, true)
	if refused := w.call(1, "backup", "--project-ref", mailProject); refused["code"] != "backup_root_unset" {
		t.Fatalf("listing without a host backup root is refused by name: %+v", refused)
	}
	if refused := w.call(1, "backup", "--project-ref", mailProject, "--new"); refused["code"] != "backup_manifest_coordinator_owned" {
		t.Fatalf("only the coordinator takes a backup: %+v", refused)
	}
}

func TestBackupPruneKeepsEntriesThatAreNotFilenames(t *testing.T) {
	w := newLocalWorker(t, true)
	configPath := filepath.Join(w.home, "relay.json")
	raw, err := os.ReadFile(configPath)
	if err != nil {
		t.Fatal(err)
	}
	var config mailObject
	if err := json.Unmarshal(raw, &config); err != nil {
		t.Fatal(err)
	}
	root := filepath.Join(w.home, "backups")
	config["backups"] = mailObject{"root": root}
	seedMailJSON(t, w.home, "relay.json", config)
	project := filepath.Join(w.field, ".problem-board", "projects", "mail-example")
	seedMailJSON(t, project, "coordinator.json", mailObject{
		"holder": mailObject{"worker_name": "codex-" + mailSession},
	})

	dir := filepath.Join(root, "mail-example")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	content := []byte("fixture backup")
	digest := sha256.Sum256(content)
	for _, name := range []string{"newest.dump", "old.dump", "kept.dump"} {
		if err := os.WriteFile(filepath.Join(dir, name), content, 0600); err != nil {
			t.Fatal(err)
		}
	}
	absolute := filepath.Join(dir, "kept.dump")
	seedMailJSON(t, dir, "manifest.json", mailObject{"backups": []mailObject{
		{"file": "newest.dump", "created_at": "2026-01-03T00:00:00Z",
			"verification": mailObject{"ok": true}, "sha256": hex.EncodeToString(digest[:])},
		{"file": "old.dump", "created_at": "2026-01-02T00:00:00Z"},
		{"file": absolute, "created_at": "2026-01-01T00:00:00Z"},
	}})
	result := w.call(0, "backup", "--project-ref", mailProject, "--prune", "--all-clear", "fixture receipt", "--apply")
	if !reflect.DeepEqual(result["deleted"], []any{"old.dump"}) ||
		!reflect.DeepEqual(result["failed"], []any{map[string]any{"file": absolute, "reason": "not a file name in the backup folder"}}) {
		t.Fatalf("unexpected prune result: %+v", result)
	}
	if _, err := os.Stat(absolute); err != nil {
		t.Fatal(err)
	}
}
