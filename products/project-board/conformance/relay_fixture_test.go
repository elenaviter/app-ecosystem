package conformance

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

type relayFixture struct {
	bin, relayBin, home, config string
	board                       *fakeBoard
	env                         []string
}

// fakeBoard plays the board and its Connection Hub on loopback: setup's MCP
// discovery, and an authorization server that approves a device login at once
// and issues one Card bearer. Every other request goes to the case's handler.
type fakeBoard struct {
	server  *httptest.Server
	mu      sync.Mutex
	bearer  string
	issued  int
	refused []string // token requests the authorization server refused, by error
	revoked int
	// cardRevoked: the Card's owner revoked it, so its refresh is refused (400 invalid_grant)
	cardRevoked bool
	// expiresIn: the lifetime of each token the authorization server issues, by issue (the device login first); an
	// issue past the list lives an hour
	expiresIn []int
	// rotate: every issue after the first mints a new bearer, and the board admits only the newest
	rotate   bool
	mcpCalls []string
	bus      *dataBus
	// uploads: every post the client made to an attachment slot the board
	// minted (uploadPath + the slot's name), by slot, in order
	uploads map[string][]boardUpload
	// downloads: the files the board offers behind a signed link (downloadPath
	// + the file's name), and how many times each was fetched
	downloads map[string][]byte
	fetched   map[string]int
}

// downloadPath is where the fake board serves a file it delivers with a mail.
const downloadPath = "/conformance-download/"

// offer serves data behind a link the board would sign, and returns the link.
func (b *fakeBoard) offer(name string, data []byte) string {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.downloads == nil {
		b.downloads, b.fetched = map[string][]byte{}, map[string]int{}
	}
	b.downloads[name] = data
	return b.origin() + downloadPath + name
}

// fetches is how many times the file offered as name was fetched.
func (b *fakeBoard) fetches(name string) int {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.fetched[name]
}

// uploadPath is where the fake board's attachment slots take their upload.
const uploadPath = "/conformance-upload/"

// boardUpload is one file posted to an attachment slot.
type boardUpload struct {
	contentType string
	body        []byte
}

func (b *fakeBoard) origin() string { return b.server.URL }

func writeJSON(t *testing.T, w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	if err := json.NewEncoder(w).Encode(value); err != nil {
		t.Errorf("write %T: %v", value, err)
	}
}

