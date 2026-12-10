package conformance

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
)

const endpointPath = "/api/integrations/bundles/example/sample/problem-board@1-0/public/mcp/problem_board"

func client(t *testing.T) string {
	t.Helper()
	name := os.Getenv("PB_CLIENT")
	if name == "" {
		t.Skip("set PB_CLIENT to the executable under test")
	}
	bin, err := exec.LookPath(name)
	if err != nil {
		t.Fatal(err)
	}
	bin, err = filepath.Abs(bin)
	if err != nil {
		t.Fatal(err)
	}
	return bin
}

func setup(t *testing.T, bin, home, endpoint string) ([]byte, string, error) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	config := filepath.Join(home, "relay.json")
	cmd := exec.CommandContext(ctx, bin, "setup", "--target-id", "example-board",
		"--endpoint", endpoint, "--host-id", "example-host", "--allow-root", home,
		"--config", config, "--state-root", filepath.Join(home, "state"),
		"--connection-hub-state-root", filepath.Join(home, "connection"))
	cmd.Dir = home
	cmd.Env = []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + home, "XDG_CONFIG_HOME=" + filepath.Join(home, "config"),
		"XDG_STATE_HOME=" + filepath.Join(home, "xdg-state"), "NO_PROXY=127.0.0.1",
	}
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, err := cmd.Output()
	if ctx.Err() != nil {
		t.Fatal(ctx.Err())
	}
	if err != nil {
		err = fmt.Errorf("%w: %s", err, stderr.String())
	}
	return out, config, err
}

func TestSetupEndpoint(t *testing.T) {
	bin := client(t)
	cases := []struct {
		name      string
		challenge bool
		wantCalls []string
	}{
		{"board challenge and metadata", true, []string{"initialize", "metadata"}},
		{"ordinary HTTP endpoint", false, []string{"initialize"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var calls []string
			record := func(call string) {
				mu.Lock()
				defer mu.Unlock()
				calls = append(calls, call)
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "" {
					t.Error("setup sent an authorization header")
					http.Error(w, "unexpected authorization", http.StatusBadRequest)
					return
				}
				origin := "http://" + r.Host
				switch {
				case r.Method == http.MethodPost && r.URL.Path == endpointPath:
					var req struct {
						Method string `json:"method"`
					}
					if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Method != "initialize" {
						t.Errorf("expected an MCP initialize request, got %q (%v)", req.Method, err)
					}
					record("initialize")
					if tc.challenge {
						w.Header().Set("WWW-Authenticate", fmt.Sprintf(`Bearer resource_metadata="%s/metadata"`, origin))
						w.WriteHeader(http.StatusUnauthorized)
					}
				case r.Method == http.MethodGet && r.URL.Path == "/metadata":
					record("metadata")
					w.Header().Set("Content-Type", "application/json")
					_ = json.NewEncoder(w).Encode(map[string]string{"resource": origin + endpointPath})
				default:
					t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
					http.NotFound(w, r)
				}
			}))
			defer server.Close()

			endpoint := server.URL + endpointPath
			out, config, err := setup(t, bin, t.TempDir(), endpoint)
			mu.Lock()
			gotCalls := append([]string(nil), calls...)
			mu.Unlock()
			if !reflect.DeepEqual(gotCalls, tc.wantCalls) {
				t.Fatalf("board requests = %v, want %v", gotCalls, tc.wantCalls)
			}
			if !tc.challenge {
				if err == nil || !strings.Contains(string(out)+err.Error(), "work_setup_endpoint_not_board") {
					t.Fatalf("expected the named setup refusal, got %s (%v)", out, err)
				}
				if _, err := os.Stat(config); !os.IsNotExist(err) {
					t.Fatalf("refused setup should leave no config, stat error = %v", err)
				}
				return
			}
			if err != nil {
				t.Fatalf("setup failed: %v\n%s", err, out)
			}
			data, err := os.ReadFile(config)
			if err != nil {
				t.Fatal(err)
			}
			var settings struct {
				Target struct {
					Endpoint string `json:"endpoint"`
				} `json:"target"`
			}
			if err := json.Unmarshal(data, &settings); err != nil {
				t.Fatal(err)
			}
			if settings.Target.Endpoint != endpoint {
				t.Fatalf("config endpoint = %v, want %s", settings.Target.Endpoint, endpoint)
			}
		})
	}
}
