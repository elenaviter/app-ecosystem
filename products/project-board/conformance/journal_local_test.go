package conformance

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// The LOCAL journal commands read and index Git journal files on this machine
// only: no board, no relay and no network. Each case builds a disposable Git
// repository and a journal workspace in a temporary home.

const (
	journalProject = "work:project:example-abc"
	journalHome    = "repo:app/journals/example"
	journalEntry   = "work:journal:20261201T000000Z:fixture:first-entry"
	journalFile    = "journals/example/journal/2026/12/first-entry.md"
)

type journalReply struct {
	OK     bool            `json:"ok"`
	Result json.RawMessage `json:"result"`
	Error  struct {
		Code string `json:"code"`
	} `json:"error"`
}

type journalFixture struct {
	bin, home, workspace, source string
}

func newJournalFixture(t *testing.T) journalFixture {
	t.Helper()
	bin := client(t)
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	f := journalFixture{bin: bin, home: home, workspace: filepath.Join(home, "workspace"), source: filepath.Join(home, "source")}
	if err := os.MkdirAll(f.source, 0o755); err != nil {
		t.Fatal(err)
	}
	f.git(t, "init", "-q", "-b", "main")
	f.git(t, "commit", "-q", "--allow-empty", "-m", "start")
	return f
}

func (f journalFixture) git(t *testing.T, args ...string) {
	t.Helper()
	cmd := exec.Command("git", append([]string{"-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
		"-c", "commit.gpgsign=false"}, args...)...)
	cmd.Dir = f.source
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + f.home, "GIT_CONFIG_NOSYSTEM=1"}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("git %v: %v: %s", args, err, out)
	}
}

// commitEntry writes one journal file with its front matter and commits it.
func (f journalFixture) commitEntry(t *testing.T, sentence string) {
	t.Helper()
	path := filepath.Join(f.source, filepath.FromSlash(journalFile))
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	text := strings.Join([]string{
		"---",
		"entry_ref: " + journalEntry,
		"project_ref: " + journalProject,
		"title: The fixture's first entry",
		"summary: A synthetic entry about a teal kettle",
		"status: active",
		"keywords: [kettle, fixture]",
		"work_ref: work:plan:node:20261201T000000Z:w1:fixture",
		"---",
		"# The fixture's first entry",
		"",
		sentence,
		"",
	}, "\n")
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		t.Fatal(err)
	}
	f.git(t, "add", "--", journalFile)
	f.git(t, "commit", "-q", "-m", "entry")
}

// run calls one LOCAL journal command with the fixture's workspace and source
// repository, and decodes the client's JSON reply into result.
func (f journalFixture) run(t *testing.T, wantOK bool, result any, command string, args ...string) journalReply {
	t.Helper()
	all := append([]string{command, "--journal-workspace", f.workspace, "--source-repo", "app=" + f.source}, args...)
	out, err := runIsolatedClient(t, f.bin, f.home, all...)
	var reply journalReply
	if decodeErr := json.Unmarshal(out, &reply); decodeErr != nil {
		t.Fatalf("%s: %v (command: %v): %s", command, decodeErr, err, out)
	}
	if (err == nil) != wantOK || reply.OK != wantOK {
		t.Fatalf("%s: ok=%v exit=%v code=%s", command, reply.OK, err, reply.Error.Code)
	}
	if wantOK && result != nil {
		if err := json.Unmarshal(reply.Result, result); err != nil {
			t.Fatalf("%s result: %v", command, err)
		}
	}
	return reply
}

type journalSearch struct {
	Entries []struct {
		EntryRef             string   `json:"entry_ref"`
		ProjectRef           string   `json:"project_ref"`
		RepositoryJournalRef string   `json:"repository_journal_ref"`
		Keywords             []string `json:"keywords"`
		ContentHash          string   `json:"content_hash"`
	} `json:"entries"`
}

type journalRead struct {
	RepositoryJournalRef string `json:"repository_journal_ref"`
	Body                 string `json:"body"`
	ContentHash          string `json:"content_hash"`
	Metadata             struct {
		EntryRef   string `json:"entry_ref"`
		ProjectRef string `json:"project_ref"`
	} `json:"metadata"`
}

func (f journalFixture) initAndBind(t *testing.T) {
	t.Helper()
	var workspace struct {
		Schema   string         `json:"schema"`
		Bindings map[string]any `json:"bindings"`
	}
	f.run(t, true, &workspace, "journal-workspace-init")
	if workspace.Schema != "problem-board.journal-workspace.v1" || len(workspace.Bindings) != 0 {
		t.Fatalf("new workspace: schema=%q bindings=%d", workspace.Schema, len(workspace.Bindings))
	}
	var bound struct {
		Changed        bool   `json:"changed"`
		ProjectRef     string `json:"project_ref"`
		JournalHomeRef string `json:"journal_home_ref"`
		LocalHome      string `json:"local_home"`
		IndexedEntries int    `json:"indexed_entries"`
	}
	f.run(t, true, &bound, "journal-bind", "--project-ref", journalProject, "--journal-home-ref", journalHome, "--create-home")
	if !bound.Changed || bound.ProjectRef != journalProject || bound.JournalHomeRef != journalHome || bound.IndexedEntries != 0 {
		t.Fatalf("bind: %+v", bound)
	}
	if bound.LocalHome != filepath.Join(f.source, "journals", "example") {
		t.Fatalf("bind local home: %q", bound.LocalHome)
	}
}

