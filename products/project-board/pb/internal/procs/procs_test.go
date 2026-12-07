package procs

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

type fakeTable struct {
	rows    []Row
	cwds    map[int]string
	rowsErr error
	cwdErr  error
}

func (t fakeTable) Rows() ([]Row, error) { return t.rows, t.rowsErr }
func (t fakeTable) Cwds(pids []int) (map[int]string, error) {
	if t.cwdErr != nil {
		return nil, t.cwdErr
	}
	out := map[int]string{}
	for _, pid := range pids {
		out[pid] = t.cwds[pid]
	}
	return out, nil
}

// spyFS counts every filesystem call; the test then checks that each one named the workspace or a folder above it.
type spyFS struct {
	OSFS
	paths []string
}

func (s *spyFS) Abs(path string) (string, error) {
	s.paths = append(s.paths, path)
	return s.OSFS.Abs(path)
}
func (s *spyFS) EvalSymlinks(path string) (string, error) {
	s.paths = append(s.paths, path)
	return s.OSFS.EvalSymlinks(path)
}

type processCase struct {
	Name        string            `json:"name"`
	RuntimeKind string            `json:"runtime_kind"`
	SessionID   string            `json:"session_id"`
	Workspace   string            `json:"workspace"`
	Rows        [][2]any          `json:"-"`
	RawRows     []json.RawMessage `json:"rows"`
	Cwds        map[string]string `json:"cwds"`
	Expected    string            `json:"expected"`
}

func loadProcessCases(t *testing.T) []processCase {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "process-cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Cases []processCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.Cases) < 20 {
		t.Fatalf("only %d process cases", len(file.Cases))
	}
	return file.Cases
}

func rowsOf(t *testing.T, c processCase) []Row {
	var rows []Row
	for _, raw := range c.RawRows {
		var pair []any
		if err := json.Unmarshal(raw, &pair); err != nil || len(pair) != 2 {
			t.Fatalf("%s: bad row %s", c.Name, raw)
		}
		rows = append(rows, Row{PID: int(pair[0].(float64)), PPID: 1, Args: pair[1].(string)})
	}
	return rows
}

func TestSharedProcessCasesAgreeWithTheRelay(t *testing.T) {
	for _, c := range loadProcessCases(t) {
		t.Run(c.Name, func(t *testing.T) {
			cwds := map[int]string{}
			for pid, folder := range c.Cwds {
				value, _ := strconv.Atoi(pid)
				cwds[value] = folder
			}
			spy := &spyFS{}
			got := ProgramRuns(fakeTable{rows: rowsOf(t, c), cwds: cwds}, spy, c.RuntimeKind, c.SessionID, c.Workspace)
			if string(got.State) != c.Expected {
				t.Fatalf("got %s, want %s", got.State, c.Expected)
			}
			for _, path := range spy.paths {
				if c.Workspace == "" || !(path == c.Workspace || strings.HasPrefix(c.Workspace, strings.TrimRight(path, "/")+"/") || path == "/") {
					t.Fatalf("touched a path that is not the workspace or above it: %q", path)
				}
			}
		})
	}
}

func TestOnlyTheWorkspaceIsEverTouchedWithForeignFolders(t *testing.T) {
	spy := &spyFS{}
	table := fakeTable{
		rows: []Row{{PID: 1, Args: "claude"}, {PID: 2, Args: "claude"}, {PID: 3, Args: "codex -C /home/pbfixture/Desktop"}},
		cwds: map[int]string{1: "/home/pbfixture/Documents", 2: "/home/pbfixture/Downloads/x"},
	}
	ProgramRuns(table, spy, "claude-code", "S", "/pbfixture-ws/agent")
	ProgramRuns(table, spy, "codex", "C", "/pbfixture-ws/agent")
	if len(spy.paths) == 0 {
		t.Fatal("the workspace was never resolved")
	}
	for _, path := range spy.paths {
		if strings.Contains(path, "pbfixture/") && !strings.HasPrefix(path, "/pbfixture-ws") {
			t.Fatalf("a person's folder was touched: %q", path)
		}
	}
}

