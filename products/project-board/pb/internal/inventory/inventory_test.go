package inventory

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"

	"pb/internal/procs"
)

type table struct {
	rows []procs.Row
	cwds map[int]string
}

func (t table) Rows() ([]procs.Row, error) { return t.rows, nil }
func (t table) Cwds(pids []int) (map[int]string, error) {
	out := map[int]string{}
	for _, pid := range pids {
		out[pid] = t.cwds[pid]
	}
	return out, nil
}

func write(t *testing.T, path string, value any) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(value)
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatal(err)
	}
}

// fixture lays out one host folder: four agents of two projects, one retired, one whose project is unknown.
func fixture(t *testing.T) (string, Deps) {
	root := t.TempDir()
	host := filepath.Join(root, "problem-board", "targets", "board-a", "tenant__proj", "apps", "problem-board@1-0", "hosts", "mac-1")
	ws := "/pbfixture-ws"
	write(t, filepath.Join(host, "relay.json"), map[string]any{
		"target": map[string]any{"id": "board-a"}, "host": map[string]any{"id": "mac-1", "label": "The Mac"},
		"workers": []map[string]any{
			{"alias": "b-board@mac", "worker_name": "claude-code-b", "runtime_kind": "claude-code", "runtime_session_id": "SB", "state": "active", "working_directory": ws + "/b"},
			{"alias": "a-hand@mac", "worker_name": "claude-code-a", "runtime_kind": "claude-code", "runtime_session_id": "SA", "state": "active", "working_directory": ws + "/a"},
			{"alias": "c-stopped@mac", "worker_name": "codex-c", "runtime_kind": "codex", "runtime_session_id": "SC", "state": "active", "working_directory": ws + "/c",
				"runtime_launch": map[string]any{"argv": []string{"codex", "--search"}, "cwd": ws + "/c"}},
			{"alias": "d-retired@mac", "worker_name": "claude-code-d", "runtime_kind": "claude-code", "runtime_session_id": "SD", "state": "disabled", "working_directory": ws + "/d"},
			{"alias": "e-new@mac", "worker_name": "claude-code-e", "runtime_kind": "claude-code", "runtime_session_id": "SE", "state": "active", "working_directory": ws + "/e"},
		},
	})
	write(t, filepath.Join(host, "field", "machine-agents.json"), map[string]any{
		"claude-code-b": map[string]any{"name": "b-board@mac", "session_id": "$3", "program": "claude", "project_ref": "work:project:alpha-abcd1234"},
	})
	write(t, filepath.Join(host, "relay-channels.json"), map[string]any{
		"recorded_at": "2026-12-07T15:00:10Z",
		"channels": map[string]any{
			"claude-code-a": map[string]any{"last_success_at": "2026-12-07T15:00:00Z", "projects": []string{"work:project:alpha-abcd1234", "work:project:beta-wxyz9876"}, "projects_read_at": "2026-12-07T14:58:00Z"},
			"codex-c":       map[string]any{"last_success_at": "2026-12-07T14:59:00Z", "projects": []string{"work:project:beta-wxyz9876"}, "projects_read_at": "2026-12-07T14:59:00Z"},
		},
	})
	deps := Deps{
		Table: table{
			rows: []procs.Row{
				{PID: 500, PPID: 400, TTY: "ttys009", Args: "claude --resume SB"},
				{PID: 400, PPID: 1, TTY: "ttys009", Args: "-zsh"},
				{PID: 600, PPID: 1, TTY: "ttys004", Args: "claude --resume SA"},
			},
		},
		FS:   procs.OSFS{},
		Tmux: procs.Tmux{Sessions: map[string]bool{"b-board@mac": true}, Panes: map[int]string{400: "b-board@mac"}},
	}
	return root, deps
}

func TestBuildGroupsByProjectRunningFirstWithTheRightConsoleLine(t *testing.T) {
	root, deps := fixture(t)
	hosts, err := Build(root, Options{}, deps)
	if err != nil || len(hosts) != 1 {
		t.Fatalf("%v %d", err, len(hosts))
	}
	host := hosts[0]
	if host.HostID != "mac-1" || host.TargetID != "board-a" || host.Label != "The Mac" || host.BoardLastAnsweredAt != "2026-12-07T15:00:00Z" {
		t.Fatalf("%+v", host.Host)
	}
	var names []string
	for _, project := range host.Projects {
		names = append(names, project.Name)
	}
	if !reflect.DeepEqual(names, []string{"alpha", "beta", ""}) {
		t.Fatalf("projects %v", names)
	}
	alpha := host.Projects[0].Agents
	if len(alpha) != 2 || alpha[0].Alias != "a-hand@mac" || alpha[1].Alias != "b-board@mac" {
		t.Fatalf("alpha %+v", alpha)
	}
	if a := alpha[0]; a.State != procs.Running || a.StartedByBoard || a.Connect.Kind != "tty" || a.Connect.TTY != "ttys004" || a.ProjectsReadAt != "2026-12-07T14:58:00Z" {
		t.Fatalf("hand-started %+v", a)
	}
	if b := alpha[1]; !b.StartedByBoard || b.Connect.Kind != "tmux" || b.Connect.Command != "tmux attach -t =b-board@mac" {
		t.Fatalf("board-started %+v", b)
	}
	beta := host.Projects[1].Agents
	if len(beta) != 2 || beta[0].Alias != "a-hand@mac" || beta[1].State != procs.Stopped {
		t.Fatalf("beta %+v", beta)
	}
	if c := beta[1]; c.Connect.Kind != "resume" || c.Connect.Command != "cd /pbfixture-ws/c && codex resume SC --search" {
		t.Fatalf("stopped %+v", c.Connect)
	}
	unknown := host.Projects[2]
	if unknown.Ref != "" || len(unknown.Agents) != 1 || unknown.Agents[0].Alias != "e-new@mac" {
		t.Fatalf("unknown %+v", unknown)
	}
	for _, project := range host.Projects {
		for _, agent := range project.Agents {
			if agent.Alias == "d-retired@mac" {
				t.Fatal("a retired agent shows without --all")
			}
		}
	}
}

