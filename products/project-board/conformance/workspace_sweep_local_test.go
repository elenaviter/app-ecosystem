package conformance

// The sweep's safety and its records, with no relay: what a declaration records about a Git tree, how a job's
// end and a consumer's pin are kept, that a tree no clone owns is never removed, and backup listing once the
// host has a backup root.

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// gitTree makes a one-commit Git repository at path and returns its HEAD.
func gitTree(t *testing.T, home, path string) string {
	t.Helper()
	run := func(args ...string) string {
		cmd := exec.Command("git", append([]string{"-C", path}, args...)...)
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + home, "GIT_CONFIG_NOSYSTEM=1"}
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v\n%s", args, err, out)
		}
		return strings.TrimSpace(string(out))
	}
	if err := os.MkdirAll(path, 0700); err != nil {
		t.Fatal(err)
	}
	run("init", "-q")
	run("-c", "user.name=Example", "-c", "user.email=example@example.invalid", "commit", "-q", "--allow-empty", "-m", "example")
	return run("rev-parse", "HEAD")
}

func TestWorkspaceRecordsTheTreeAndItsEnd(t *testing.T) {
	w := newLocalWorker(t, true)
	tree := filepath.Join(w.home, "agent", "wt", "tree")
	head := gitTree(t, w.home, tree)
	declared := w.call(0, "workspace", "--assignment-ref", "work:assignment:example", "--repository", "repo:example/repo", "--path", tree, "--item", "W1")
	if record, _ := declared["declared"].(map[string]any); record["base_head"] != head {
		t.Fatalf("a declaration records the tree's HEAD as its base: want %s, got %+v", head, declared)
	}
	ended := w.call(0, "workspace", "--end", "--path", tree, "--reason", "merged")
	listed, _ := ended["workspaces"].([]any)
	if ended["ended"] != float64(1) || len(listed) != 1 {
		t.Fatalf("--end ends the one job of that tree: %+v", ended)
	}
	if record := listed[0].(map[string]any); record["end_reason"] != "merged" || record["ended_at"] == "" || record["ended_at"] == nil {
		t.Fatalf("the ended job keeps its reason and time: %+v", record)
	}
}

func TestWorkspacePinRoundTrip(t *testing.T) {
	w := newLocalWorker(t, true)
	tree := filepath.Join(w.home, "agent", "wt", "tree")
	gitTree(t, w.home, tree)
	pinned := w.call(0, "workspace", "--path", tree, "--pin", "review:example")
	pins, _ := pinned["pins"].(map[string]any)
	if len(pins) != 1 {
		t.Fatalf("one tree pinned: %+v", pinned)
	}
	for _, consumers := range pins {
		if list, _ := consumers.([]any); len(list) != 1 || list[0] != "review:example" {
			t.Fatalf("the pin names its consumer: %+v", pinned)
		}
	}
	unpinned := w.call(0, "workspace", "--path", tree, "--unpin", "review:example")
	if pins, _ := unpinned["pins"].(map[string]any); len(pins) != 0 {
		t.Fatalf("--unpin forgets the consumer: %+v", unpinned)
	}
	if refused := w.call(1, "workspace", "--pin", "review:example"); refused["code"] == nil {
		t.Fatalf("--pin needs --path: %+v", refused)
	}
}

func TestWorkspaceSweepNeverRemovesATreeNoCloneOwns(t *testing.T) {
	w := newLocalWorker(t, true)
	tree := filepath.Join(w.home, "agent", "wt", "tree")
	gitTree(t, w.home, tree)
	w.call(0, "workspace", "--assignment-ref", "work:assignment:example", "--repository", "repo:example/repo", "--path", tree, "--item", "W1")
	w.call(0, "workspace", "--end", "--path", tree, "--reason", "merged")
	for _, apply := range []bool{false, true} {
		args, listKey := []string{"--sweep"}, "trees"
		swept := mailObject{}
		if apply {
			// --apply answers what it removed, kept and failed on, and the bytes it freed.
			args, listKey = append(args, "--apply"), "kept"
			swept = w.call(0, "workspace", args...)
			removed, _ := swept["removed"].([]any)
			failed, _ := swept["failed"].([]any)
			if len(removed) != 0 || len(failed) != 0 || swept["freed_bytes"] != float64(0) {
				t.Fatalf("--apply removes nothing no clone owns: %+v", swept)
			}
		} else {
			swept = w.call(0, "workspace", args...)
			if remove, _ := swept["would_remove"].([]any); len(remove) != 0 {
				t.Fatalf("a tree no clone lists is never removable: %+v", swept)
			}
		}
		trees, _ := swept[listKey].([]any)
		if len(trees) == 0 {
			t.Fatalf("the sweep lists the tree (apply=%v): %+v", apply, swept)
		}
		for _, entry := range trees {
			tree := entry.(map[string]any)
			if tree["action"] != "keep" || tree["kind"] != "orphan" {
				t.Fatalf("an orphan tree is kept, with why (apply=%v): %+v", apply, tree)
			}
			if keep, _ := tree["keep"].([]any); len(keep) == 0 {
				t.Fatalf("the sweep says why it keeps the tree (apply=%v): %+v", apply, tree)
			}
		}
	}
	if _, err := os.Stat(filepath.Join(tree, ".git")); err != nil {
		t.Fatalf("the tree is still there after --apply: %v", err)
	}
}

