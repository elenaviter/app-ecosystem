// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

// These tests read ../testdata/signin_flows.json, written by
// ../conformance/signin_fixtures.py: the loopback callback driven over a
// socket, and whole sign-ins against a fake authorization server, with the
// profiles.json bytes and the credential-store records they leave. Here the
// same sign-ins run against an httptest server and must leave the same files
// and records. Every token, code and secret is made up.

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// rawGet sends one GET with the request target as is (each character one
// byte, latin-1, as the Python case sends it) and returns the status and
// body, or 0 when the server closed without a response.
func rawGet(t *testing.T, port int, target string) (int, string) {
	t.Helper()
	connection, err := net.DialTimeout("tcp4", "127.0.0.1:"+strconv.Itoa(port), 5*time.Second)
	if err != nil {
		t.Fatalf("dial callback: %v", err)
	}
	defer connection.Close()
	_ = connection.SetDeadline(time.Now().Add(5 * time.Second))
	line := make([]byte, 0, len(target)+64)
	line = append(line, "GET "...)
	for _, r := range target {
		line = append(line, byte(r))
	}
	line = append(line, " HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"...)
	if _, err := connection.Write(line); err != nil {
		t.Fatalf("write callback request: %v", err)
	}
	data, _ := io.ReadAll(connection)
	if len(data) == 0 {
		return 0, ""
	}
	response, err := http.ReadResponse(bufio.NewReader(strings.NewReader(string(data))), nil)
	if err != nil {
		t.Fatalf("read callback response: %v", err)
	}
	defer response.Body.Close()
	body, _ := io.ReadAll(response.Body)
	return response.StatusCode, string(body)
}

func TestSignInFailureCodeSuppressesUnrecognizedDetails(t *testing.T) {
	err := authorizationError("unrecognized_code", "synthetic backend error")
	err.Details = map[string]any{"endpoint": "https://example.test/?fixture=untrusted"}
	if got := signInFailureCode(err); got != "unclassified" {
		t.Fatalf("sign-in diagnostic is %q, want unclassified", got)
	}
}

func TestSigninCallback(t *testing.T) {
	var fixture struct {
		Callback struct {
			Cases []struct {
				Name           string   `json:"name"`
				IssuerRequired bool     `json:"issuer_required"`
				Targets        []string `json:"targets"`
				Responses      []struct {
					Status int    `json:"status"`
					Body   string `json:"body"`
				} `json:"responses"`
				Outcome struct {
					Code   string `json:"code"`
					Issuer string `json:"issuer"`
					Error  string `json:"error"`
				} `json:"outcome"`
			} `json:"cases"`
			Configuration []struct {
				State   string `json:"state"`
				Issuer  string `json:"issuer"`
				Port    int    `json:"port"`
				Error   string `json:"error"`
				Message string `json:"message"`
			} `json:"configuration"`
		} `json:"callback"`
	}
	loadFixture(t, "signin_flows.json", &fixture)
	for _, c := range fixture.Callback.Cases {
		server, err := NewLoopbackCallbackServer("state-123", "https://hub.example", c.IssuerRequired, 0)
		if err != nil {
			t.Fatalf("%s: %v", c.Name, err)
		}
		port := server.listener.Addr().(*net.TCPAddr).Port
		for index, target := range c.Targets {
			status, body := rawGet(t, port, target)
			want := c.Responses[index]
			if status != want.Status || body != want.Body {
				t.Errorf("callback %s, target %q: %d %q, want %d %q", c.Name, target, status, body, want.Status, want.Body)
			}
		}
		_ = server.Close()
		callback, err := server.Wait(context.Background(), time.Second)
		if c.Outcome.Error != "" {
			if CodeOf(err) != c.Outcome.Error {
				t.Errorf("callback %s: want %s, got %v", c.Name, c.Outcome.Error, err)
			}
		} else if err != nil || callback.code != c.Outcome.Code || callback.Issuer != c.Outcome.Issuer {
			t.Errorf("callback %s: got %q %q %v, want %q %q", c.Name, callback.code, callback.Issuer, err, c.Outcome.Code, c.Outcome.Issuer)
		}
	}
	for _, c := range fixture.Callback.Configuration {
		server, err := NewLoopbackCallbackServer(c.State, c.Issuer, false, c.Port)
		if c.Error == "" {
			if err != nil {
				t.Errorf("callback configuration %+v: %v", c, err)
			} else {
				_ = server.Close()
			}
			continue
		}
		if e, ok := AsError(err); !ok || e.Code != c.Error || e.Message != c.Message {
			t.Errorf("callback configuration %+v: got %v", c, err)
		}
	}
}