func TestAWorkspaceReachedThroughALinkMatchesBothSpellings(t *testing.T) {
	real := t.TempDir()
	link := filepath.Join(t.TempDir(), "ws-link")
	if err := os.Symlink(real, link); err != nil {
		t.Skip("no symlinks here")
	}
	resolved, _ := filepath.EvalSymlinks(real)
	for _, folder := range []string{link + "/applications", resolved + "/applications"} {
		got := ProgramRuns(fakeTable{rows: []Row{{PID: 9, Args: "claude"}}, cwds: map[int]string{9: folder}}, OSFS{}, "claude-code", "S", link)
		if got.State != Running {
			t.Fatalf("%s: got %s", folder, got.State)
		}
	}
}

func TestAnUnreadableTableIsUnknownNeverStopped(t *testing.T) {
	broken := errors.New("ps failed")
	if got := ProgramRuns(fakeTable{rowsErr: broken}, OSFS{}, "claude-code", "S", "/pbfixture-ws/a"); got.State != Unknown {
		t.Fatalf("rows: %s", got.State)
	}
	table := fakeTable{rows: []Row{{PID: 4, Args: "claude"}}, cwdErr: broken}
	if got := ProgramRuns(table, OSFS{}, "claude-code", "S", "/pbfixture-ws/a"); got.State != Unknown {
		t.Fatalf("cwds: %s", got.State)
	}
}

func TestParsePSKeepsTheCommandLineAsWritten(t *testing.T) {
	rows := ParsePS("  PID junk\n  42     1 ttys004  node /opt/x/claude  --resume  S\n 43 42 ?? codex\nbad line\n")
	if len(rows) != 2 || rows[0].PID != 42 || rows[0].TTY != "ttys004" || rows[0].Args != "node /opt/x/claude  --resume  S" {
		t.Fatalf("%+v", rows)
	}
	if rows[1].PPID != 42 || rows[1].Args != "codex" {
		t.Fatalf("%+v", rows[1])
	}
}

func TestParseLsof(t *testing.T) {
	found, err := ParseLsof("p10\nfcwd\nn/a/b\np11\nn/c\n", 0)
	if err != nil || found[10] != "/a/b" || found[11] != "/c" {
		t.Fatalf("%v %v", found, err)
	}
	if found, err := ParseLsof("", 1); err != nil || len(found) != 0 {
		t.Fatalf("status 1 empty: %v %v", found, err)
	}
	if _, err := ParseLsof("", 2); err == nil {
		t.Fatal("status 2 must fail")
	}
}

func TestTmuxSessionOfAnAncestorAndTTY(t *testing.T) {
	rows := []Row{{PID: 50, PPID: 40, TTY: "ttys001"}, {PID: 40, PPID: 30, TTY: "ttys001"}, {PID: 30, PPID: 1}, {PID: 60, PPID: 1, TTY: "??"}}
	tmux := Tmux{Panes: map[int]string{40: "agent-a@host"}}
	if got := tmux.SessionOf(rows, 50); got != "agent-a@host" {
		t.Fatalf("got %q", got)
	}
	if got := tmux.SessionOf(rows, 60); got != "" {
		t.Fatalf("got %q", got)
	}
	if TTYOf(rows, 50) != "ttys001" || TTYOf(rows, 60) != "" {
		t.Fatal("tty")
	}
}

func TestReadTmuxWithoutAServerIsEmpty(t *testing.T) {
	state := ReadTmux(func(string, ...string) (string, int, error) { return "", 1, nil })
	if len(state.Sessions) != 0 || len(state.Panes) != 0 {
		t.Fatalf("%+v", state)
	}
	state = ReadTmux(func(name string, args ...string) (string, int, error) {
		if args[0] == "list-sessions" {
			return "a@h\nb\n", 0, nil
		}
		return "123 a@h\n456 b\n", 0, nil
	})
	if !state.Sessions["a@h"] || state.Panes[456] != "b" {
		t.Fatalf("%+v", state)
	}
}
