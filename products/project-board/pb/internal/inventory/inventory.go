// Package inventory assembles what pb agents shows: per host folder and per project, this machine's agents, whether
// each runs, and how to reach it. It reads only local files, the process table and tmux; it opens no network
// connection, so it answers the same with the board, the tunnel or the relay down (W1198).
package inventory

import (
	"regexp"
	"sort"
	"strings"

	"pb/internal/hostconfig"
	"pb/internal/localstate"
	"pb/internal/procs"
	"pb/internal/resume"
)

// Connect is how a person reaches an agent's console from a terminal.
type Connect struct {
	Kind    string `json:"kind"` // tmux | tty | resume | none
	Command string `json:"command"`
	TTY     string `json:"tty,omitempty"`
	Code    string `json:"code,omitempty"`
}

// Agent is one agent of one project on this machine. Its JSON fields are a contract (test_json_fields).
type Agent struct {
	ProjectRef     string      `json:"project_ref"`
	WorkerName     string      `json:"worker_name"`
	Alias          string      `json:"alias"`
	RuntimeKind    string      `json:"runtime_kind"`
	State          procs.State `json:"state"`
	StartedByBoard bool        `json:"started_by_board"`
	Connect        Connect     `json:"connect"`
	ProjectsReadAt string      `json:"projects_read_at"`
	PoolState      string      `json:"pool_state"`
	Folder         string      `json:"folder"`
	Session        string      `json:"tmux_session,omitempty"`
}

// Project is one project and its agents here, running ones first.
type Project struct {
	Ref    string  `json:"project_ref"`
	Name   string  `json:"name"`
	Agents []Agent `json:"agents"`
}

// Host is one host folder's answer.
type Host struct {
	hostconfig.Host
	Label               string                  `json:"host_label"`
	BoardLastAnsweredAt string                  `json:"board_last_answered_at"`
	Unreadable          []localstate.Unreadable `json:"unreadable"`
	Projects            []Project               `json:"projects"`
}

// Options narrows the answer.
type Options struct {
	All     bool   // also agents that are retired or were never approved
	Project string // a project ref or name
}

// Deps is what the answer reads besides the host folders.
type Deps struct {
	Table procs.Table
	FS    procs.FS
	Tmux  procs.Tmux
}

var suffix = regexp.MustCompile(`-[a-z0-9]{8}$`)

// Name is a project's readable name: its ref without the prefix and the generated suffix.
func Name(ref string) string {
	return suffix.ReplaceAllString(strings.TrimPrefix(ref, "work:project:"), "")
}

// Build answers for every host folder under root.
func Build(root string, opts Options, deps Deps) ([]Host, error) {
	folders, err := hostconfig.Hosts(root)
	if err != nil {
		return nil, err
	}
	rows, _ := deps.Table.Rows()
	answer := []Host{}
	for _, folder := range folders {
		state, err := localstate.Read(folder.Dir)
		host := Host{Host: folder, Unreadable: state.Unreadable, Projects: []Project{}}
		if err != nil {
			host.Unreadable = append(host.Unreadable, localstate.Unreadable{File: "relay.json", Code: "agents_state_unreadable"})
			answer = append(answer, host)
			continue
		}
		host.Label = state.Relay.Host.Label
		for _, channel := range state.Channels.Channels {
			if channel.LastSuccessAt > host.BoardLastAnsweredAt {
				host.BoardLastAnsweredAt = channel.LastSuccessAt
			}
		}
		kdcubeProfile := hostconfig.KdcubeProfile(root, folder)
		byProject := map[string]*Project{}
		for _, worker := range state.Relay.Workers {
			if !opts.All && worker.State != "active" {
				continue
			}
			agent := describe(worker, state, rows, kdcubeProfile, deps)
			refs, readAt := state.Projects(folder.Dir, worker)
			agent.ProjectsReadAt = readAt
			if len(refs) == 0 {
				refs = []string{""}
			}
			for _, ref := range refs {
				if opts.Project != "" && ref != opts.Project && Name(ref) != opts.Project &&
					strings.TrimPrefix(ref, "work:project:") != opts.Project {
					continue
				}
				project := byProject[ref]
				if project == nil {
					project = &Project{Ref: ref, Name: Name(ref)}
					byProject[ref] = project
				}
				one := agent
				one.ProjectRef = ref
				project.Agents = append(project.Agents, one)
			}
		}
		for _, project := range byProject {
			sort.SliceStable(project.Agents, func(i, j int) bool {
				a, b := project.Agents[i], project.Agents[j]
				if rank(a.State) != rank(b.State) {
					return rank(a.State) < rank(b.State)
				}
				return a.Alias < b.Alias
			})
			host.Projects = append(host.Projects, *project)
		}
		sort.Slice(host.Projects, func(i, j int) bool {
			a, b := host.Projects[i], host.Projects[j]
			if (a.Ref == "") != (b.Ref == "") {
				return b.Ref == "" // the agents whose project isn't known here yet go last
			}
			return a.Name < b.Name
		})
		answer = append(answer, host)
	}
	return answer, nil
}

func rank(state procs.State) int {
	switch state {
	case procs.Running:
		return 0
	case procs.Unknown:
		return 1
	}
	return 2
}

func describe(worker localstate.Worker, state localstate.State, rows []procs.Row, kdcubeProfile string, deps Deps) Agent {
	agent := Agent{
		WorkerName:  worker.WorkerName,
		Alias:       worker.Alias,
		RuntimeKind: worker.RuntimeKind,
		PoolState:   worker.State,
		Folder:      worker.WorkingDirectory,
	}
	result := procs.ProgramRuns(deps.Table, deps.FS, worker.RuntimeKind, worker.RuntimeSessionID, worker.WorkingDirectory)
	agent.State = result.State
	switch result.State {
	case procs.Running:
		session := ""
		tty := ""
		for _, pid := range result.PIDs {
			if session = deps.Tmux.SessionOf(rows, pid); session != "" {
				break
			}
			if tty == "" {
				tty = procs.TTYOf(rows, pid)
			}
		}
		if recorded, ok := state.MachineAgentFor(worker.WorkerName); ok && session != "" && recorded.Name == session {
			agent.StartedByBoard = true
		}
		if session != "" {
			agent.Session = session
			// "=" makes the name exact, so a similar name never attaches to another session.
			agent.Connect = Connect{Kind: "tmux", Command: "tmux attach -t " + resume.Quote("="+session)}
		} else {
			agent.Connect = Connect{Kind: "tty", TTY: tty}
		}
	case procs.Stopped:
		line := resume.Build(resume.Input{
			RuntimeKind:      worker.RuntimeKind,
			SessionID:        worker.RuntimeSessionID,
			WorkingDirectory: worker.WorkingDirectory,
			LaunchArgv:       worker.RuntimeLaunch.Argv,
			LaunchCwd:        worker.RuntimeLaunch.Cwd,
			TmuxSession:      worker.RuntimeLaunch.TmuxSession,
			ProfileConfigDir: worker.ClaudeProfile.ConfigDir,
			ProfileExe:       worker.ClaudeProfile.Executable,
			KdcubeProfile:    kdcubeProfile,
		}, func(path string) string { return procs.Realpath(deps.FS, path) })
		if line.Code != "" {
			agent.Connect = Connect{Kind: "none", Code: line.Code}
		} else {
			agent.Connect = Connect{Kind: "resume", Command: line.Command}
		}
	default:
		agent.Connect = Connect{Kind: "none", Code: "agents_state_unknown"}
	}
	return agent
}