func newFakeBoard(t *testing.T, boardRoutes http.Handler) *fakeBoard {
	t.Helper()
	board := &fakeBoard{bearer: "conformance-card-bearer"}
	board.bus = newDataBus(t, board.bearer)
	board.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		origin := "http://" + r.Host
		issuer := origin + "/oauth"
		switch {
		case r.Method == http.MethodPost && r.URL.Path == endpointPath && r.Header.Get("Authorization") == "":
			w.Header().Set("WWW-Authenticate", fmt.Sprintf(`Bearer resource_metadata="%s/metadata"`, origin))
			w.WriteHeader(http.StatusUnauthorized)
		case r.Method == http.MethodGet && r.URL.Path == "/metadata":
			writeJSON(t, w, http.StatusOK, map[string]any{
				"resource":              origin + endpointPath,
				"authorization_servers": []string{issuer},
			})
		case r.Method == http.MethodGet && (r.URL.Path == "/.well-known/oauth-authorization-server/oauth" ||
			r.URL.Path == "/oauth/.well-known/oauth-authorization-server"):
			writeJSON(t, w, http.StatusOK, map[string]any{
				"issuer":                                issuer,
				"authorization_endpoint":                issuer + "/authorize",
				"token_endpoint":                        issuer + "/token",
				"registration_endpoint":                 issuer + "/register",
				"device_authorization_endpoint":         issuer + "/device",
				"revocation_endpoint":                   issuer + "/revoke",
				"grant_types_supported":                 []string{"authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:device_code"},
				"response_types_supported":              []string{"code"},
				"code_challenge_methods_supported":      []string{"S256"},
				"token_endpoint_auth_methods_supported": []string{"none"},
			})
		case r.Method == http.MethodPost && r.URL.Path == "/oauth/register":
			var req map[string]any
			_ = json.NewDecoder(r.Body).Decode(&req)
			writeJSON(t, w, http.StatusCreated, map[string]any{
				"client_id":                  "conformance-client",
				"redirect_uris":              req["redirect_uris"],
				"token_endpoint_auth_method": "none",
				"grant_types":                req["grant_types"],
				"response_types":             []string{"code"},
			})
		case r.Method == http.MethodPost && r.URL.Path == "/oauth/device":
			writeJSON(t, w, http.StatusOK, map[string]any{
				"device_code":               "conformance-device-code",
				"user_code":                 "CONF-0001",
				"verification_uri":          issuer + "/verify",
				"verification_uri_complete": issuer + "/verify?user_code=CONF-0001",
				"expires_in":                600,
				"interval":                  1,
			})
		case r.Method == http.MethodPost && r.URL.Path == "/oauth/token":
			// as the platform's token endpoint (oauth/http/routes.py): the grant type first; a device
			// code needs its client, a refresh compares the client only when one is sent
			_ = r.ParseForm()
			problem := ""
			clientID := r.PostForm.Get("client_id")
			switch r.PostForm.Get("grant_type") {
			case "urn:ietf:params:oauth:grant-type:device_code":
				switch {
				case clientID == "" || r.PostForm.Get("device_code") == "":
					problem = "invalid_request"
				case r.PostForm.Get("device_code") != "conformance-device-code":
					// the device store has no such code
					problem = "expired_token"
				case clientID != "conformance-client":
					problem = "device_client_mismatch"
				}
			case "refresh_token":
				board.mu.Lock()
				revoked := board.cardRevoked
				board.mu.Unlock()
				switch {
				case r.PostForm.Get("refresh_token") == "":
					problem = "invalid_request"
				case r.PostForm.Get("refresh_token") != "conformance-refresh" || revoked ||
					(clientID != "" && clientID != "conformance-client"):
					problem = "invalid_grant"
				}
			default:
				problem = "unsupported_grant_type"
			}
			board.mu.Lock()
			lifetime := 3600
			if problem != "" {
				board.refused = append(board.refused, problem)
			} else {
				board.issued++
				if board.issued <= len(board.expiresIn) {
					lifetime = board.expiresIn[board.issued-1]
				}
				if board.rotate && board.issued > 1 {
					board.bearer = fmt.Sprintf("conformance-card-bearer-%d", board.issued)
					board.bus.admitOnly(board.bearer)
				}
			}
			bearer := board.bearer
			board.mu.Unlock()
			if problem != "" {
				writeJSON(t, w, http.StatusBadRequest, map[string]any{"error": problem})
				return
			}
			writeJSON(t, w, http.StatusOK, map[string]any{
				"access_token":  bearer,
				"token_type":    "Bearer",
				"expires_in":    lifetime,
				"refresh_token": "conformance-refresh",
				"access_id":     "conformance-card",
				"card_kind":     "agent",
			})
		case r.Method == http.MethodPost && strings.HasPrefix(r.URL.Path, uploadPath):
			body, err := io.ReadAll(r.Body)
			if err != nil {
				t.Errorf("read upload: %v", err)
			}
			board.mu.Lock()
			if board.uploads == nil {
				board.uploads = map[string][]boardUpload{}
			}
			slot := strings.TrimPrefix(r.URL.Path, uploadPath)
			board.uploads[slot] = append(board.uploads[slot], boardUpload{r.Header.Get("Content-Type"), body})
			board.mu.Unlock()
			w.WriteHeader(http.StatusNoContent)
		case r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, downloadPath):
			name := strings.TrimPrefix(r.URL.Path, downloadPath)
			board.mu.Lock()
			data, ok := board.downloads[name]
			if ok {
				board.fetched[name]++
			}
			board.mu.Unlock()
			if !ok {
				http.NotFound(w, r)
				return
			}
			w.Header().Set("Content-Type", "application/octet-stream")
			_, _ = w.Write(data)
		case r.Method == http.MethodPost && r.URL.Path == "/oauth/revoke":
			board.mu.Lock()
			board.revoked++
			board.mu.Unlock()
			w.WriteHeader(http.StatusOK)
		case r.Method == http.MethodPost && r.URL.Path == endpointPath:
			board.serveMCP(t, w, r)
		case r.URL.Path == "/socket.io/":
			board.bus.ServeHTTP(w, r)
		default:
			boardRoutes.ServeHTTP(w, r)
		}
	}))
	t.Cleanup(board.server.Close)
	return board
}

