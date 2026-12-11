package conformance

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func setupSourceFixture(t *testing.T, bin, home string) string {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		origin := "http://" + r.Host
		switch {
		case r.Method == http.MethodPost && r.URL.Path == endpointPath:
			w.Header().Set("WWW-Authenticate", fmt.Sprintf(`Bearer resource_metadata="%s/metadata"`, origin))
			w.WriteHeader(http.StatusUnauthorized)
		case r.Method == http.MethodGet && r.URL.Path == "/metadata":
			_ = json.NewEncoder(w).Encode(map[string]string{"resource": origin + endpointPath})
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(server.Close)
	out, config, err := setup(t, bin, home, server.URL+endpointPath)
	if err != nil {
		t.Fatalf("setup: %v\n%s", err, out)
	}
	return config
}

func TestSourceStatusAndCommitApproval(t *testing.T) {
	bin := client(t)
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	config := setupSourceFixture(t, bin, home)
	type selection struct {
		Selected      map[string]any `json:"selected"`
		ActiveRelease map[string]any `json:"active_release"`
	}
	status := func() selection {
		t.Helper()
		out, err := runIsolatedClient(t, bin, home, "source", "status", "--config", config)
		var reply struct {
			OK     bool      `json:"ok"`
			Result selection `json:"result"`
		}
		if decodeErr := json.Unmarshal(out, &reply); decodeErr != nil || err != nil ||
			!reply.OK || len(reply.Result.Selected) == 0 {
			t.Fatalf("source status: exit=%v decode=%v ok=%v", err, decodeErr, reply.OK)
		}
		return reply.Result
	}
	before := status()

	git := func(args ...string) string {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = home
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + home, "GIT_CONFIG_NOSYSTEM=1"}
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %s: %v\n%s", args[0], err, out)
		}
		return strings.TrimSpace(string(out))
	}
	git("init", "-q")
	git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-q", "--allow-empty", "-m", "Approved")
	approved := git("rev-parse", "HEAD")
	git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-q", "--allow-empty", "-m", "Moved")
	moved := git("rev-parse", "HEAD")

	out, err := runIsolatedClient(t, bin, home, "source", "use-code", "--config", config,
		"--repository", home, "--ref", "HEAD", "--expect", approved)
	var refusal struct {
		OK    bool `json:"ok"`
		Error struct {
			Code    string            `json:"code"`
			Details map[string]string `json:"details"`
		} `json:"error"`
	}
	if decodeErr := json.Unmarshal(out, &refusal); decodeErr != nil || err == nil ||
		refusal.OK || refusal.Error.Code != "work_relay_source_commit_unexpected" ||
		refusal.Error.Details["expected"] != approved || refusal.Error.Details["resolved"] != moved {
		t.Fatalf("unexpected source approval result: %v (%v): %+v", err, decodeErr, refusal)
	}
	if after := status(); !reflect.DeepEqual(before, after) {
		t.Fatal("refused selection changed the active source")
	}
}

// This exercises the installer, rather than starting any host relay. The
// caller supplies a disposable checkout with two installable revisions.
func TestSourceActivationAndSwitchBack(t *testing.T) {
	bin := client(t)
	repo := os.Getenv("PB_SOURCE_REPOSITORY")
	first, second := os.Getenv("PB_SOURCE_FIRST_COMMIT"), os.Getenv("PB_SOURCE_SECOND_COMMIT")
	if repo == "" || first == "" || second == "" {
		t.Skip("set PB_SOURCE_REPOSITORY and both PB_SOURCE_*_COMMIT values to run isolated activation")
	}
	if first == second {
		t.Fatal("source activation needs two different commits")
	}
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	config := setupSourceFixture(t, bin, home)
	for _, commit := range []string{first, second, first} {
		var report struct {
			OK     bool `json:"ok"`
			Result struct {
				State        string         `json:"state"`
				Selected     map[string]any `json:"selected"`
				RelayRunning bool           `json:"relay_installed"`
				NeedsRestart bool           `json:"relay_restart_required"`
			} `json:"result"`
		}
		out, err := runIsolatedClientWithTimeout(t, bin, home, 3*time.Minute, "source", "use-code",
			"--config", config, "--repository", repo, "--ref", commit, "--expect", commit)
		if decodeErr := json.Unmarshal(out, &report); decodeErr != nil || err != nil || !report.OK ||
			report.Result.State != "selected" || report.Result.RelayRunning || !report.Result.NeedsRestart {
			t.Fatalf("activation %s: exit=%v decode=%v reply=%s", commit, err, decodeErr, out)
		}
		if report.Result.Selected["mode"] != "snapshot" || report.Result.Selected["commit"] != commit {
			t.Fatalf("activation selected %+v, want snapshot %s", report.Result.Selected, commit)
		}
		out, err = runIsolatedClient(t, bin, home, "source", "status", "--config", config)
		var status struct {
			OK     bool `json:"ok"`
			Result struct {
				Selected map[string]any `json:"selected"`
			} `json:"result"`
		}
		if decodeErr := json.Unmarshal(out, &status); decodeErr != nil || err != nil || !status.OK ||
			!reflect.DeepEqual(status.Result.Selected, report.Result.Selected) {
			t.Fatalf("status after %s: exit=%v decode=%v selection=%+v", commit, err, decodeErr, status.Result.Selected)
		}
	}
}
