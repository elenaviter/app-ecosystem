// Package procs tells whether an agent's program runs on this machine, with the relay's own rule
// (agent_process.program_runs, after #1276 and #1289), and finds the tmux session or terminal it runs in.
//
// An agent runs when a process is its runtime's program (Claude Code: claude, a script runtime running it, or its
// versioned binary; Codex: codex) and either names the agent's session (--resume <id>, resume <id>) or works inside
// the agent's workspace (Codex also -C <folder inside it>). Anything that can't be read answers Unknown.
//
// Never a foreign path (the operator's Mac, 7 Dec 2026: macOS asked for access to Documents and other folders).
// Only the agent's own workspace is resolved, through FS. A process's working folder is compared as the text /proc
// or lsof reports, cleaned, never resolved, stat'ed or opened.
package procs

import (
	"os"
	"path/filepath"
	"strings"
)

// State is whether an agent's program runs.
type State string

const (
	Running State = "running"
	Stopped State = "stopped"
	Unknown State = "unknown"
)

// Programs maps a runtime kind to its program's name.
var Programs = map[string]string{"claude-code": "claude", "codex": "codex"}

var scriptRuntimes = map[string]bool{"node": true, "bun": true}

// Row is one process: its id, parent, terminal and command line.
type Row struct {
	PID  int
	PPID int
	TTY  string
	Args string
}

// Table is the process table and the working folders of a few processes.
type Table interface {
	Rows() ([]Row, error)
	Cwds(pids []int) (map[int]string, error)
}

// FS is every filesystem call this package makes. Only the agent's own workspace is ever passed to it.
type FS interface {
	Abs(path string) (string, error)
	EvalSymlinks(path string) (string, error)
}

// OSFS is the real filesystem.
type OSFS struct{}

func (OSFS) Abs(path string) (string, error)          { return filepath.Abs(path) }
func (OSFS) EvalSymlinks(path string) (string, error) { return filepath.EvalSymlinks(path) }

func programWords(args, program string) ([]string, bool) {
	words := strings.Fields(args)
	if len(words) == 0 {
		return nil, false
	}
	first := filepath.Base(words[0])
	if first == program {
		return words[1:], true
	}
	if scriptRuntimes[first] && len(words) > 1 && filepath.Base(words[1]) == program {
		return words[2:], true
	}
	// Claude Code's own installer runs a versioned binary: ~/.local/share/claude/versions/2.1.337
	if program == "claude" && strings.Contains(words[0], "/claude/versions/") {
		return words[1:], true
	}
	return nil, false
}

func namesSession(words []string, runtimeKind, sessionID string) bool {
	if sessionID == "" {
		return false
	}
	for index := 0; index+1 < len(words); index++ {
		word, next := words[index], words[index+1]
		if runtimeKind == "claude-code" && (word == "--resume" || word == "-r") && next == sessionID {
			return true
		}
		if runtimeKind == "codex" && word == "resume" && next == sessionID {
			return true
		}
	}
	for _, word := range words {
		if word == "--resume="+sessionID {
			return true
		}
	}
	return false
}

func codexFolder(words []string) string {
	for index := 0; index+1 < len(words); index++ {
		if words[index] == "-C" || words[index] == "--cd" {
			return words[index+1]
		}
	}
	return ""
}

// Roots is the workspace as written and as resolved (os.path.realpath: links followed as far as the path exists):
// the only path this package ever resolves, because it is the agent's own.
func Roots(fsys FS, workspace string) []string {
	written, err := fsys.Abs(workspace)
	if err != nil {
		return nil
	}
	written = filepath.Clean(written)
	resolved := realpath(fsys, written)
	if resolved == written {
		return []string{written}
	}
	return []string{written, resolved}
}

// Realpath is realpath for the agent's own folder (exported for the resume line).
func Realpath(fsys FS, path string) string { return realpath(fsys, path) }

// realpath resolves the longest existing prefix of an absolute path and keeps the rest as written, as Python's
// os.path.realpath does for a path that does not exist.
func realpath(fsys FS, path string) string {
	rest := ""
	current := path
	for {
		if real, err := fsys.EvalSymlinks(current); err == nil {
			if rest == "" {
				return real
			}
			return filepath.Join(real, rest)
		}
		parent := filepath.Dir(current)
		if parent == current {
			return path
		}
		if rest == "" {
			rest = filepath.Base(current)
		} else {
			rest = filepath.Join(filepath.Base(current), rest)
		}
		current = parent
	}
}

// Inside is whether path is the workspace or a folder in it, compared as text: a relative or empty path never is.
func Inside(path string, roots []string) bool {
	if path == "" || !filepath.IsAbs(path) {
		return false
	}
	folder := filepath.Clean(path)
	for _, root := range roots {
		if folder == root || strings.HasPrefix(folder, strings.TrimRight(root, string(os.PathSeparator))+string(os.PathSeparator)) {
			return true
		}
	}
	return false
}

// Result is whether an agent runs, and the processes that showed it (empty unless Running).
type Result struct {
	State State
	PIDs  []int
}

// ProgramRuns is agent_process.program_runs on one table: Running, Stopped, or Unknown when it can't be told.
func ProgramRuns(table Table, fsys FS, runtimeKind, sessionID, workspace string) Result {
	program := Programs[runtimeKind]
	if program == "" {
		return Result{State: Unknown}
	}
	rows, err := table.Rows()
	if err != nil {
		return Result{State: Unknown}
	}
	var roots []string
	if workspace != "" {
		roots = Roots(fsys, workspace)
	}
	var candidates []int
	unplaced := false
	for _, row := range rows {
		words, ok := programWords(row.Args, program)
		if !ok {
			continue
		}
		if namesSession(words, runtimeKind, sessionID) {
			return Result{State: Running, PIDs: []int{row.PID}}
		}
		if runtimeKind == "codex" && workspace != "" && Inside(codexFolder(words), roots) {
			return Result{State: Running, PIDs: []int{row.PID}}
		}
		if runtimeKind == "codex" && len(words) > 0 && words[0] == "app-server" {
			// A Codex app serves its sessions from one process naming no folder or session: it may be this agent.
			unplaced = true
		}
		candidates = append(candidates, row.PID)
	}
	if len(candidates) == 0 {
		return Result{State: Stopped}
	}
	if workspace == "" {
		return Result{State: Unknown}
	}
	folders, err := table.Cwds(candidates)
	if err != nil {
		return Result{State: Unknown}
	}
	var running []int
	for _, pid := range candidates {
		if Inside(folders[pid], roots) {
			running = append(running, pid)
		}
	}
	if len(running) > 0 {
		return Result{State: Running, PIDs: running}
	}
	if unplaced {
		return Result{State: Unknown}
	}
	return Result{State: Stopped}
}