// serveMCP answers the board's MCP endpoint for the Card's bearer: enough of
// the protocol for the client to confirm that its new Card reaches the board.
func (b *fakeBoard) serveMCP(t *testing.T, w http.ResponseWriter, r *http.Request) {
	b.mu.Lock()
	bearer := b.bearer
	b.mu.Unlock()
	if r.Header.Get("Authorization") != "Bearer "+bearer {
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	var req struct {
		ID     json.RawMessage `json:"id"`
		Method string          `json:"method"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		http.Error(w, "invalid JSON-RPC", http.StatusBadRequest)
		return
	}
	b.mu.Lock()
	b.mcpCalls = append(b.mcpCalls, req.Method)
	b.mu.Unlock()
	if len(req.ID) == 0 {
		w.WriteHeader(http.StatusAccepted)
		return
	}
	reply := map[string]any{"jsonrpc": "2.0", "id": req.ID}
	switch req.Method {
	case "initialize":
		reply["result"] = map[string]any{
			"protocolVersion": "2025-11-25",
			"capabilities":    map[string]any{"tools": map[string]any{}},
			"serverInfo":      map[string]any{"name": "problem_board", "version": "conformance"},
		}
	case "tools/list":
		reply["result"] = map[string]any{"tools": []any{}}
	default:
		reply["error"] = map[string]any{"code": -32601, "message": "Method not found"}
	}
	writeJSON(t, w, http.StatusOK, reply)
}

// relayExecutable is the relay under test: PB_RELAY when set, otherwise the
// client. A case can then pair one client's commands with another client's
// relay over the same temporary home, configuration and state.
func relayExecutable(t *testing.T, bin string) string {
	t.Helper()
	name := os.Getenv("PB_RELAY")
	if name == "" {
		return bin
	}
	relay, err := exec.LookPath(name)
	if err != nil {
		t.Fatal(err)
	}
	relay, err = filepath.Abs(relay)
	if err != nil {
		t.Fatal(err)
	}
	return relay
}

func newRelayFixture(t *testing.T, boardRoutes http.Handler) relayFixture {
	t.Helper()
	bin := client(t)
	home := t.TempDir()
	board := newFakeBoard(t, boardRoutes)
	out, config, err := setup(t, bin, home, board.origin()+endpointPath)
	if err != nil {
		t.Fatalf("setup: %v\n%s", err, out)
	}
	return relayFixture{
		bin: bin, relayBin: relayExecutable(t, bin), home: home, config: config, board: board,
		env: []string{
			"PATH=" + os.Getenv("PATH"), "HOME=" + home,
			"XDG_CONFIG_HOME=" + filepath.Join(home, "config"),
			"XDG_STATE_HOME=" + filepath.Join(home, "xdg-state"),
		},
	}
}

// admittedWorker is one worker channel whose Card the fake board issued.
type admittedWorker struct {
	profile, name string
}

// newAdmittedRelayFixture enrolls one Codex worker session on a fresh fixture
// and authorizes its Card by device login, through the client's own commands
// and its own native store. The relay's next cycle opens that channel.
func newAdmittedRelayFixture(t *testing.T) (relayFixture, admittedWorker) {
	t.Helper()
	return newAdmittedRelayFixtureWith(t, nil)
}

// newAdmittedRelayFixtureWith is newAdmittedRelayFixture with the fake board configured by configure, when given,
// before the device login.
func newAdmittedRelayFixtureWith(t *testing.T, configure func(*fakeBoard)) (relayFixture, admittedWorker) {
	t.Helper()
	fixture := newRelayFixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("unexpected board request: %s %s", r.Method, r.URL.Path)
		http.NotFound(w, r)
	}))
	if configure != nil {
		fixture.board.mu.Lock()
		configure(fixture.board)
		fixture.board.mu.Unlock()
	}
	fixture.env = append(privateSecretService(t, fixture.home),
		"XDG_CONFIG_HOME="+filepath.Join(fixture.home, "config"),
		"XDG_STATE_HOME="+filepath.Join(fixture.home, "state"))

	var listen struct {
		OK     bool `json:"ok"`
		Result struct {
			Channel struct {
				Profile    string `json:"profile"`
				WorkerName string `json:"worker_name"`
				State      string `json:"state"`
			} `json:"channel"`
		} `json:"result"`
	}
	out, err := fixture.run(t, fixture.bin, "worker", "listen", "--config", fixture.config,
		"--runtime-kind", "codex", "--runtime-session-id", "conformance-session", "--alias", "conformance")
	if err != nil || json.Unmarshal(out, &listen) != nil || !listen.OK || listen.Result.Channel.Profile == "" {
		t.Fatalf("listen should enroll the session: %v\n%s", err, out)
	}
	if listen.Result.Channel.State != "pending_authorization" {
		t.Fatalf("a new channel waits for its Card, got %q", listen.Result.Channel.State)
	}

	out, err = fixture.run(t, fixture.bin, "worker", "authorize", "--config", fixture.config,
		"--device", "--wait-seconds", "10", listen.Result.Channel.Profile)
	var authorize struct {
		OK     bool `json:"ok"`
		Result struct {
			Authorized bool `json:"authorized"`
		} `json:"result"`
	}
	if err != nil || json.Unmarshal(lastJSON(out), &authorize) != nil || !authorize.OK || !authorize.Result.Authorized {
		t.Fatalf("device login should authorize the Card: %v\n%s", err, out)
	}
	return fixture, admittedWorker{profile: listen.Result.Channel.Profile, name: listen.Result.Channel.WorkerName}
}

// run executes one command of bin in the fixture's home and environment, and fails the test when it hangs.
func (f relayFixture) run(t *testing.T, bin string, args ...string) ([]byte, error) {
	t.Helper()
	out, err, timedOut := f.runBounded(bin, args...)
	if timedOut != nil {
		t.Fatalf("%v", timedOut)
	}
	return out, err
}

// runBounded is run without failing the test, so a goroutine other than the test's may call it: a command that
// outlives its 60 s comes back as timedOut, named, for the test's own goroutine to report.
func (f relayFixture) runBounded(bin string, args ...string) (out []byte, err, timedOut error) {
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, bin, args...)
	cmd.Dir, cmd.Env = f.home, f.env
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, err = cmd.Output()
	if ctx.Err() != nil {
		return out, err, fmt.Errorf("%s: %w", commandName(args), ctx.Err())
	}
	if err != nil {
		err = fmt.Errorf("%w: %s", err, stderr.String())
	}
	return out, err, nil
}

// commandName is a command's first two words, for a failure message.
func commandName(args []string) string { return strings.Join(args[:min(2, len(args))], " ") }

// relayOnce runs one foreground cycle of the relay under test.
func (f relayFixture) relayOnce(t *testing.T) ([]byte, error) {
	t.Helper()
	return f.run(t, f.relayBin, "relay", "--config", f.config, "--once")
}

// lastJSON is the last line of out that starts a JSON object, or out itself:
// a command that prints guidance first ends with its reply.
func lastJSON(out []byte) []byte {
	trimmed := bytes.TrimSpace(out)
	if index := bytes.LastIndex(trimmed, []byte("\n{")); index >= 0 {
		return trimmed[index+1:]
	}
	return trimmed
}

func TestForegroundRelayWithNoChannels(t *testing.T) {
	fixture := newRelayFixture(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("unexpected board request: %s %s", r.Method, r.URL.Path)
		http.NotFound(w, r)
	}))
	out, err := fixture.relayOnce(t)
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