// A callback's response carries no credential: its status page names none.
func TestCallbackStringRedactsCode(t *testing.T) {
	callback := AuthorizationCallback{code: "auth-code-secret", Issuer: "https://hub.example"}
	if strings.Contains(callback.String(), "auth-code-secret") || strings.Contains(fmt.Sprintf("%#v", callback), "auth-code-secret") {
		t.Fatal("AuthorizationCallback shows its code")
	}
}

// ------------------------------------------------------------ whole sign-ins

const (
	fixtureBase     = "http://hub.localhost:8000"
	fixtureNow      = 1_800_000_000
	fixtureStamp    = "2026-12-12T09:30:00+00:00"
	fixtureDeviceGr = deviceGrantType
)

var callbackPortRE = regexp.MustCompile(`http://127\.0\.0\.1:\d+/callback`)

type flowRequest struct {
	Method string         `json:"method"`
	Path   string         `json:"path"`
	Form   map[string]any `json:"form,omitempty"`
	JSON   map[string]any `json:"json,omitempty"`
}

type flowScenario struct {
	Authorize     map[string]any `json:"authorize"`
	First         map[string]any `json:"first"`
	Reconnect     map[string]any `json:"reconnect"`
	Token         map[string]any `json:"token"`
	DeviceScript  []string       `json:"device_script"`
	DeviceRefusal string         `json:"device_refusal"`
	RevokeStatus  int            `json:"revoke_status"`
	Probe         string         `json:"probe"`
	Callback      string         `json:"callback"`
	Existing      bool           `json:"existing"`
	// Away holds, by path, the refusals of a server that is away: a status, and after a colon the wait it names.
	Away       map[string][]string `json:"away"`
	Succession bool                `json:"-"`
}

type flowCase struct {
	Name     string       `json:"name"`
	Scenario flowScenario `json:"scenario"`
	Outcome  struct {
		Profile map[string]any `json:"profile"`
		Probe   map[string]any `json:"probe"`
		Error   string         `json:"error"`
		Message string         `json:"message"`
		Details map[string]any `json:"details"`
	} `json:"outcome"`
	Requests          []flowRequest    `json:"requests"`
	Sleeps            []float64        `json:"sleeps"`
	Presented         []map[string]any `json:"presented"`
	AuthorizationURLs []map[string]any `json:"authorization_urls"`
	ProfilesJSON      string           `json:"profiles_json"`
	Keyring           []struct {
		Service string `json:"service"`
		Account string `json:"account"`
		Value   string `json:"value"`
	} `json:"keyring"`
}

// fakeAuthorizationServer is signin_fixtures.FakeAuthorizationServer over
// httptest: the MCP endpoint's challenge (or, given the issued access token,
// a working MCP endpoint), the two metadata documents, registration, device
// authorization, the token endpoint and revocation.
type fakeAuthorizationServer struct {
	t        *testing.T
	server   *httptest.Server
	mu       sync.Mutex
	scenario flowScenario
	requests []flowRequest
	device   []string
	away     map[string][]string
	mcp      *fakeMCP
	// afterRevoke, when set, runs once the revocation is answered (tests of
	// what follows a revocation).
	afterRevoke func()
}

func newFakeAuthorizationServer(t *testing.T) *fakeAuthorizationServer {
	fake := &fakeAuthorizationServer{t: t, mcp: &fakeMCP{}}
	fake.server = httptest.NewServer(http.HandlerFunc(fake.serve))
	t.Cleanup(fake.server.Close)
	return fake
}

func (f *fakeAuthorizationServer) use(scenario flowScenario) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.scenario = scenario
	f.requests = nil
	f.away = map[string][]string{}
	for path, answers := range scenario.Away {
		f.away[path] = append([]string(nil), answers...)
	}
	f.device = append([]string(nil), scenario.DeviceScript...)
	if len(f.device) == 0 {
		f.device = []string{"ok"}
	}
}

func (f *fakeAuthorizationServer) tokenBody() map[string]any {
	if f.scenario.Token != nil {
		return f.scenario.Token
	}
	return map[string]any{"access_token": "access-1", "refresh_token": "refresh-1", "token_type": "Bearer",
		"expires_in": 3600, "access_id": "acc_42", "card_kind": "agent"}
}

