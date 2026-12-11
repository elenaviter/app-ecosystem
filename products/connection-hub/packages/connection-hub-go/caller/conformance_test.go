// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

// These tests read ../testdata, written by ../conformance/generate.py from the
// Python caller itself. A failure here is a difference from the Python caller.

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"testing"
	"time"
)

func loadFixture(t *testing.T, name string, target any) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "testdata", name))
	if err != nil {
		t.Fatalf("read fixture %s: %v (regenerate with conformance/generate.py)", name, err)
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if err := decoder.Decode(target); err != nil {
		t.Fatalf("decode fixture %s: %v", name, err)
	}
}

// outcomeCase is the {"value": ...} or {"error": code} shape of a case.
type outcomeCase struct {
	Value any    `json:"value"`
	Error string `json:"error"`
}

func checkOutcome(t *testing.T, label string, want outcomeCase, got any, err error) {
	t.Helper()
	if want.Error != "" {
		if err == nil {
			t.Errorf("%s: want error %s, got value %#v", label, want.Error, got)
			return
		}
		if code := CodeOf(err); code != want.Error {
			t.Errorf("%s: want error %s, got %s (%v)", label, want.Error, code, err)
		}
		return
	}
	if err != nil {
		t.Errorf("%s: want value %#v, got error %s (%v)", label, want.Value, CodeOf(err), err)
		return
	}
	if !jsonEqual(want.Value, got) {
		t.Errorf("%s: want %#v, got %#v", label, want.Value, got)
	}
}

func jsonEqual(left, right any) bool {
	a, errA := json.Marshal(left)
	b, errB := json.Marshal(right)
	if errA != nil || errB != nil {
		return false
	}
	var x, y any
	_ = json.Unmarshal(a, &x)
	_ = json.Unmarshal(b, &y)
	return reflect.DeepEqual(x, y)
}

func TestConformanceScalars(t *testing.T) {
	var fixture struct {
		NormalizeBearer []struct {
			Input string `json:"input"`
			outcomeCase
		} `json:"normalize_bearer"`
		ValidateName []struct {
			Input string `json:"input"`
			outcomeCase
		} `json:"validate_name"`
		ValidateEndpoint []struct {
			Input string `json:"input"`
			outcomeCase
		} `json:"validate_endpoint"`
		ValidateAccessID []struct {
			Input string `json:"input"`
			outcomeCase
		} `json:"validate_access_id"`
		URLSplit []struct {
			URL         string  `json:"url"`
			Error       string  `json:"error"`
			Scheme      string  `json:"scheme"`
			Netloc      string  `json:"netloc"`
			Path        string  `json:"path"`
			Query       string  `json:"query"`
			Fragment    string  `json:"fragment"`
			Hostname    *string `json:"hostname"`
			Port        *int    `json:"port"`
			PortError   bool    `json:"port_error"`
			HasUserinfo bool    `json:"has_userinfo"`
		} `json:"urlsplit"`
	}
	loadFixture(t, "scalars.json", &fixture)
	for _, c := range fixture.NormalizeBearer {
		got, err := NormalizeBearer(c.Input)
		checkOutcome(t, fmt.Sprintf("normalize_bearer(%.40q)", c.Input), c.outcomeCase, got, err)
	}
	for _, c := range fixture.ValidateName {
		got, err := ValidateName(c.Input)
		checkOutcome(t, fmt.Sprintf("validate_name(%q)", c.Input), c.outcomeCase, got, err)
	}
	for _, c := range fixture.ValidateEndpoint {
		got, err := ValidateEndpoint(c.Input)
		checkOutcome(t, fmt.Sprintf("validate_endpoint(%q)", c.Input), c.outcomeCase, got, err)
	}
	for _, c := range fixture.ValidateAccessID {
		got, err := ValidateAccessID(c.Input)
		checkOutcome(t, fmt.Sprintf("validate_access_id(%.40q)", c.Input), c.outcomeCase, got, err)
	}
	for _, c := range fixture.URLSplit {
		parsed, err := urlsplit(c.URL)
		if c.Error != "" {
			if err == nil {
				t.Errorf("urlsplit(%q): want ValueError, got %#v", c.URL, parsed)
			}
			continue
		}
		if err != nil {
			t.Errorf("urlsplit(%q): unexpected error %v", c.URL, err)
			continue
		}
		got := []string{parsed.Scheme, parsed.Netloc, parsed.Path, parsed.Query, parsed.Fragment}
		want := []string{c.Scheme, c.Netloc, c.Path, c.Query, c.Fragment}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("urlsplit(%q): want %q, got %q", c.URL, want, got)
		}
		hostname := ""
		if c.Hostname != nil {
			hostname = *c.Hostname
		}
		if parsed.Hostname() != hostname {
			t.Errorf("urlsplit(%q).hostname: want %q, got %q", c.URL, hostname, parsed.Hostname())
		}
		if portErr := parsed.CheckPort(); (portErr != nil) != c.PortError {
			t.Errorf("urlsplit(%q).port: want error=%v, got %v", c.URL, c.PortError, portErr)
		}
		if parsed.HasUserinfo() != c.HasUserinfo {
			t.Errorf("urlsplit(%q).username: want present=%v", c.URL, c.HasUserinfo)
		}
	}
}

