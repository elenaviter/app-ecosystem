package cli

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"pb/internal/inventory"
	"pb/internal/procs"
)

type emptyTable struct{}

func (emptyTable) Rows() ([]procs.Row, error)         { return nil, nil }
func (emptyTable) Cwds([]int) (map[int]string, error) { return map[int]string{}, nil }

func withHost(t *testing.T) {
	t.Helper()
	root := t.TempDir()
	host := filepath.Join(root, "problem-board", "targets", "board-a", "tenant__proj", "apps", "problem-board@1-0", "hosts", "mac-1")
	if err := os.MkdirAll(host, 0o700); err != nil {
		t.Fatal(err)
	}
	relay := `{"target":{"id":"board-a"},"host":{"id":"mac-1"},"workers":[{"alias":"x@mac","worker_name":"codex-x","runtime_kind":"codex","runtime_session_id":"SX","state":"active","working_directory":"/pbfixture-ws/x","runtime_launch":{"argv":["codex"],"cwd":"/pbfixture-ws/x"}}]}`
	if err := os.WriteFile(filepath.Join(host, "relay.json"), []byte(relay), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("KDCUBE_CLIENT_RUNTIME_HOME", root)
	previous := agentsDeps
	agentsDeps = func() inventory.Deps { return inventory.Deps{Table: emptyTable{}, FS: procs.OSFS{}} }
	t.Cleanup(func() { agentsDeps = previous })
}

func TestAgentsBrief(t *testing.T) {
	withHost(t)
	var out, errs bytes.Buffer
	if status := Main([]string{"agents"}, &out, &errs); status != 0 {
		t.Fatalf("status %d: %s", status, out.String())
	}
	text := out.String()
	for _, want := range []string{"OK\n", "host: mac-1 · board board-a · tenant/proj", "--- project not known on this machine yet",
		"x@mac · Codex · stopped (codex-x)", "    cd /pbfixture-ws/x && codex resume SX"} {
		if !strings.Contains(text, want) {
			t.Fatalf("missing %q in:\n%s", want, text)
		}
	}
}

func TestAgentsJSONAndTimings(t *testing.T) {
	withHost(t)
	var out, errs bytes.Buffer
	if status := Main([]string{"agents", "--format", "json", "--timings"}, &out, &errs); status != 0 {
		t.Fatalf("status %d", status)
	}
	var answer struct {
		OK    bool             `json:"ok"`
		Hosts []inventory.Host `json:"hosts"`
	}
	if err := json.Unmarshal(out.Bytes(), &answer); err != nil || !answer.OK || answer.Hosts[0].Projects[0].Agents[0].Connect.Kind != "resume" {
		t.Fatalf("%v %s", err, out.String())
	}
	if !strings.Contains(errs.String(), "timing total ") {
		t.Fatalf("timings: %q", errs.String())
	}
}

func TestNoRelayHereAndBadArguments(t *testing.T) {
	t.Setenv("KDCUBE_CLIENT_RUNTIME_HOME", t.TempDir())
	var out bytes.Buffer
	if status := Main([]string{"agents"}, &out, &bytes.Buffer{}); status != 1 || !strings.HasPrefix(out.String(), "ERROR agents_no_relay_here\n") {
		t.Fatalf("%d %q", status, out.String())
	}
	out.Reset()
	if status := Main([]string{"agents", "--format", "yaml"}, &out, &bytes.Buffer{}); status != 1 || !strings.HasPrefix(out.String(), "ERROR pb_go_format_invalid") {
		t.Fatalf("%q", out.String())
	}
	out.Reset()
	if status := Main([]string{"nope"}, &out, &bytes.Buffer{}); status != 1 || !strings.HasPrefix(out.String(), "ERROR pb_go_command_unknown") {
		t.Fatalf("%q", out.String())
	}
}

// pb agents must answer with the board down: nothing it is built from may open a network connection (W1198).
func TestTheAgentsCommandLinksNoNetworkPackage(t *testing.T) {
	if _, err := exec.LookPath("go"); err != nil {
		t.Skip("no go tool")
	}
	out, err := exec.Command("go", "list", "-deps", "pb/cmd/pb").Output()
	if err != nil {
		t.Fatal(err)
	}
	for _, dep := range strings.Fields(string(out)) {
		if dep == "net" || strings.HasPrefix(dep, "net/") || strings.HasPrefix(dep, "crypto/tls") {
			t.Fatalf("pb-go links %s", dep)
		}
	}
}
