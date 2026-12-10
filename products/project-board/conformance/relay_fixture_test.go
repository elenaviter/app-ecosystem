package conformance

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
)

type relayFixture struct {
	bin, home, config string
}

func newRelayFixture(t *testing.T, boardRoutes http.Handler) relayFixture {
	t.Helper()
	bin := client(t)
	home := t.TempDir()
	board := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		origin := "http://" + r.Host
		switch {
		case r.Method == http.MethodPost && r.URL.Path == endpointPath && r.Header.Get("Authorization") == "":
			w.Header().Set("WWW-Authenticate", fmt.Sprintf(`Bearer resource_metadata="%s/metadata"`, origin))
			w.WriteHeader(http.StatusUnauthorized)
		case r.Method == http.MethodGet && r.URL.Path == "/metadata":
			w.Header().Set("Content-Type", "application/json")
			if err := json.NewEncoder(w).Encode(map[string]string{"resource": origin + endpointPath}); err != nil {
				t.Errorf("write discovery metadata: %v", err)
			}
		default:
			boardRoutes.ServeHTTP(w, r)
		}
	}))
	t.Cleanup(board.Close)

	out, config, err := setup(t, bin, home, board.URL+endpointPath)
	if err != nil {
		t.Fatalf("setup: %v\n%s", err, out)
	}
	return relayFixture{bin: bin, home: home, config: config}
}

func TestForegroundRelayWithNoChannels(t *testing.T) {
	fixture := newRelayFixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("unexpected board request: %s %s", r.Method, r.URL.Path)
		http.NotFound(w, r)
	}))
	out, err := runIsolatedClient(t, fixture.bin, fixture.home, "relay", "--config", fixture.config, "--once")
	if err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}
	var reply struct {
		OK bool `json:"ok"`
	}
	if err := json.Unmarshal(out, &reply); err != nil || !reply.OK {
		t.Fatalf("relay should complete a cycle: decode=%v reply=%s", err, out)
	}
}