func TestAllAndProjectFilter(t *testing.T) {
	root, deps := fixture(t)
	hosts, _ := Build(root, Options{All: true}, deps)
	found := false
	for _, project := range hosts[0].Projects {
		for _, agent := range project.Agents {
			found = found || agent.Alias == "d-retired@mac"
		}
	}
	if !found {
		t.Fatal("--all hides the retired agent")
	}
	for _, filter := range []string{"beta", "beta-wxyz9876", "work:project:beta-wxyz9876"} {
		hosts, _ = Build(root, Options{Project: filter}, deps)
		if len(hosts[0].Projects) != 1 || hosts[0].Projects[0].Name != "beta" {
			t.Fatalf("%s: %+v", filter, hosts[0].Projects)
		}
	}
}

func TestTheProjectsFallBackToTheAgentsOwnFilesBeforeTheRelayWritesThem(t *testing.T) {
	root, deps := fixture(t)
	host := filepath.Join(root, "problem-board", "targets", "board-a", "tenant__proj", "apps", "problem-board@1-0", "hosts", "mac-1")
	if err := os.MkdirAll(filepath.Join(host, "journals", "workers", "claude-code-e", "projects", "gamma-qqqq1111"), 0o700); err != nil {
		t.Fatal(err)
	}
	hosts, _ := Build(root, Options{Project: "gamma"}, deps)
	if len(hosts[0].Projects) != 1 || hosts[0].Projects[0].Agents[0].Alias != "e-new@mac" || hosts[0].Projects[0].Agents[0].ProjectsReadAt != "" {
		t.Fatalf("%+v", hosts[0].Projects)
	}
	hosts, _ = Build(root, Options{Project: "alpha"}, deps)
	for _, agent := range hosts[0].Projects[0].Agents {
		if agent.Alias == "b-board@mac" && agent.ProjectsReadAt != "" {
			t.Fatal("a board-started agent's project came from its record, not a read")
		}
	}
}

func TestAnUnreadableFileIsNamedAndTheRestStillAnswers(t *testing.T) {
	root, deps := fixture(t)
	host := filepath.Join(root, "problem-board", "targets", "board-a", "tenant__proj", "apps", "problem-board@1-0", "hosts", "mac-1")
	if err := os.WriteFile(filepath.Join(host, "relay-channels.json"), []byte("{not json"), 0o600); err != nil {
		t.Fatal(err)
	}
	hosts, err := Build(root, Options{}, deps)
	if err != nil || len(hosts[0].Unreadable) != 1 || hosts[0].Unreadable[0].File != "relay-channels.json" || len(hosts[0].Projects) == 0 {
		t.Fatalf("%v %+v", err, hosts)
	}
}

// The --format json fields are a contract for scripts and later commands (claude-test's review point 5).
func TestJSONFieldsArePinned(t *testing.T) {
	keys := func(value any) []string {
		raw, _ := json.Marshal(value)
		var m map[string]any
		_ = json.Unmarshal(raw, &m)
		var out []string
		for key := range m {
			out = append(out, key)
		}
		sort.Strings(out)
		return out
	}
	agent := keys(Agent{Session: "s"})
	want := []string{"alias", "connect", "folder", "pool_state", "project_ref", "projects_read_at", "runtime_kind", "started_by_board", "state", "tmux_session", "worker_name"}
	if !reflect.DeepEqual(agent, want) {
		t.Fatalf("agent fields %v", agent)
	}
	connect := keys(Connect{TTY: "t", Code: "c"})
	if strings.Join(connect, ",") != "code,command,kind,tty" {
		t.Fatalf("connect fields %v", connect)
	}
	host := keys(Host{})
	if strings.Join(host, ",") != "board_last_answered_at,host_id,host_label,platform_project,projects,target_id,tenant,unreadable" {
		t.Fatalf("host fields %v", host)
	}
}