// normalizeFlow is signin_fixtures.normalized after the base URL is
// replaced: the callback port and the PKCE verifier masked.
func (f *fakeAuthorizationServer) normalizeFlow(value any) any {
	switch typed := value.(type) {
	case string:
		return callbackPortRE.ReplaceAllString(strings.ReplaceAll(typed, f.server.URL, fixtureBase), "http://127.0.0.1:PORT/callback")
	case []any:
		out := make([]any, len(typed))
		for index, item := range typed {
			out[index] = f.normalizeFlow(item)
		}
		return out
	case map[string]any:
		out := map[string]any{}
		for key, item := range typed {
			if key == "code_verifier" {
				out[key] = "<verifier>"
			} else {
				out[key] = f.normalizeFlow(item)
			}
		}
		return out
	}
	return value
}

func (f *fakeAuthorizationServer) serve(w http.ResponseWriter, r *http.Request) {
	base := f.server.URL
	record := flowRequest{Method: r.Method, Path: r.URL.Path}
	body, _ := io.ReadAll(r.Body)
	if r.Method == http.MethodPost && r.URL.Path != "/mcp" {
		if strings.HasPrefix(r.Header.Get("Content-Type"), "application/json") {
			var decoded map[string]any
			_ = json.Unmarshal(body, &decoded)
			record.JSON = f.normalizeFlow(decoded).(map[string]any)
		} else {
			pairs, _ := pyParseQSL(string(body), true, false, 0)
			form := map[string]any{}
			for _, pair := range pairs {
				form[pair[0]] = pair[1]
			}
			record.Form = f.normalizeFlow(form).(map[string]any)
		}
	}
	f.mu.Lock()
	scenario := f.scenario
	if !(r.URL.Path == "/mcp" && r.Header.Get("Authorization") != "") {
		f.requests = append(f.requests, record)
	}
	refusal := ""
	if waiting := f.away[r.URL.Path]; len(waiting) > 0 {
		refusal, f.away[r.URL.Path] = waiting[0], waiting[1:]
	}
	f.mu.Unlock()
	if refusal != "" {
		status, after, _ := strings.Cut(refusal, ":")
		if after != "" {
			w.Header().Set("Retry-After", after)
		}
		code, _ := strconv.Atoi(status)
		w.WriteHeader(code)
		_, _ = w.Write([]byte("{}"))
		return
	}
	switch r.URL.Path {
	case "/mcp":
		if auth := r.Header.Get("Authorization"); auth != "" {
			token, _ := f.tokenBody()["access_token"].(string)
			if auth == "Bearer "+token {
				r.Body = io.NopCloser(strings.NewReader(string(body)))
				f.mcp.ServeHTTP(w, r)
				return
			}
		}
		w.Header().Set("WWW-Authenticate", `Bearer resource_metadata="`+base+`/.well-known/oauth-protected-resource/mcp", scope="mcp:tools"`)
		w.WriteHeader(http.StatusUnauthorized)
	case "/.well-known/oauth-protected-resource/mcp":
		writeJSON(w, map[string]any{"resource": base + "/mcp", "authorization_servers": []string{base},
			"scopes_supported": []string{"mcp:tools", "mcp:admin"}})
	case "/.well-known/oauth-authorization-server":
		writeJSON(w, map[string]any{
			"issuer": base, "authorization_endpoint": base + "/authorize",
			"token_endpoint": base + "/oauth/token", "registration_endpoint": base + "/oauth/register",
			"revocation_endpoint": base + "/oauth/revoke", "device_authorization_endpoint": base + "/oauth/device",
			"grant_types_supported":    []string{"authorization_code", "refresh_token", fixtureDeviceGr},
			"response_types_supported": []string{"code"}, "code_challenge_methods_supported": []string{"S256"},
			"token_endpoint_auth_methods_supported": []string{"none"}, "scopes_supported": []string{"mcp:tools", "mcp:admin"},
			"authorization_response_iss_parameter_supported": true, "device_succession_supported": scenario.Succession})
	case "/oauth/register":
		var payload map[string]any
		_ = json.Unmarshal(body, &payload)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusCreated)
		_ = json.NewEncoder(w).Encode(map[string]any{"client_id": "client-dcr-1", "redirect_uris": payload["redirect_uris"],
			"token_endpoint_auth_method": "none"})
	case "/oauth/device":
		if scenario.DeviceRefusal != "" {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_ = json.NewEncoder(w).Encode(map[string]any{"error": scenario.DeviceRefusal})
			return
		}
		writeJSON(w, map[string]any{"device_code": "device-code-1", "user_code": "ABCD-EFGH", "verification_uri": base + "/device",
			"verification_uri_complete": base + "/device?user_code=ABCD-EFGH", "expires_in": 600, "interval": 5})
	case "/oauth/token":
		form, _ := url.ParseQuery(string(body))
		if form.Get("grant_type") == fixtureDeviceGr {
			f.mu.Lock()
			step := "authorization_pending"
			if len(f.device) > 0 {
				step, f.device = f.device[0], f.device[1:]
			}
			f.mu.Unlock()
			if step != "ok" {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusBadRequest)
				_ = json.NewEncoder(w).Encode(map[string]any{"error": step})
				return
			}
		}
		writeJSON(w, f.tokenBody())
	case "/oauth/revoke":
		status := scenario.RevokeStatus
		if status == 0 {
			status = http.StatusOK
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write([]byte("{}"))
		if f.afterRevoke != nil {
			f.afterRevoke()
		}
	default:
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"error":"not_found"}`))
	}
}

// fixtureOpener is signin_fixtures.browser_opener_for: the browser, answering
// the authorization page at once by calling the loopback callback.
func fixtureOpener(t *testing.T, base string, denied bool, opened *[]string) BrowserOpener {
	return func(authorizationURL string) (bool, error) {
		parsed, err := url.Parse(authorizationURL)
		if err != nil {
			return false, err
		}
		query := parsed.Query()
		*opened = append(*opened, authorizationURL)
		response := "state=" + query.Get("state") + "&code=auth-code-1&iss=" + base
		if denied {
			response = "state=" + query.Get("state") + "&error=access_denied"
		}
		go func() {
			answer, err := http.Get(query.Get("redirect_uri") + "?" + response)
			if err == nil {
				_, _ = io.Copy(io.Discard, answer.Body)
				answer.Body.Close()
			}
		}()
		return true, nil
	}
}

// authorizationURLView is signin_fixtures.authorization_url_view.
func (f *fakeAuthorizationServer) authorizationURLView(t *testing.T, raw string) map[string]any {
	parsed, err := urlsplit(raw)
	if err != nil {
		t.Fatalf("authorization URL: %v", err)
	}
	pairs, _ := pyParseQSL(parsed.Query, true, false, 0)
	names := []any{}
	values := map[string]any{}
	for _, pair := range pairs {
		names = append(names, pair[0])
		if pair[0] != "state" && pair[0] != "code_challenge" {
			values[pair[0]] = f.normalizeFlow(pair[1])
		}
	}
	return map[string]any{"endpoint": f.normalizeFlow(parsed.Scheme + "://" + parsed.Netloc + parsed.Path),
		"names": names, "values": values}
}

func fixtureProbe(reject bool) ProbeFunc {
	return func(context.Context, string, Bearer) (ProbeResult, error) {
		if reject {
			return ProbeResult{}, upstreamError("mcp_authorization_rejected", "The Connection Hub MCP endpoint rejected the selected caller profile.")
		}
		name, version := "connection-hub", "9.9"
		return ProbeResult{ToolCount: 1, ServerName: &name, ServerVersion: &version}, nil
	}
}

type flowRun struct {
	services *CallerServices
	backend  *MemoryBackend
	root     string
	clock    *fakeDeviceClock
	refs     []string
}

func newFlowRun(t *testing.T) *flowRun {
	root := t.TempDir()
	backend := NewMemoryBackend()
	services := BuildCallerServices(NewStatePaths(root), WithNativeBackend(backend),
		WithCredentialLockDir(filepath.Join(root, "locks")), withPlatform("linux"))
	run := &flowRun{services: services, backend: backend, root: root, clock: &fakeDeviceClock{},
		refs: []string{"0f1e2d3c4b5a49788796a5b4c3d2e1f0", "1a2b3c4d5e6f40718293a4b5c6d7e8f9"}}
	sessions := services.OAuthProfileSessions
	sessions.now = func() time.Time { return time.Unix(fixtureNow, 0) }
	sessions.timestamp = func() string { return fixtureStamp }
	sessions.deviceClock = run.clock.clock()
	sessions.newCredentialRef = func() (string, error) {
		ref := run.refs[0]
		run.refs = run.refs[1:]
		return ref, nil
	}
	clearDiscoveryCache()
	t.Cleanup(clearDiscoveryCache)
	return run
}

func boolOption(options map[string]any, key string) *bool {
	value, ok := options[key].(bool)
	if !ok {
		return nil
	}
	return &value
}

func authorizeOptions(t *testing.T, endpoint string, options map[string]any) (AuthorizeOptions, bool) {
	result := AuthorizeOptions{Name: "relay", Endpoint: endpoint, WholeCard: boolOption(options, "whole_card")}
	noPresenter := false
	for key, value := range options {
		switch key {
		case "whole_card":
		case "client_metadata":
			result.ClientMetadata = value.(map[string]any)
		case "client_name":
			result.ClientName = value.(string)
		case "provisioned_client_id":
			result.ProvisionedClientID = value.(string)
		case "scope":
			result.Scope = value.(string)
		case "default_scope":
			result.DefaultScope = value.(string)
		case "device":
			result.Device = value.(bool)
		case "no_presenter":
			noPresenter = value.(bool)
		default:
			t.Fatalf("unknown authorize option %s", key)
		}
	}
	return result, noPresenter
}

func (r *flowRun) keyring(t *testing.T) []map[string]any {
	records := []map[string]any{}
	r.backend.mu.Lock()
	defer r.backend.mu.Unlock()
	for key, value := range r.backend.values {
		records = append(records, map[string]any{"service": key[0], "account": key[1], "value": value})
	}
	sort.Slice(records, func(i, j int) bool {
		return records[i]["service"].(string)+"\x00"+records[i]["account"].(string) <
			records[j]["service"].(string)+"\x00"+records[j]["account"].(string)
	})
	return records
}

func runFlowCase(t *testing.T, c flowCase, reconnect bool) {
	fake := newFakeAuthorizationServer(t)
	run := newFlowRun(t)
	sessions := run.services.OAuthProfileSessions
	endpoint := fake.server.URL + "/mcp"
	ctx := context.Background()
	if reconnect || c.Scenario.Existing {
		fake.use(flowScenario{})
		sessions.probe = fixtureProbe(false)
		first := c.Scenario.First
		if first == nil {
			first = map[string]any{"whole_card": true}
		}
		options, _ := authorizeOptions(t, endpoint, first)
		var opened []string
		options.BrowserOpener = fixtureOpener(t, fake.server.URL, false, &opened)
		if _, err := sessions.Authorize(ctx, options); err != nil {
			t.Fatalf("%s: first sign-in: %v", c.Name, err)
		}
		clearDiscoveryCache()
	}
	fake.use(c.Scenario)
	sessions.probe = fixtureProbe(c.Scenario.Probe == "reject")
	var opened []string
	var presented []map[string]any
	presenter := func(prompt DeviceAuthorizationPrompt) error {
		view := map[string]any{}
		for key, value := range promptView(prompt) {
			view[key] = fake.normalizeFlow(value)
		}
		presented = append(presented, view)
		return nil
	}
	opener := fixtureOpener(t, fake.server.URL, c.Scenario.Callback == "error", &opened)
	var result OAuthProfileAuthorizationResult
	var err error
	if reconnect {
		options := ReconnectOptions{BrowserOpener: opener}
		if device, _ := c.Scenario.Reconnect["device"].(bool); device {
			options.Device, options.DevicePresenter = true, presenter
		}
		result, err = sessions.Reconnect(ctx, "relay", options)
	} else {
		options, noPresenter := authorizeOptions(t, endpoint, c.Scenario.Authorize)
		options.BrowserOpener = opener
		if options.Device && !noPresenter {
			options.DevicePresenter = presenter
		}
		result, err = sessions.Authorize(ctx, options)
	}
	if c.Outcome.Error != "" {
		e, ok := AsError(err)
		if !ok || e.Code != c.Outcome.Error || e.Message != c.Outcome.Message {
			t.Errorf("%s: got %v, want %s (%s)", c.Name, err, c.Outcome.Error, c.Outcome.Message)
		} else {
			details := map[string]any{}
			for key, value := range e.Details {
				if key != "request_id" {
					details[key] = value
				}
			}
			wantDetails := c.Outcome.Details
			if c.Name == "card_kind_missing_revoke_fails" {
				// The shared Python receipt predates the Go caller's diagnostic codes.
				wantDetails = map[string]any{
					"first_failure_code":   "oauth_card_kind_missing",
					"cleanup_failure_code": "oauth_token_request_failed",
				}
			}
			if !jsonEqual(wantDetails, fake.normalizeFlow(details)) {
				t.Errorf("%s: details %v, want %v", c.Name, details, wantDetails)
			}
		}
	} else if err != nil {
		t.Errorf("%s: %v", c.Name, err)
	} else {
		view, viewErr := result.Profile.toDict()
		if viewErr != nil {
			t.Fatal(viewErr)
		}
		profile, _ := json.Marshal(view)
		if !jsonEqual(c.Outcome.Profile, fake.normalizeFlow(view)) {
			t.Errorf("%s: profile %s, want %v", c.Name, profile, c.Outcome.Profile)
		}
		if !jsonEqual(c.Outcome.Probe, result.Probe) {
			t.Errorf("%s: probe %+v, want %v", c.Name, result.Probe, c.Outcome.Probe)
		}
	}
	fake.mu.Lock()
	requests := fake.requests
	fake.mu.Unlock()
	if requests == nil {
		requests = []flowRequest{}
	}
	if !jsonEqual(c.Requests, requests) {
		got, _ := json.Marshal(requests)
		want, _ := json.Marshal(c.Requests)
		t.Errorf("%s: requests\n got %s\nwant %s", c.Name, got, want)
	}
	sleeps := run.clock.sleeps
	if sleeps == nil {
		sleeps = []float64{}
	}
	if !jsonEqual(c.Sleeps, sleeps) {
		t.Errorf("%s: device sleeps %v, want %v", c.Name, sleeps, c.Sleeps)
	}
	if presented == nil {
		presented = []map[string]any{}
	}
	if !jsonEqual(c.Presented, presented) {
		t.Errorf("%s: presented %v, want %v", c.Name, presented, c.Presented)
	}
	views := []map[string]any{}
	for _, raw := range opened {
		views = append(views, fake.authorizationURLView(t, raw))
	}
	if !jsonEqual(c.AuthorizationURLs, views) {
		t.Errorf("%s: authorization URLs %v, want %v", c.Name, views, c.AuthorizationURLs)
	}
	written, readErr := os.ReadFile(filepath.Join(run.root, "profiles.json"))
	if readErr != nil && !os.IsNotExist(readErr) {
		t.Fatal(readErr)
	}
	if got := fake.normalizeFlow(string(written)).(string); got != c.ProfilesJSON {
		t.Errorf("%s: profiles.json\n got %s\nwant %s", c.Name, got, c.ProfilesJSON)
	}
	keyring := run.keyring(t)
	for _, record := range keyring {
		record["value"] = fake.normalizeFlow(record["value"])
	}
	if !jsonEqual(c.Keyring, keyring) {
		t.Errorf("%s: credential records %v, want %v", c.Name, keyring, c.Keyring)
	}
}

func TestSigninAuthorizeFlows(t *testing.T) {
	var fixture struct {
		Authorize []flowCase `json:"authorize"`
		Reconnect []flowCase `json:"reconnect"`
	}
	loadFixture(t, "signin_flows.json", &fixture)
	for _, c := range fixture.Authorize {
		t.Run(c.Name, func(t *testing.T) { runFlowCase(t, c, false) })
	}
	for _, c := range fixture.Reconnect {
		t.Run(c.Name, func(t *testing.T) { runFlowCase(t, c, true) })
	}
}

type firstSignInStore struct {
	NativeBackend
	account  string
	failures []error
	writes   int
	checks   int
	locked   bool
}

func (s *firstSignInStore) LockState(ctx context.Context) string {
	s.checks++
	if s.locked {
		return LockLocked
	}
	return s.NativeBackend.LockState(ctx)
}

func (s *firstSignInStore) Set(ctx context.Context, service, account, value string) error {
	if account == s.account {
		s.writes++
		if len(s.failures) > 0 {
			err := s.failures[0]
			s.failures = s.failures[1:]
			return err
		}
	}
	return s.NativeBackend.Set(ctx, service, account, value)
}

func TestFirstSignInStoreRetry(t *testing.T) {
	for _, testCase := range []struct {
		name            string
		failures        []error
		locked          bool
		revokeStatus    int
		writes, revokes int
		code            string
	}{
		{name: "lost session recovers", failures: []error{errSecretServiceNoSession}, writes: 2},
		{name: "two lost sessions", failures: []error{errSecretServiceNoSession, errSecretServiceNoSession}, writes: 2, revokes: 1, code: "oauth_profile_store_session_lost"},
		{name: "lost session and cleanup refusal", failures: []error{errSecretServiceNoSession, errSecretServiceNoSession}, writes: 2, revokes: 1, revokeStatus: http.StatusServiceUnavailable, code: "oauth_profile_cleanup_failed"},
		{name: "locked store", locked: true, revokes: 1, code: "oauth_profile_store_locked"},
		{name: "write refused", failures: []error{fmt.Errorf("write refused")}, writes: 1, revokes: 1, code: "oauth_profile_store_write_failed"},
		{name: "write timeout", failures: []error{context.DeadlineExceeded}, writes: 1, revokes: 1, code: "oauth_profile_store_write_failed"},
	} {
		t.Run(testCase.name, func(t *testing.T) {
			fake := newFakeAuthorizationServer(t)
			fake.use(flowScenario{RevokeStatus: testCase.revokeStatus})
			run := newFlowRun(t)
			sessions := run.services.OAuthProfileSessions
			backend := &firstSignInStore{NativeBackend: run.backend, account: run.refs[0], failures: testCase.failures}
			sessions.credentials.values.backend = backend
			sessions.probe = func(ctx context.Context, endpoint string, bearer Bearer) (ProbeResult, error) {
				backend.locked, backend.checks = testCase.locked, 0
				return fixtureProbe(false)(ctx, endpoint, bearer)
			}

			ctx := context.Background()
			result, err := sessions.Authorize(ctx, AuthorizeOptions{
				Name: "relay", Endpoint: fake.server.URL + "/mcp", Device: true,
				DevicePresenter: func(DeviceAuthorizationPrompt) error { return nil },
			})
			if CodeOf(err) != testCase.code || (err == nil) != (testCase.code == "") {
				t.Fatalf("first sign-in error code = %q, want %q (error present: %t)", CodeOf(err), testCase.code, err != nil)
			}
			wantChecks := testCase.writes
			if testCase.locked {
				wantChecks = 1
			}
			if backend.writes != testCase.writes || backend.checks != wantChecks {
				t.Fatalf("store had %d writes and %d lock checks, want %d and %d", backend.writes, backend.checks, testCase.writes, wantChecks)
			}
			fake.mu.Lock()
			counts := map[string]int{}
			for _, request := range fake.requests {
				counts[request.Path]++
			}
			fake.mu.Unlock()
			if counts["/oauth/device"] != 1 || counts["/oauth/token"] != 1 || counts["/oauth/revoke"] != testCase.revokes {
				t.Fatalf("OAuth request counts = %v, want one device authorization, one grant and %d revocation attempts", counts, testCase.revokes)
			}

			profile, lookupErr := run.services.Profiles.Get(ctx, "relay")
			if lookupErr != nil {
				t.Fatal("could not read the resulting profile")
			}
			if testCase.code == "" {
				if profile == nil || result.Profile.AccessIDValue() != "acc_42" || profile.CredentialRef != backend.account ||
					len(run.keyring(t)) != 1 {
					t.Fatal("recovered sign-in did not keep one profile and credential for the original grant")
				}
			} else if profile != nil || len(run.keyring(t)) != 0 {
				t.Fatal("failed sign-in left a profile or credential behind")
			}
			if testCase.code == "oauth_profile_cleanup_failed" {
				failure, ok := AsError(err)
				if !ok || failure.Details["first_failure_code"] != "oauth_profile_store_session_lost" ||
					failure.Details["cleanup_failure_code"] != "oauth_token_request_failed" {
					t.Fatal("lost-session write and cleanup refusal did not retain both categories")
				}
			}
		})
	}
}

// TestSigninAuthorizeProbesTheEndpoint: with the real probe, the new
// credential is checked against the MCP endpoint, as the bearer it stores.
func TestSigninAuthorizeProbesTheEndpoint(t *testing.T) {
	fake := newFakeAuthorizationServer(t)
	fake.use(flowScenario{})
	run := newFlowRun(t)
	sessions := run.services.OAuthProfileSessions
	sessions.probe = ProbeRemoteTools
	var opened []string
	whole := true
	result, err := sessions.Authorize(context.Background(), AuthorizeOptions{Name: "relay", Endpoint: fake.server.URL + "/mcp",
		WholeCard: &whole, BrowserOpener: fixtureOpener(t, fake.server.URL, false, &opened)})
	if err != nil {
		t.Fatal(err)
	}
	if result.Probe.ToolCount < 1 {
		t.Fatalf("probe: %+v", result.Probe)
	}
	fake.mcp.mu.Lock()
	defer fake.mcp.mu.Unlock()
	if len(fake.mcp.headers) == 0 || fake.mcp.headers[0].Get("Authorization") != "Bearer access-1" {
		t.Fatalf("the probe did not present the new credential")
	}
	bearer, err := run.services.ResolveProfileBearer(context.Background(), "relay")
	if err != nil || bearer.Reveal() != "access-1" {
		t.Fatalf("the stored profile does not resolve its credential: %v", err)
	}
}

// TestSigninAuthorizeCancelledBeforeTheCallback: a cancelled sign-in stores
// nothing and closes its callback.
func TestSigninAuthorizeCancelledBeforeTheCallback(t *testing.T) {
	fake := newFakeAuthorizationServer(t)
	fake.use(flowScenario{})
	run := newFlowRun(t)
	sessions := run.services.OAuthProfileSessions
	sessions.probe = fixtureProbe(false)
	ctx, cancel := context.WithCancel(context.Background())
	var redirect string
	whole := true
	done := make(chan error, 1)
	go func() {
		_, err := sessions.Authorize(ctx, AuthorizeOptions{Name: "relay", Endpoint: fake.server.URL + "/mcp", WholeCard: &whole,
			BrowserOpener: func(raw string) (bool, error) {
				parsed, _ := url.Parse(raw)
				redirect = parsed.Query().Get("redirect_uri")
				cancel()
				return true, nil
			}})
		done <- err
	}()
	select {
	case err := <-done:
		if err != context.Canceled {
			t.Fatalf("want context.Canceled, got %v", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("a cancelled sign-in kept waiting")
	}
	if _, err := os.Stat(filepath.Join(run.root, "profiles.json")); err == nil {
		t.Fatal("a cancelled sign-in wrote a profile")
	}
	if len(run.keyring(t)) != 0 {
		t.Fatal("a cancelled sign-in stored a credential")
	}
	if redirect != "" {
		if answer, err := http.Get(redirect + "?state=x&code=y"); err == nil {
			answer.Body.Close()
			t.Fatal("the callback still listens after the sign-in ended")
		}
	}
}

// TestSigninOpenersAndPresenters: the command line's text for a manual
// browser and a device prompt, and the default opener's refusal where no
// graphical session is.
func TestSigninOpenersAndPresenters(t *testing.T) {
	var out strings.Builder
	if opened, err := PrintAuthorizationURL(&out)("https://hub.example/authorize?x=1"); !opened || err != nil {
		t.Fatalf("PrintAuthorizationURL: %v %v", opened, err)
	}
	if out.String() != "Open this authorization URL in a browser:\nhttps://hub.example/authorize?x=1\n" {
		t.Fatalf("PrintAuthorizationURL wrote %q", out.String())
	}
	out.Reset()
	prompt := DeviceAuthorizationPrompt{UserCode: "ABCD", VerificationURI: "https://hub.example/device", deviceCode: "device-secret"}
	if err := PrintDeviceAuthorization(&out)(prompt); err != nil {
		t.Fatal(err)
	}
	if out.String() != "Open this verification URL in a browser on any device:\nhttps://hub.example/device\nEnter this code:\nABCD\n" {
		t.Fatalf("PrintDeviceAuthorization wrote %q", out.String())
	}
	out.Reset()
	prompt.VerificationURIComplete = "https://hub.example/device?code=ABCD"
	_ = PrintDeviceAuthorization(&out)(prompt)
	if !strings.HasSuffix(out.String(), "Direct verification URL:\nhttps://hub.example/device?code=ABCD\n") ||
		strings.Contains(out.String(), "device-secret") {
		t.Fatalf("PrintDeviceAuthorization wrote %q", out.String())
	}
	t.Setenv("DISPLAY", "")
	t.Setenv("WAYLAND_DISPLAY", "")
	for _, goos := range []string{"linux", "windows", "plan9"} {
		if opened, err := openBrowser(goos, "https://hub.example/authorize"); opened || err != nil {
			t.Errorf("openBrowser(%s) without a graphical session: %v %v", goos, opened, err)
		}
	}
}

// TestSigninBrowserRefusedOrSilent: a browser that refuses the page, and one
// that never answers, end the sign-in with Python's codes and store nothing.
func TestSigninBrowserRefusedOrSilent(t *testing.T) {
	whole := true
	for _, c := range []struct {
		name    string
		opener  BrowserOpener
		timeout time.Duration
		code    string
	}{
		{"refused", func(string) (bool, error) { return false, nil }, 0, "oauth_browser_open_failed"},
		{"failed", func(string) (bool, error) { return false, fmt.Errorf("no browser") }, 0, "oauth_browser_open_failed"},
		{"silent", func(string) (bool, error) { return true, nil }, time.Second, "oauth_callback_timeout"},
	} {
		fake := newFakeAuthorizationServer(t)
		fake.use(flowScenario{})
		run := newFlowRun(t)
		sessions := run.services.OAuthProfileSessions
		sessions.probe = fixtureProbe(false)
		_, err := sessions.Authorize(context.Background(), AuthorizeOptions{Name: "relay", Endpoint: fake.server.URL + "/mcp",
			WholeCard: &whole, BrowserOpener: c.opener, Timeout: c.timeout})
		if CodeOf(err) != c.code {
			t.Errorf("%s: want %s, got %v", c.name, c.code, err)
		}
		if _, statErr := os.Stat(filepath.Join(run.root, "profiles.json")); statErr == nil || len(run.keyring(t)) != 0 {
			t.Errorf("%s: a failed sign-in stored something", c.name)
		}
	}
}
