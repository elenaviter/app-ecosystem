// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// The profile operations the client calls, replayed against
// testdata/profile_operations.json (conformance/profile_fixtures.py): the same
// state before, the same outcome, the same requests to the authorization
// server, and the same state after, byte for byte.

type stateView struct {
	ProfilesJSON      string           `json:"profiles_json"`
	InstallationsJSON string           `json:"installations_json"`
	Keyring           []map[string]any `json:"keyring"`
}

type operationCase struct {
	Name     string `json:"name"`
	Scenario struct {
		Op           []any  `json:"op"`
		Probe        string `json:"probe"`
		RevokeStatus int    `json:"revoke_status"`
		NoOAuth      bool   `json:"no_oauth"`
	} `json:"scenario"`
	Before   stateView      `json:"before"`
	After    stateView      `json:"after"`
	Expected map[string]any `json:"expected"`
	Outcome  struct {
		Value   any    `json:"value"`
		Error   string `json:"error"`
		Message string `json:"message"`
	} `json:"outcome"`
	Requests []flowRequest `json:"requests"`
}

// requestIDRE masks a refused request's random id, as the fixture does.
var requestIDRE = regexp.MustCompile(`request_id [0-9a-f]+`)

func toServer(fake *fakeAuthorizationServer, value string) string {
	return strings.ReplaceAll(value, fixtureBase, fake.server.URL)
}

