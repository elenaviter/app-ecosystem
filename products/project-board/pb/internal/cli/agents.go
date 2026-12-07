package cli

import (
	"flag"
	"fmt"
	"io"
	"strings"
	"time"

	"pb/internal/hostconfig"
	"pb/internal/inventory"
	"pb/internal/output"
	"pb/internal/procs"
)

// agentsDeps is replaced in tests.
var agentsDeps = func() inventory.Deps {
	return inventory.Deps{Table: procs.NewSystemTable(nil), FS: procs.OSFS{}, Tmux: procs.ReadTmux(nil)}
}

var runtimeNames = map[string]string{"claude-code": "Claude Code", "codex": "Codex"}

func runAgents(args []string, stdout, stderr io.Writer) int {
	flags := flag.NewFlagSet("agents", flag.ContinueOnError)
	flags.SetOutput(stderr)
	format := flags.String("format", "brief", "brief or json")
	project := flags.String("project", "", "only this project (its name or ref)")
	all := flags.Bool("all", false, "also agents that are retired or were never approved")
	timings := flags.Bool("timings", false, "write each step's time to stderr")
	if err := flags.Parse(args); err != nil {
		return output.Fail(stdout, output.Brief, output.Failure{Code: "pb_go_arguments_invalid", Message: err.Error()})
	}
	chosen, ok := output.ParseFormat(*format)
	if !ok {
		return output.Fail(stdout, output.Brief, output.Failure{Code: "pb_go_format_invalid", Message: "Use --format brief or --format json."})
	}
	started := time.Now()
	step := func(name string, since time.Time) {
		if *timings {
			fmt.Fprintf(stderr, "timing %s %d ms\n", name, time.Since(since).Milliseconds())
		}
	}
	root, err := hostconfig.Root()
	if err != nil {
		return output.Fail(stdout, chosen, output.Failure{Code: "agents_home_unknown", Message: "This machine's home folder can't be found."})
	}
	at := time.Now()
	deps := agentsDeps()
	step("processes_and_tmux", at)
	at = time.Now()
	hosts, err := inventory.Build(root, inventory.Options{All: *all, Project: strings.TrimSpace(*project)}, deps)
	step("agents", at)
	if err != nil {
		return output.Fail(stdout, chosen, output.Failure{Code: "agents_state_unreadable", Message: "pb's folders on this machine can't be read."})
	}
	if len(hosts) == 0 {
		return output.Fail(stdout, chosen, output.Failure{
			Code:    "agents_no_relay_here",
			Message: "pb has no agents set up on this machine yet.",
		})
	}
	if chosen == output.JSON {
		_ = output.WriteJSON(stdout, map[string]any{"ok": true, "hosts": hosts})
	} else {
		writeBrief(stdout, hosts)
	}
	step("total", started)
	return 0
}

func writeBrief(w io.Writer, hosts []inventory.Host) {
	fmt.Fprintln(w, "OK")
	for _, host := range hosts {
		label := host.HostID
		if host.Label != "" {
			label += " (" + host.Label + ")"
		}
		fmt.Fprintf(w, "host: %s · board %s · %s/%s\n", label, host.TargetID, host.Tenant, host.Project)
		if host.BoardLastAnsweredAt != "" {
			fmt.Fprintf(w, "board last answered this machine: %s\n", host.BoardLastAnsweredAt)
		} else {
			fmt.Fprintln(w, "board last answered this machine: not recorded")
		}
		for _, unreadable := range host.Unreadable {
			fmt.Fprintf(w, "unreadable: %s %s\n", unreadable.File, unreadable.Code)
		}
		for _, project := range host.Projects {
			heading := "--- project not known on this machine yet"
			if project.Ref != "" {
				heading = fmt.Sprintf("--- %s (%s)", project.Name, project.Ref)
			}
			if readAt := projectsReadAt(project); readAt != "" {
				heading += " · projects as of " + readAt
			}
			fmt.Fprintln(w, heading)
			for _, agent := range project.Agents {
				writeAgent(w, agent)
			}
		}
	}
}

func projectsReadAt(project inventory.Project) string {
	oldest := ""
	for _, agent := range project.Agents {
		if agent.ProjectsReadAt != "" && (oldest == "" || agent.ProjectsReadAt < oldest) {
			oldest = agent.ProjectsReadAt
		}
	}
	return oldest
}

func writeAgent(w io.Writer, agent inventory.Agent) {
	runtime := runtimeNames[agent.RuntimeKind]
	if runtime == "" {
		runtime = agent.RuntimeKind
	}
	words := []string{agent.Alias, runtime, string(agent.State)}
	if agent.State == procs.Running {
		if agent.StartedByBoard {
			words = append(words, "started from the board")
		} else {
			words = append(words, "started by hand")
		}
	}
	if agent.PoolState != "" && agent.PoolState != "active" {
		words = append(words, agent.PoolState)
	}
	fmt.Fprintf(w, "%s (%s)\n", strings.Join(words, " · "), agent.WorkerName)
	switch agent.Connect.Kind {
	case "tmux":
		fmt.Fprintf(w, "  %s\n", agent.Connect.Command)
	case "tty":
		where := "in a terminal"
		if agent.Connect.TTY != "" {
			where += " on " + agent.Connect.TTY
		}
		fmt.Fprintf(w, "  %s, folder %s: switch to that terminal\n", where, agent.Folder)
	case "resume":
		fmt.Fprintln(w, "  start it again here:")
		for _, line := range strings.Split(agent.Connect.Command, "\n") {
			fmt.Fprintf(w, "    %s\n", line)
		}
	default:
		if agent.Connect.Code == "agents_state_unknown" {
			fmt.Fprintln(w, "  can't tell whether it runs (a Codex app may be serving it)")
		} else {
			fmt.Fprintf(w, "  no resume line can be built here (%s)\n", agent.Connect.Code)
		}
	}
}
