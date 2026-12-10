package conformance

// Workspace and Git commands that need no relay: the migration plan, the workspace report before the relay has
// written the project's repository list, and git's credential helper protocol.

import (
	"bytes"
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// credential runs `pb worker git-credential <op>` the way git does: the request on stdin, the answer on stdout.
func credential(t *testing.T, w localWorker, op, request string) (stdout, stderr string, exit int) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, client(t), "worker", "git-credential", "--config", filepath.Join(w.home, "relay.json"),
		"--runtime-kind", "codex", "--runtime-session-id", mailSession, op)
	cmd.Dir = w.home
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + w.home, "XDG_CONFIG_HOME=" + filepath.Join(w.home, "config"),
		"XDG_STATE_HOME=" + filepath.Join(w.home, "xdg-state"), "NO_PROXY=127.0.0.1"}
	cmd.Stdin = strings.NewReader(request)
	var out, errOut bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &errOut
	_ = cmd.Run()
	if ctx.Err() != nil {
		t.Fatal(ctx.Err())
	}
	return out.String(), errOut.String(), cmd.ProcessState.ExitCode()
}

func TestGitCredentialHelperAnswersOnlyForTheCard(t *testing.T) {
	w := newLocalWorker(t, true)
	cases := []struct {
		name, op, request, refusal string
	}{
		{"another host", "get", "protocol=https\nhost=gitlab.com\npath=example/repo.git\n\n", "github_key_host_refused"},
		{"a repository not on the card", "get", "protocol=https\nhost=github.com\npath=example/repo.git\n\n", "repository_not_on_card"},
		{"store is a no-op", "store", "protocol=https\nhost=github.com\nusername=x\npassword=y\n\n", ""},
		{"erase is a no-op", "erase", "protocol=https\nhost=github.com\n\n", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			stdout, stderr, exit := credential(t, w, tc.op, tc.request)
			// git reads a helper's stdout; an empty answer with exit 0 lets git go on to its next helper or prompt.
			if exit != 0 || stdout != "" {
				t.Fatalf("expected exit 0 and no answer on stdout, got exit %d stdout %q stderr %q", exit, stdout, stderr)
			}
			if tc.refusal != "" && !strings.Contains(stderr, tc.refusal) {
				t.Fatalf("the refusal is named on stderr: want %s, got %q", tc.refusal, stderr)
			}
			if tc.refusal == "" && stderr != "" {
				t.Fatalf("%s writes nothing: %q", tc.op, stderr)
			}
		})
	}
}

func TestWorkspaceReportBeforeTheRelayWroteTheRepositoryList(t *testing.T) {
	w := newLocalWorker(t, true)
	refused := w.call(1, "workspace-report", "--project-ref", mailProject)
	if refused["code"] != "field_project_record_missing" {
		t.Fatalf("expected the named refusal: %+v", refused)
	}
	if details, _ := refused["details"].(map[string]any); details["project_ref"] != mailProject {
		t.Fatalf("the refusal names the project: %+v", refused)
	}
}

func TestWorkspaceMigratePlansBeforeItMoves(t *testing.T) {
	w := newLocalWorker(t, true)
	agent := filepath.Join(w.home, "agent")
	if err := os.MkdirAll(filepath.Join(agent, "wt", "tree"), 0700); err != nil {
		t.Fatal(err)
	}
	plan := w.call(0, "workspace-migrate", "--project-ref", mailProject)
	moves, _ := plan["moves"].([]any)
	if plan["applied"] != false || len(moves) != 1 || moves[0] != "wt" {
		t.Fatalf("the plan names the move and applies nothing: %+v", plan)
	}
	if refusals, _ := plan["refusals"].([]any); len(refusals) != 0 {
		t.Fatalf("nothing refuses a clean workspace: %+v", plan)
	}
	if _, err := os.Stat(filepath.Join(agent, "wt", "tree")); err != nil {
		t.Fatalf("the plan moves nothing: %v", err)
	}
	folder, _ := plan["project_folder"].(string)
	if folder == "" || filepath.Dir(folder) != agent && filepath.Dir(folder) != mustEval(t, agent) {
		t.Fatalf("the project folder is <workspace>/<project>: %+v", plan)
	}
}

func mustEval(t *testing.T, path string) string {
	t.Helper()
	resolved, err := filepath.EvalSymlinks(path)
	if err != nil {
		t.Fatal(err)
	}
	return resolved
}