func TestBackupListingWithAHostRoot(t *testing.T) {
	w := newLocalWorker(t, true)
	root := filepath.Join(w.home, "backups")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, client(t), "--format", "json", "host", "configure", "--backup-root", root,
		"--config", filepath.Join(w.home, "relay.json"))
	cmd.Dir = w.home
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + w.home, "XDG_CONFIG_HOME=" + filepath.Join(w.home, "config"),
		"XDG_STATE_HOME=" + filepath.Join(w.home, "xdg-state"), "NO_PROXY=127.0.0.1"}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("host configure --backup-root: %v\n%s", err, out)
	}
	listed := w.call(0, "backup", "--project-ref", mailProject)
	backups, ok := listed["backups"].([]any)
	directory, _ := listed["directory"].(string)
	if !ok || len(backups) != 0 || listed["total_bytes"] != float64(0) {
		t.Fatalf("a new backup folder lists nothing: %+v", listed)
	}
	if !strings.HasPrefix(directory, root) && !strings.HasPrefix(directory, mustEval(t, w.home)) {
		t.Fatalf("the project's folder is under the host's backup root %s: %+v", root, listed)
	}
	if refused := w.call(1, "backup", "--project-ref", mailProject, "--new"); refused["code"] != "backup_manifest_coordinator_owned" {
		t.Fatalf("a root does not make a worker the coordinator: %+v", refused)
	}
}

// cloneWithWorktree makes a bare origin, a clone of it at <workspace>/repo and a worktree of that clone at
// <workspace>/wt/tree on branch feature, with one commit pushed to the origin. It returns the worktree's path.
func cloneWithWorktree(t *testing.T, home, workspace string) string {
	t.Helper()
	git := func(dir string, args ...string) {
		t.Helper()
		cmd := exec.Command("git", append([]string{"-C", dir}, args...)...)
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + home, "GIT_CONFIG_NOSYSTEM=1",
			"GIT_AUTHOR_NAME=Example", "GIT_AUTHOR_EMAIL=example@example.invalid",
			"GIT_COMMITTER_NAME=Example", "GIT_COMMITTER_EMAIL=example@example.invalid"}
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v\n%s", args, err, out)
		}
	}
	origin := filepath.Join(home, "origin.git")
	clone := filepath.Join(workspace, "repo")
	tree := filepath.Join(workspace, "wt", "tree")
	if err := os.MkdirAll(filepath.Dir(tree), 0700); err != nil {
		t.Fatal(err)
	}
	git(home, "init", "-q", "--bare", "-b", "main", origin)
	git(home, "clone", "-q", origin, clone)
	git(clone, "commit", "-q", "--allow-empty", "-m", "base")
	git(clone, "push", "-q", "origin", "HEAD:main")
	git(clone, "remote", "set-head", "origin", "main")
	git(clone, "worktree", "add", "-q", "-b", "feature", tree)
	git(tree, "commit", "-q", "--allow-empty", "-m", "change")
	git(tree, "push", "-q", "-u", "origin", "feature")
	return tree
}

func TestWorkspaceSweepRemovesOnlyAnEndedCleanPushedWorktree(t *testing.T) {
	for _, tc := range []struct {
		name      string
		untracked bool
	}{{"clean and pushed", false}, {"with an untracked file", true}} {
		t.Run(tc.name, func(t *testing.T) {
			w := newLocalWorker(t, true)
			workspace := filepath.Join(w.home, "agent")
			tree := cloneWithWorktree(t, w.home, workspace)
			if tc.untracked {
				if err := os.WriteFile(filepath.Join(tree, "evidence.txt"), []byte("keep me\n"), 0600); err != nil {
					t.Fatal(err)
				}
			}
			// Declared and ended by path, with no item: no consumer is waited for.
			w.call(0, "workspace", "--assignment-ref", "work:assignment:example", "--repository", "repo:example/repo", "--path", tree)
			before := w.call(0, "workspace", "--sweep")
			if remove, _ := before["would_remove"].([]any); len(remove) != 0 {
				t.Fatalf("a job not ended is never removed: %+v", before["would_remove"])
			}
			w.call(0, "workspace", "--end", "--path", tree, "--reason", "merged")
			planned := w.call(0, "workspace", "--sweep")
			remove, _ := planned["would_remove"].([]any)
			applied := w.call(0, "workspace", "--sweep", "--apply")
			removed, _ := applied["removed"].([]any)
			_, statErr := os.Stat(tree)
			if tc.untracked {
				if len(remove) != 0 || len(removed) != 0 || statErr != nil {
					t.Fatalf("an untracked file keeps the tree: plan %+v, applied %+v, stat %v", remove, applied, statErr)
				}
				return
			}
			if len(remove) != 1 || len(removed) != 1 || !os.IsNotExist(statErr) {
				t.Fatalf("the ended, clean, pushed worktree is planned and removed: plan %+v, applied %+v, stat %v", remove, applied, statErr)
			}
			if _, err := os.Stat(filepath.Join(workspace, "repo", ".git")); err != nil {
				t.Fatalf("the clone itself stays: %v", err)
			}
		})
	}
}