func TestLocalJournalBindIndexSearchRead(t *testing.T) {
	f := newJournalFixture(t)
	f.initAndBind(t)
	f.commitEntry(t, "The teal kettle boils at dawn.")

	var refreshed struct {
		Complete       bool `json:"complete"`
		IndexedEntries int  `json:"indexed_entries"`
		IssueCount     int  `json:"issue_count"`
	}
	f.run(t, true, &refreshed, "journal-refresh")
	if !refreshed.Complete || refreshed.IndexedEntries != 1 || refreshed.IssueCount != 0 {
		t.Fatalf("refresh: %+v", refreshed)
	}

	var found journalSearch
	f.run(t, true, &found, "journal-search", "--query", "kettle")
	if len(found.Entries) != 1 {
		t.Fatalf("search kettle: %d entries", len(found.Entries))
	}
	hit := found.Entries[0]
	wantRef := "repo:app/" + journalFile
	if hit.EntryRef != journalEntry || hit.ProjectRef != journalProject || hit.RepositoryJournalRef != wantRef {
		t.Fatalf("search hit: %+v", hit)
	}

	var none journalSearch
	f.run(t, true, &none, "journal-search", "--query", "zebra")
	if len(none.Entries) != 0 {
		t.Fatalf("search zebra: %d entries", len(none.Entries))
	}

	var read journalRead
	f.run(t, true, &read, "journal-read", "--repository-journal-ref", wantRef)
	if read.Metadata.EntryRef != journalEntry || read.Metadata.ProjectRef != journalProject ||
		!strings.Contains(read.Body, "The teal kettle boils at dawn.") || read.ContentHash != hit.ContentHash {
		t.Fatalf("read: %+v", read)
	}

	var context struct {
		JournalAuthoring struct {
			DirectoryRef        string            `json:"directory_ref"`
			RequiredFrontmatter map[string]string `json:"required_frontmatter"`
		} `json:"journal_authoring"`
	}
	f.run(t, true, &context, "project-context", "--project-ref", journalProject)
	if context.JournalAuthoring.DirectoryRef != journalHome+"/journal" ||
		context.JournalAuthoring.RequiredFrontmatter["project_ref"] != journalProject {
		t.Fatalf("project-context: %+v", context.JournalAuthoring)
	}
}

func TestLocalJournalRefreshFollowsAnEdit(t *testing.T) {
	f := newJournalFixture(t)
	f.initAndBind(t)
	f.commitEntry(t, "The teal kettle boils at dawn.")
	f.run(t, true, nil, "journal-refresh")
	var before journalRead
	f.run(t, true, &before, "journal-read", "--repository-journal-ref", "repo:app/"+journalFile)

	f.commitEntry(t, "The teal kettle now boils at dusk.")
	f.run(t, true, nil, "journal-refresh")
	var after journalRead
	f.run(t, true, &after, "journal-read", "--repository-journal-ref", "repo:app/"+journalFile)
	if after.ContentHash == before.ContentHash || !strings.Contains(after.Body, "at dusk") {
		t.Fatalf("after edit: hash unchanged=%v body=%q", after.ContentHash == before.ContentHash, after.Body)
	}
	var found journalSearch
	f.run(t, true, &found, "journal-search", "--query", "dusk")
	if len(found.Entries) != 1 || found.Entries[0].ContentHash != after.ContentHash {
		t.Fatalf("search after edit: %+v", found.Entries)
	}
}

func TestLocalJournalRefusals(t *testing.T) {
	f := newJournalFixture(t)
	f.initAndBind(t)
	f.commitEntry(t, "The teal kettle boils at dawn.")
	f.run(t, true, nil, "journal-refresh")

	// A reference that leaves the repository is refused, not resolved.
	reply := f.run(t, false, nil, "journal-read", "--repository-journal-ref", "repo:app/../outside.md")
	if reply.Error.Code != "work_repository_ref_invalid" {
		t.Fatalf("escaping ref: code=%q", reply.Error.Code)
	}

	// A source repository must be NAME=/absolute/path.
	out, err := runIsolatedClient(t, f.bin, f.home, "journal-workspace-init",
		"--journal-workspace", f.workspace, "--source-repo", f.source)
	var bad journalReply
	if decodeErr := json.Unmarshal(out, &bad); decodeErr != nil {
		t.Fatalf("unnamed source repository: %v (command: %v): %s", decodeErr, err, out)
	}
	if err == nil || bad.OK || bad.Error.Code != "journal_repository_map_invalid" {
		t.Fatalf("unnamed source repository: ok=%v exit=%v code=%q", bad.OK, err, bad.Error.Code)
	}
}
