// Package cli is the command tree of the Go pb. Commands keep the Python pb's names and output contract, so a
// command moves over unchanged when the Python one is retired (W1163). Today: agents (W1198).
package cli

import (
	"fmt"
	"io"

	"pb/internal/output"
)

// command is one subcommand: its name, one line of help, and what it runs.
type command struct {
	name    string
	summary string
	hidden  bool
	run     func(args []string, stdout, stderr io.Writer) int
}

func commands() []command {
	return []command{
		{name: "agents", summary: "This machine's agents per project, whether each runs, and how to reach its console. Works with the board down.", run: runAgents},
	}
}

// Main runs one command line and returns the exit status.
func Main(args []string, stdout, stderr io.Writer) int {
	if len(args) == 0 || args[0] == "-h" || args[0] == "--help" || args[0] == "help" {
		usage(stdout)
		return 0
	}
	for _, c := range commands() {
		if c.name == args[0] {
			return c.run(args[1:], stdout, stderr)
		}
	}
	return output.Fail(stdout, output.Brief, output.Failure{
		Code:    "pb_go_command_unknown",
		Message: fmt.Sprintf("pb-go has no command %q; run pb-go help.", args[0]),
	})
}

func usage(w io.Writer) {
	fmt.Fprintln(w, "usage: pb-go <command> [options]")
	fmt.Fprintln(w)
	for _, c := range commands() {
		if !c.hidden {
			fmt.Fprintf(w, "  %-8s %s\n", c.name, c.summary)
		}
	}
}