// writeState puts a fixture's state into the run's state root and backend,
// with the fixture's server address replaced by the fake server's.
func writeState(t *testing.T, run *flowRun, fake *fakeAuthorizationServer, state stateView) {
	t.Helper()
	for name, text := range map[string]string{"profiles.json": state.ProfilesJSON, "client-installations.json": state.InstallationsJSON} {
		if text == "" {
			continue
		}
		if err := os.WriteFile(filepath.Join(run.root, name), []byte(toServer(fake, text)), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for _, record := range state.Keyring {
		if err := run.backend.Set(context.Background(), record["service"].(string), record["account"].(string),
			toServer(fake, record["value"].(string))); err != nil {
			t.Fatal(err)
		}
	}
}

func readState(t *testing.T, run *flowRun, fake *fakeAuthorizationServer) stateView {
	t.Helper()
	read := func(name string) string {
		data, err := os.ReadFile(filepath.Join(run.root, name))
		if err != nil && !os.IsNotExist(err) {
			t.Fatal(err)
		}
		return fake.normalizeFlow(string(data)).(string)
	}
	keyring := run.keyring(t)
	for _, record := range keyring {
		record["value"] = fake.normalizeFlow(record["value"])
	}
	return stateView{ProfilesJSON: read("profiles.json"), InstallationsJSON: read("client-installations.json"), Keyring: keyring}
}

func removalView(t *testing.T, removal ProfileRemoval) map[string]any {
	t.Helper()
	profile, err := removal.Profile.toDict()
	if err != nil {
		t.Fatal(err)
	}
	return map[string]any{"profile": profile, "dangling_installations": removal.DanglingInstallations}
}

func runOperationCase(t *testing.T, c operationCase) {
	fake := newFakeAuthorizationServer(t)
	run := newFlowRun(t)
	writeState(t, run, fake, c.Before)
	fake.use(flowScenario{RevokeStatus: c.Scenario.RevokeStatus, Probe: c.Scenario.Probe})
	services := run.services
	sessions := services.OAuthProfileSessions
	sessions.probe = fixtureProbe(c.Scenario.Probe == "reject")
	services.probe = fixtureProbe(c.Scenario.Probe == "reject")
	if c.Scenario.NoOAuth {
		services.OAuthProfileSessions = nil
	}
	clearDiscoveryCache()
	ctx := context.Background()
	op, name := c.Scenario.Op[0].(string), c.Scenario.Op[1].(string)
	var value any
	var err error
	switch op {
	case "probe":
		var result ProbeResult
		if result, err = services.ProbeProfile(ctx, name); err == nil {
			value = result
		}
	case "disconnect":
		var removal ProfileRemoval
		if removal, err = services.Disconnect(ctx, name, DisconnectOptions{Force: c.Scenario.Op[2].(bool)}); err == nil {
			value = removalView(t, removal)
		}
	case "retire_revoked":
		var removal ProfileRemoval
		if removal, err = services.RetireRevoked(ctx, name, c.Scenario.Op[2].(string)); err == nil {
			value = removalView(t, removal)
		}
	case "credential_present":
		var profile CallerProfile
		if profile, err = services.Profiles.Require(ctx, name); err == nil {
			value, err = sessions.CredentialPresentBounded(ctx, profile)
		}
	case "revoke_and_retire":
		raw, _ := json.Marshal(c.Expected)
		decoded, _ := decodeJSON([]byte(toServer(fake, string(raw))))
		read, parseErr := profileFromDict(decoded.(map[string]any))
		if parseErr != nil {
			t.Fatal(parseErr)
		}
		var removed CallerProfile
		if removed, err = sessions.revokeAndRetire(ctx, read); err == nil {
			value, _ = removed.toDict()
		}
	case "remove_matching":
		raw, _ := json.Marshal(c.Expected)
		decoded, _ := decodeJSON([]byte(toServer(fake, string(raw))))
		expected, parseErr := profileFromDict(decoded.(map[string]any))
		if parseErr != nil {
			t.Fatal(parseErr)
		}
		var removed CallerProfile
		if removed, err = services.Profiles.RemoveMatching(ctx, expected); err == nil {
			value, _ = removed.toDict()
		}
	default:
		t.Fatalf("unknown operation %s", op)
	}
	if c.Outcome.Error != "" {
		e, ok := AsError(err)
		if !ok || e.Code != c.Outcome.Error ||
			// the fixture masks its state folder
			requestIDRE.ReplaceAllString(fake.normalizeFlow(strings.ReplaceAll(e.Message, run.root, "<state>")).(string), "request_id <id>") != c.Outcome.Message {
			t.Errorf("%s: got %v, want %s (%s)", c.Name, err, c.Outcome.Error, c.Outcome.Message)
		}
	} else if err != nil {
		t.Errorf("%s: %s %v", c.Name, CodeOf(err), err)
	} else if raw, _ := json.Marshal(value); !jsonEqual(c.Outcome.Value, fake.normalizeFlow(decodeAny(raw))) {
		t.Errorf("%s: value %s, want %v", c.Name, raw, c.Outcome.Value)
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
	after := readState(t, run, fake)
	if after.ProfilesJSON != c.After.ProfilesJSON {
		t.Errorf("%s: profiles.json\n got %s\nwant %s", c.Name, after.ProfilesJSON, c.After.ProfilesJSON)
	}
	if after.InstallationsJSON != c.After.InstallationsJSON {
		t.Errorf("%s: client-installations.json\n got %s\nwant %s", c.Name, after.InstallationsJSON, c.After.InstallationsJSON)
	}
	if !jsonEqual(c.After.Keyring, after.Keyring) {
		t.Errorf("%s: credential records %v, want %v", c.Name, after.Keyring, c.After.Keyring)
	}
}

func decodeAny(raw []byte) any {
	var value any
	_ = json.Unmarshal(raw, &value)
	return value
}

type profileOperationsFixture struct {
	Operations    []operationCase `json:"operations"`
	Installations struct {
		Schema         string `json:"schema"`
		InstallationID string `json:"installation_id"`
		Timestamp      string `json:"timestamp"`
		Reads          []struct {
			Name       string         `json:"name"`
			Records    map[string]any `json:"records"`
			Document   string         `json:"document"`
			GoRefuses  bool           `json:"go_refuses"`
			List       storeOutcome   `json:"list"`
			ForProfile storeOutcome   `json:"for_profile"`
			Get        storeOutcome   `json:"get"`
		} `json:"reads"`
		Steps []struct {
			Step    string       `json:"step"`
			Outcome storeOutcome `json:"outcome"`
			File    string       `json:"file"`
		} `json:"steps"`
		Creates []struct {
			Name    string       `json:"name"`
			Outcome storeOutcome `json:"outcome"`
		} `json:"creates"`
	} `json:"installations"`
}

type storeOutcome struct {
	Value   any    `json:"value"`
	Error   string `json:"error"`
	Message string `json:"message"`
}

func TestConformanceProfileOperations(t *testing.T) {
	var fixture profileOperationsFixture
	loadFixture(t, "profile_operations.json", &fixture)
	if len(fixture.Operations) == 0 {
		t.Fatal("no operation cases")
	}
	for _, c := range fixture.Operations {
		t.Run(c.Name, func(t *testing.T) { runOperationCase(t, c) })
	}
}

func installationView(value any) any {
	switch typed := value.(type) {
	case []ManagedInstallation:
		views := []any{}
		for _, installation := range typed {
			views = append(views, installation.toDict())
		}
		return views
	case *ManagedInstallation:
		if typed == nil {
			return nil
		}
		return typed.toDict()
	case ManagedInstallation:
		return typed.toDict()
	}
	return value
}

func checkStoreOutcome(t *testing.T, label string, want storeOutcome, got any, err error) {
	t.Helper()
	if want.Error != "" {
		e, ok := AsError(err)
		if !ok || e.Code != want.Error || e.Message != want.Message {
			t.Errorf("%s: got %v, want %s (%s)", label, err, want.Error, want.Message)
		}
		return
	}
	if err != nil {
		t.Errorf("%s: %s %v", label, CodeOf(err), err)
		return
	}
	if view := installationView(got); !jsonEqual(want.Value, view) {
		raw, _ := json.Marshal(view)
		t.Errorf("%s: got %s, want %v", label, raw, want.Value)
	}
}

func TestConformanceInstallationStore(t *testing.T) {
	var fixture profileOperationsFixture
	loadFixture(t, "profile_operations.json", &fixture)
	cases := fixture.Installations
	ctx := context.Background()
	for _, read := range cases.Reads {
		path := filepath.Join(t.TempDir(), "client-installations.json")
		// The exact text Python read: re-encoding the records here would turn
		// 1.0 into 1 and hide the float cases.
		document := []byte(read.Document)
		if read.Document == "" {
			document, _ = json.Marshal(map[string]any{"schema": cases.Schema, "installations": read.Records})
		}
		if err := os.WriteFile(path, document, 0o600); err != nil {
			t.Fatal(err)
		}
		store := NewInstallationStore(path)
		var key string
		for key = range read.Records {
		}
		client, server, _ := strings.Cut(key, ":")
		list, listErr := store.List(ctx)
		forProfile, forProfileErr := store.ForProfile(ctx, "relay")
		got, getErr := store.Get(ctx, client, server)
		if read.GoRefuses {
			// Documented difference (README, "Other differences"): Python reads
			// these with its own str; Go refuses the record.
			for label, err := range map[string]error{"list": listErr, "for_profile": forProfileErr, "get": getErr} {
				if CodeOf(err) != "invalid_installation_record" {
					t.Errorf("%s %s: got %v, want invalid_installation_record (Python read %v)", read.Name, label, err, read.List.Value)
				}
			}
			continue
		}
		checkStoreOutcome(t, read.Name+" list", read.List, list, listErr)
		checkStoreOutcome(t, read.Name+" for_profile", read.ForProfile, forProfile, forProfileErr)
		checkStoreOutcome(t, read.Name+" get", read.Get, got, getErr)
	}

	bridge := func(client, profile, server string) ManagedInstallation {
		installation, err := NewBridgeInstallation(client, profile, server,
			HelperLaunch{Command: "/usr/local/bin/connection-hub", PrefixArgs: []string{"--state", "/tmp/x"}},
			cases.InstallationID, cases.Timestamp)
		if err != nil {
			t.Fatal(err)
		}
		return installation
	}
	oauthID := strings.ReplaceAll(cases.InstallationID, "3", "4")
	oauthEntry := func(client string) (ManagedInstallation, error) {
		return NewOAuthInstallation(client, "https://hub.example/mcp", "hub", oauthID, cases.Timestamp)
	}
	path := filepath.Join(t.TempDir(), "state", "client-installations.json")
	store := NewInstallationStore(path)
	steps := map[string]func() (any, error){
		"add codex relay":          func() (any, error) { return nil, store.Add(ctx, bridge("codex", "relay", "connection-hub")) },
		"add claude-code relay":    func() (any, error) { return nil, store.Add(ctx, bridge("claude-code", "relay", "connection-hub")) },
		"add codex relay again":    func() (any, error) { return nil, store.Add(ctx, bridge("codex", "relay", "connection-hub")) },
		"add openclaw other":       func() (any, error) { return nil, store.Add(ctx, bridge("openclaw", "other", "other-hub")) },
		"list":                     func() (any, error) { return store.List(ctx) },
		"for_profile relay":        func() (any, error) { return store.ForProfile(ctx, "relay") },
		"get codex nothing":        func() (any, error) { return store.Get(ctx, "codex", "nothing") },
		"get codex connection-hub": func() (any, error) { return store.Get(ctx, "codex", "connection-hub") },
		"add hermes oauth": func() (any, error) {
			entry, err := oauthEntry("hermes")
			if err != nil {
				return nil, err
			}
			return nil, store.Add(ctx, entry)
		},
		"remove codex connection-hub":       func() (any, error) { return store.Remove(ctx, "codex", "connection-hub") },
		"remove codex connection-hub again": func() (any, error) { return store.Remove(ctx, "codex", "connection-hub") },
	}
	for _, step := range cases.Steps {
		call, ok := steps[step.Step]
		if !ok {
			t.Fatalf("unknown step %q", step.Step)
		}
		got, err := call()
		checkStoreOutcome(t, step.Step, step.Outcome, got, err)
		written, readErr := os.ReadFile(path)
		if readErr != nil && !os.IsNotExist(readErr) {
			t.Fatal(readErr)
		}
		if string(written) != step.File {
			t.Errorf("%s: file\n got %s\nwant %s", step.Step, written, step.File)
		}
	}

	creates := map[string]func() (ManagedInstallation, error){
		"bridge": func() (ManagedInstallation, error) {
			return NewBridgeInstallation("codex", " relay ", "connection-hub",
				HelperLaunch{Command: "/usr/local/bin/connection-hub", PrefixArgs: []string{"--state", "/tmp/x"}},
				cases.InstallationID, cases.Timestamp)
		},
		"bridge_unsupported_client": func() (ManagedInstallation, error) {
			return NewBridgeInstallation("vim", "relay", "connection-hub", HelperLaunch{Command: "c"}, cases.InstallationID, cases.Timestamp)
		},
		"bridge_bad_profile": func() (ManagedInstallation, error) {
			return NewBridgeInstallation("codex", "../x", "connection-hub", HelperLaunch{Command: "c"}, cases.InstallationID, cases.Timestamp)
		},
		"bridge_bad_server_name": func() (ManagedInstallation, error) {
			return NewBridgeInstallation("codex", "relay", "a b", HelperLaunch{Command: "c"}, cases.InstallationID, cases.Timestamp)
		},
		"bridge_bad_marker": func() (ManagedInstallation, error) {
			return NewBridgeInstallation("codex", "relay", "hub", HelperLaunch{Command: "c"}, "nope", cases.Timestamp)
		},
		"oauth": func() (ManagedInstallation, error) { return oauthEntry("openclaw") },
		"oauth_bad_endpoint": func() (ManagedInstallation, error) {
			return NewOAuthInstallation("codex", "http://hub.example/mcp", "hub", cases.InstallationID, cases.Timestamp)
		},
	}
	for _, create := range cases.Creates {
		call, ok := creates[create.Name]
		if !ok {
			t.Fatalf("unknown create %q", create.Name)
		}
		got, err := call()
		checkStoreOutcome(t, "create "+create.Name, create.Outcome, got, err)
	}
}