type pathCase struct {
	Platform string            `json:"platform"`
	Env      map[string]string `json:"env"`
	Expected map[string]string `json:"expected"`
}

func setPathEnv(t *testing.T, env map[string]string) {
	t.Helper()
	for _, name := range []string{"HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "LOCALAPPDATA", StateDirectoryEnv} {
		t.Setenv(name, "") // restored after the test
		if value, ok := env[name]; ok {
			os.Setenv(name, value)
		} else {
			os.Unsetenv(name)
		}
	}
}

func checkPathCase(t *testing.T, goos string, c pathCase) {
	t.Helper()
	setPathEnv(t, c.Env)
	paths := defaultStatePathsFor(goos)
	got := map[string]string{
		"root": paths.Root, "profiles": paths.Profiles(), "installations": paths.Installations(),
		"host": paths.Host(), "oauth_sessions": paths.OAuthSessions(), "credential_locks": defaultCredentialLockDirFor(goos),
	}
	if !reflect.DeepEqual(got, c.Expected) {
		t.Errorf("%s, env %v: want %v, got %v", goos, c.Env, c.Expected, got)
	}
}

// TestConformancePaths runs the cases generated for this platform through the
// public functions.
func TestConformancePaths(t *testing.T) {
	var fixture []pathCase
	loadFixture(t, "paths.json", &fixture)
	ran := 0
	for _, c := range fixture {
		if c.Platform != runtime.GOOS {
			continue
		}
		ran++
		setPathEnv(t, c.Env)
		paths := DefaultStatePaths()
		got := map[string]string{
			"root": paths.Root, "profiles": paths.Profiles(), "installations": paths.Installations(),
			"host": paths.Host(), "oauth_sessions": paths.OAuthSessions(), "credential_locks": DefaultCredentialLockDir(),
		}
		if !reflect.DeepEqual(got, c.Expected) {
			t.Errorf("env %v: want %v, got %v", c.Env, c.Expected, got)
		}
	}
	if ran == 0 {
		t.Skipf("paths.json has no cases for %s (generated platforms: linux, darwin)", runtime.GOOS)
	}
}

// TestConformancePathsEveryPOSIXPlatform runs every platform's cases through
// the per-platform selection, so a Linux run also checks the macOS rules.
// Both use "/" paths, so it runs on any POSIX host.
func TestConformancePathsEveryPOSIXPlatform(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the generated cases are POSIX paths")
	}
	var fixture []pathCase
	loadFixture(t, "paths.json", &fixture)
	for _, c := range fixture {
		checkPathCase(t, c.Platform, c)
	}
}

func TestConformanceProfileRecords(t *testing.T) {
	var fixture struct {
		Records []struct {
			Record map[string]any `json:"record"`
			Value  map[string]any `json:"value"`
			Error  string         `json:"error"`
		} `json:"records"`
		Store struct {
			Steps []struct {
				Op     string         `json:"op"`
				Record map[string]any `json:"record"`
				Name   string         `json:"name"`
			} `json:"steps"`
			Bytes string `json:"bytes"`
		} `json:"store"`
	}
	loadFixture(t, "profiles.json", &fixture)
	for index, c := range fixture.Records {
		profile, err := profileFromDict(c.Record)
		var got map[string]any
		if err == nil {
			got, err = profile.toDict()
		}
		checkOutcome(t, fmt.Sprintf("record %d", index), outcomeCase{Value: c.Value, Error: c.Error}, got, err)
	}

	ctx := context.Background()
	store := NewProfileStore(filepath.Join(t.TempDir(), "profiles.json"))
	for _, step := range fixture.Store.Steps {
		var err error
		switch step.Op {
		case "add", "update":
			var profile CallerProfile
			profile, err = profileFromDict(step.Record)
			if err == nil && step.Op == "add" {
				err = store.Add(ctx, profile)
			} else if err == nil {
				err = store.Update(ctx, profile)
			}
		case "remove":
			_, err = store.Remove(ctx, step.Name)
		}
		if err != nil {
			t.Fatalf("store step %s: %v", step.Op, err)
		}
	}
	written, err := os.ReadFile(store.Path())
	if err != nil {
		t.Fatal(err)
	}
	if string(written) != fixture.Store.Bytes {
		t.Errorf("profiles.json bytes differ from the Python caller's\nwant:\n%s\ngot:\n%s", fixture.Store.Bytes, written)
	}
	// The Python caller's file reads back as the same profiles.
	pythonStore := NewProfileStore(filepath.Join(t.TempDir(), "profiles.json"))
	if err := os.WriteFile(pythonStore.Path(), []byte(fixture.Store.Bytes), 0o600); err != nil {
		t.Fatal(err)
	}
	profiles, err := pythonStore.List(ctx)
	if err != nil || len(profiles) != 3 {
		t.Fatalf("list of the Python file: %v, %d profiles", err, len(profiles))
	}
}

