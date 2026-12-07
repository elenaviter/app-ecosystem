package procs

import (
	"strconv"
	"strings"
)

// Tmux is this user's tmux server as one read: its sessions and the process at the root of each pane.
type Tmux struct {
	Sessions map[string]bool
	Panes    map[int]string // pane's process id -> session name
}

// ReadTmux lists sessions and panes on the default socket; no server or no tmux is simply empty.
func ReadTmux(run Runner) Tmux {
	if run == nil {
		run = Exec
	}
	state := Tmux{Sessions: map[string]bool{}, Panes: map[int]string{}}
	if out, status, err := run("tmux", "list-sessions", "-F", "#{session_name}"); err == nil && status == 0 {
		for _, line := range strings.Split(out, "\n") {
			if name := strings.TrimSpace(line); name != "" {
				state.Sessions[name] = true
			}
		}
	}
	if out, status, err := run("tmux", "list-panes", "-a", "-F", "#{pane_pid} #{session_name}"); err == nil && status == 0 {
		for _, line := range strings.Split(out, "\n") {
			pid, name, ok := strings.Cut(strings.TrimSpace(line), " ")
			if value, err := strconv.Atoi(pid); ok && err == nil && name != "" {
				state.Panes[value] = name
			}
		}
	}
	return state
}

// SessionOf is the tmux session whose pane holds pid or one of its ancestors, or "".
func (t Tmux) SessionOf(rows []Row, pid int) string {
	parent := map[int]int{}
	for _, row := range rows {
		parent[row.PID] = row.PPID
	}
	for step, current := 0, pid; step < 64 && current > 1; step++ {
		if name, ok := t.Panes[current]; ok {
			return name
		}
		next, ok := parent[current]
		if !ok || next == current {
			return ""
		}
		current = next
	}
	return ""
}

// TTYOf is the terminal pid runs on, or "" when it has none (ps prints ? or ??).
func TTYOf(rows []Row, pid int) string {
	for _, row := range rows {
		if row.PID == pid {
			if strings.Trim(row.TTY, "?-") == "" {
				return ""
			}
			return row.TTY
		}
	}
	return ""
}
