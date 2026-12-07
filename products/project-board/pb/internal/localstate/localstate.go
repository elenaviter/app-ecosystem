// Package localstate reads the relay's own files in one host folder: relay.json (the agents of this machine),
// field/machine-agents.json (the sessions the relay started from the board), relay-channels.json (each channel's
// last board contact and the projects it attends) and the journal workspaces. It only reads; the relay writes.
package localstate

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// Launch is the agent's captured start line (runtime_launch).
type Launch struct {
	Argv        []string `json:"argv"`
	Cwd         string   `json:"cwd"`
	TmuxSession string   `json:"tmux_session"`
	CapturedAt  string   `json:"captured_at"`
}

// ClaudeProfile is the Claude account folder and program a session is bound to (W763).
type ClaudeProfile struct {
	ConfigDir  string `json:"config_dir"`
	Executable string `json:"executable"`
}

// Worker is one agent channel in relay.json.
type Worker struct {
	Alias            string            `json:"alias"`
	WorkerName       string            `json:"worker_name"`
	RuntimeKind      string            `json:"runtime_kind"`
	RuntimeSessionID string            `json:"runtime_session_id"`
	State            string            `json:"state"`
	WorkingDirectory string            `json:"working_directory"`
	RuntimeLaunch    Launch            `json:"runtime_launch"`
	ClaudeProfile    ClaudeProfile     `json:"claude_profile"`
	ProjectProfiles  map[string]string `json:"project_profiles"`
}

// Relay is the part of relay.json this package reads.
type Relay struct {
	Target struct {
		ID      string `json:"id"`
		Tenant  string `json:"tenant"`
		Project string `json:"project"`
	} `json:"target"`
	Host struct {
		ID    string `json:"id"`
		Label string `json:"label"`
	} `json:"host"`
	AllowedRoots []string `json:"allowed_roots"`
	Workers      []Worker `json:"workers"`
}

// MachineAgent is a session the relay started from the board (field/machine-agents.json).
type MachineAgent struct {
	Name        string `json:"name"`
	Folder      string `json:"folder"`
	SessionID   string `json:"session_id"`
	Program     string `json:"program"`
	ProjectRef  string `json:"project_ref"`
	RuntimeKind string `json:"runtime_kind"`
}

// Channel is one channel's record in relay-channels.json.
type Channel struct {
	LastSuccessAt        string   `json:"last_success_at"`
	LastAttendancePollAt string   `json:"last_attendance_poll_at"`
	LastCode             string   `json:"last_code"`
	Projects             []string `json:"projects"`
	ProjectsReadAt       string   `json:"projects_read_at"`
}

// Channels is relay-channels.json.
type Channels struct {
	RecordedAt string             `json:"recorded_at"`
	Channels   map[string]Channel `json:"channels"`
}

// Unreadable is a file that exists but can't be read or parsed; the rest still answers (agents_state_unreadable).
type Unreadable struct {
	File string `json:"file"`
	Code string `json:"code"`
}

// State is everything read from one host folder.
type State struct {
	Relay         Relay
	MachineAgents map[string]MachineAgent
	Channels      Channels
	Unreadable    []Unreadable
}

// Read reads one host folder. A missing optional file is empty; an unreadable one is listed, never fatal, except
// relay.json, without which there is nothing to list.
func Read(dir string) (State, error) {
	var state State
	if err := readJSON(filepath.Join(dir, "relay.json"), &state.Relay); err != nil {
		return state, err
	}
	state.MachineAgents = map[string]MachineAgent{}
	for _, file := range []struct {
		name   string
		target any
	}{
		{filepath.Join("field", "machine-agents.json"), &state.MachineAgents},
		{"relay-channels.json", &state.Channels},
	} {
		if err := readJSON(filepath.Join(dir, file.name), file.target); err != nil && !errors.Is(err, fs.ErrNotExist) {
			state.Unreadable = append(state.Unreadable, Unreadable{File: file.name, Code: "agents_state_unreadable"})
		}
	}
	return state, nil
}

func readJSON(path string, target any) error {
	raw, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	return json.Unmarshal(raw, target)
}

// MachineAgentFor is the board-started session recorded for this worker, if any (keyed by stable name).
func (s State) MachineAgentFor(workerName string) (MachineAgent, bool) {
	agent, ok := s.MachineAgents[workerName]
	return agent, ok
}

// Projects is what this machine knows of the projects an agent attends, with when it was learned: the relay's last
// attendance read when it wrote one, else the projects the agent's own files name (its board-started session, its
// further-project profiles, its journal workspaces). Sorted refs.
func (s State) Projects(dir string, worker Worker) ([]string, string) {
	if channel, ok := s.Channels.Channels[worker.WorkerName]; ok && channel.ProjectsReadAt != "" {
		return sortedUnique(channel.Projects), channel.ProjectsReadAt
	}
	var refs []string
	if agent, ok := s.MachineAgents[worker.WorkerName]; ok && agent.ProjectRef != "" {
		refs = append(refs, agent.ProjectRef)
	}
	for ref := range worker.ProjectProfiles {
		refs = append(refs, ref)
	}
	entries, _ := os.ReadDir(filepath.Join(dir, "journals", "workers", worker.WorkerName, "projects"))
	for _, entry := range entries {
		// A journal workspace is a folder or a link to one (into the agent's workspace); the link is never followed.
		if (entry.IsDir() || entry.Type()&fs.ModeSymlink != 0) && !strings.HasPrefix(entry.Name(), ".") {
			refs = append(refs, "work:project:"+entry.Name())
		}
	}
	return sortedUnique(refs), ""
}

func sortedUnique(values []string) []string {
	seen := map[string]bool{}
	out := []string{}
	for _, value := range values {
		value = strings.TrimSpace(value)
		if value != "" && !seen[value] {
			seen[value] = true
			out = append(out, value)
		}
	}
	sort.Strings(out)
	return out
}