func TestConformanceTokens(t *testing.T) {
	var fixture struct {
		FromSecretJSON []struct {
			Input     string `json:"input"`
			Value     string `json:"value"`
			Error     string `json:"error"`
			ExpiresAt int64  `json:"expires_at"`
		} `json:"from_secret_json"`
		FromMapping []struct {
			Input        map[string]any `json:"input"`
			DefaultScope string         `json:"default_scope"`
			Previous     string         `json:"previous"`
			Value        string         `json:"value"`
			Error        string         `json:"error"`
		} `json:"from_mapping"`
	}
	loadFixture(t, "tokens.json", &fixture)
	for index, c := range fixture.FromSecretJSON {
		token, err := OAuthTokenSetFromSecretJSON(c.Input)
		var got string
		if err == nil {
			got, err = token.ToSecretJSON()
		}
		var want any
		if c.Error == "" {
			want = c.Value
		}
		checkOutcome(t, fmt.Sprintf("from_secret_json %d", index), outcomeCase{Value: want, Error: c.Error}, got, err)
		if err == nil && token.ExpiresAt != c.ExpiresAt {
			t.Errorf("from_secret_json %d: expires_at want %d, got %d", index, c.ExpiresAt, token.ExpiresAt)
		}
	}
	for index, c := range fixture.FromMapping {
		token, err := OAuthTokenSetFromMapping(c.Input, c.DefaultScope, c.Previous, 1_800_000_000)
		var got string
		if err == nil {
			got, err = token.ToSecretJSON()
		}
		var want any
		if c.Error == "" {
			want = c.Value
		}
		checkOutcome(t, fmt.Sprintf("from_mapping %d", index), outcomeCase{Value: want, Error: c.Error}, got, err)
	}
}

// TestConformanceKeyring: what the Python stores wrote through a fake keyring
// the Go stores read, and what the Go stores write is the same record.
func TestConformanceKeyring(t *testing.T) {
	var fixture struct {
		Records []struct {
			Service string `json:"service"`
			Account string `json:"account"`
			Value   string `json:"value"`
		} `json:"records"`
		StaticGet string `json:"static_get"`
		OAuthGet  string `json:"oauth_get"`
	}
	loadFixture(t, "keyring.json", &fixture)
	ctx := context.Background()
	pythonWritten := NewMemoryBackend()
	for _, record := range fixture.Records {
		_ = pythonWritten.Set(ctx, record.Service, record.Account, record.Value)
	}
	static := NewCredentialStore(pythonWritten, "linux")
	bearer, ok, err := static.Get(ctx, "0123456789abcdef0123456789abcdef")
	if err != nil || !ok || bearer.Reveal() != fixture.StaticGet {
		t.Fatalf("static get of the Python record: ok=%v err=%v", ok, err)
	}
	oauth := NewOAuthProfileCredentialStore(pythonWritten, "linux")
	token, ok, err := oauth.Get(ctx, "fedcba9876543210fedcba9876543210")
	if err != nil || !ok {
		t.Fatalf("oauth get of the Python record: ok=%v err=%v", ok, err)
	}
	if text, _ := token.ToSecretJSON(); text != fixture.OAuthGet {
		t.Errorf("oauth token JSON differs: %s", text)
	}

	goWritten := NewMemoryBackend()
	if err := NewCredentialStore(goWritten, "linux").Put(ctx, "0123456789abcdef0123456789abcdef", NewBearer("Bearer static-token-value")); err != nil {
		t.Fatal(err)
	}
	if err := NewOAuthProfileCredentialStore(goWritten, "linux").Put(ctx, "fedcba9876543210fedcba9876543210", token); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(goWritten.Entries(), pythonWritten.Entries()) {
		t.Errorf("Go wrote different keyring records than the Python caller")
	}
}

