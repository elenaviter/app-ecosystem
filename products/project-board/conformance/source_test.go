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
)

func TestSourceStatusAndCommitApproval(t *testing.T) {
	bin := client(t)
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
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
	defer server.Close()
	out, config, err := setup(t, bin, home, server.URL+endpointPath)
	if err != nil {
		t.Fatalf("setup: %v\n%s", err, out)
	}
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

	out, err = runIsolatedClient(t, bin, home, "source", "use-code", "--config", config,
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