func TestConformanceRefreshForm(t *testing.T) {
	var fixture []struct {
		ClientID     string            `json:"client_id"`
		Resource     string            `json:"resource"`
		RefreshToken string            `json:"refresh_token"`
		Scope        string            `json:"scope"`
		Attempt      string            `json:"attempt"`
		Form         map[string]string `json:"form"`
		Error        string            `json:"error"`
	}
	loadFixture(t, "refresh_form.json", &fixture)
	for index, c := range fixture {
		form, _, err := refreshForm(c.ClientID, c.Resource, c.RefreshToken, c.Scope, c.Attempt)
		var want any
		if c.Error == "" {
			want = c.Form
		}
		checkOutcome(t, fmt.Sprintf("refresh form %d", index), outcomeCase{Value: want, Error: c.Error}, form, err)
	}
}

func TestConformanceMCPErrors(t *testing.T) {
	var fixture []struct {
		Status     int            `json:"status"`
		RetryAfter *string        `json:"retry_after"`
		Code       string         `json:"code"`
		Message    string         `json:"message"`
		Details    map[string]any `json:"details"`
	}
	loadFixture(t, "mcp_errors.json", &fixture)
	for _, c := range fixture {
		header := ""
		if c.RetryAfter != nil {
			header = *c.RetryAfter
		}
		mapped := connectionHubError(&httpStatusError{status: c.Status, retryAfter: header})
		label := fmt.Sprintf("HTTP %d Retry-After %q", c.Status, header)
		if mapped.Code != c.Code || mapped.Message != c.Message {
			t.Errorf("%s: want %s %q, got %s %q", label, c.Code, c.Message, mapped.Code, mapped.Message)
		}
		details := mapped.Details
		if details == nil {
			details = map[string]any{}
		}
		if !jsonEqual(details, c.Details) {
			t.Errorf("%s: details want %v, got %v", label, c.Details, details)
		}
		if mapped.Kind != KindUpstream || mapped.HTTPStatus != c.Status {
			t.Errorf("%s: kind %s status %d", label, mapped.Kind, mapped.HTTPStatus)
		}
		if wait, ok := c.Details["retry_after_seconds"]; ok {
			if mapped.RetryAfterSeconds == nil || fmt.Sprint(*mapped.RetryAfterSeconds) != fmt.Sprint(wait) {
				t.Errorf("%s: RetryAfterSeconds want %v", label, wait)
			}
		}
	}
}

func TestConformanceRetryAfter(t *testing.T) {
	var fixture struct {
		OAuth []struct {
			Header string `json:"header"`
			Body   string `json:"body"`
			Value  *int   `json:"value"`
		} `json:"oauth"`
		MCP []struct {
			Header string `json:"header"`
			Value  *int   `json:"value"`
		} `json:"mcp"`
	}
	loadFixture(t, "retry_after.json", &fixture)
	same := func(a, b *int) bool { return (a == nil && b == nil) || (a != nil && b != nil && *a == *b) }
	show := func(v *int) string {
		if v == nil {
			return "nil"
		}
		return fmt.Sprint(*v)
	}
	for _, c := range fixture.OAuth {
		got := oauthRetryAfterSeconds(c.Header, []byte(c.Body), time.Now())
		if !same(got, c.Value) {
			t.Errorf("oauth retry-after %q body %q: want %s, got %s", c.Header, c.Body, show(c.Value), show(got))
		}
	}
	for _, c := range fixture.MCP {
		got := mcpRetryAfterSeconds(c.Header, time.Now())
		if !same(got, c.Value) {
			t.Errorf("mcp retry-after %q: want %s, got %s", c.Header, show(c.Value), show(got))
		}
	}
}

func TestConformanceTokenErrors(t *testing.T) {
	var fixture struct {
		Submitted map[string]string `json:"submitted"`
		Cases     []struct {
			Body        string `json:"body"`
			Code        string `json:"code"`
			Description string `json:"description"`
		} `json:"cases"`
	}
	loadFixture(t, "token_errors.json", &fixture)
	for _, c := range fixture.Cases {
		if got := tokenErrorCode([]byte(c.Body)); got != c.Code {
			t.Errorf("token error code of %s: want %q, got %q", c.Body, c.Code, got)
		}
		if got := tokenErrorDescription([]byte(c.Body), fixture.Submitted); got != c.Description {
			t.Errorf("token error description of %s: want %q, got %q", c.Body, c.Description, got)
		}
	}
}

func TestConformanceURLs(t *testing.T) {
	var fixture struct {
		Web []struct {
			URL          string `json:"url"`
			AllowQuery   bool   `json:"allow_query"`
			LoopbackOnly bool   `json:"loopback_only"`
			outcomeCase
		} `json:"web"`
		Resources []struct {
			Input string `json:"input"`
			outcomeCase
		} `json:"resources"`
		Issuers []struct {
			Issuer string `json:"issuer"`
			outcomeCase
		} `json:"issuers"`
		PRMDiscovery []struct {
			Challenge string   `json:"challenge"`
			Server    string   `json:"server"`
			Value     []string `json:"value"`
		} `json:"prm_discovery"`
		CheckResourceAllowed []struct {
			Requested  string `json:"requested"`
			Configured string `json:"configured"`
			Value      bool   `json:"value"`
		} `json:"check_resource_allowed"`
		ResourceURL []struct {
			URL   string `json:"url"`
			Value string `json:"value"`
		} `json:"resource_url"`
	}
	loadFixture(t, "urls.json", &fixture)
	for _, c := range fixture.Web {
		got, err := validateWebURL(c.URL, "c", c.AllowQuery, c.LoopbackOnly)
		checkOutcome(t, fmt.Sprintf("validate_web_url(%q, query=%v, loopback=%v)", c.URL, c.AllowQuery, c.LoopbackOnly), c.outcomeCase, got, err)
	}
	for _, c := range fixture.Resources {
		got, err := validateResourceIdentifier(c.Input)
		checkOutcome(t, fmt.Sprintf("validate_resource_identifier(%q)", c.Input), c.outcomeCase, got, err)
	}
	for _, c := range fixture.Issuers {
		got, err := authorizationServerMetadataURLs(c.Issuer)
		checkOutcome(t, fmt.Sprintf("authorization_server_metadata_urls(%q)", c.Issuer), c.outcomeCase, got, err)
	}
	for _, c := range fixture.PRMDiscovery {
		if got := protectedResourceDiscoveryURLs(c.Challenge, c.Server); !reflect.DeepEqual(got, c.Value) {
			t.Errorf("prm discovery urls(%q, %q): want %q, got %q", c.Challenge, c.Server, c.Value, got)
		}
	}
	for _, c := range fixture.CheckResourceAllowed {
		if got := checkResourceAllowed(c.Requested, c.Configured); got != c.Value {
			t.Errorf("check_resource_allowed(%q, %q): want %v", c.Requested, c.Configured, c.Value)
		}
	}
	for _, c := range fixture.ResourceURL {
		if got := resourceURLFromServerURL(c.URL); got != c.Value {
			t.Errorf("resource_url_from_server_url(%q): want %q, got %q", c.URL, c.Value, got)
		}
	}
}

func TestConformanceMetadata(t *testing.T) {
	var fixture struct {
		ProtectedResource []struct {
			Payload  map[string]any `json:"payload"`
			Expected string         `json:"expected"`
			Value    map[string]any `json:"value"`
			Error    string         `json:"error"`
		} `json:"protected_resource"`
		AuthorizationServer []struct {
			Payload map[string]any `json:"payload"`
			Value   map[string]any `json:"value"`
			Error   string         `json:"error"`
		} `json:"authorization_server"`
	}
	loadFixture(t, "metadata.json", &fixture)
	for index, c := range fixture.ProtectedResource {
		value, err := protectedResourceFromMapping(c.Payload, c.Expected)
		got := map[string]any{"resource": value.Resource, "authorization_server": value.AuthorizationServer,
			"scopes_supported": append([]string{}, value.ScopesSupported...)}
		var want any
		if c.Error == "" {
			want = c.Value
		}
		checkOutcome(t, fmt.Sprintf("protected resource %d", index), outcomeCase{Value: want, Error: c.Error}, got, err)
	}
	for index, c := range fixture.AuthorizationServer {
		value, err := authorizationServerFromMapping(c.Payload, "https://hub.example")
		got := map[string]any{"issuer": value.Issuer, "token_endpoint": value.TokenEndpoint,
			"revocation_endpoint": value.RevocationEndpoint, "supports_refresh": value.SupportsRefresh}
		var want any
		if c.Error == "" {
			want = c.Value
		}
		checkOutcome(t, fmt.Sprintf("authorization server %d", index), outcomeCase{Value: want, Error: c.Error}, got, err)
	}
}
