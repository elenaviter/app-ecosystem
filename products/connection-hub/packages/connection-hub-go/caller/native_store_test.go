// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The state root's native store selection, mirroring Python's
// test_native_store_selection.py (App Ecosystem #1521): absent keeps the
// default, the macOS security-tool selection moves every service into its
// own namespace, and nothing invalid falls back. Nothing here touches a real
// credential store.

var defaultServices = []string{KeyringServiceDelegatedCaller, KeyringServiceOAuthSession, KeyringServiceOAuthProfile}

const selectedDocument = `{"format": "connection_hub.native_store.v1", "backend": "macos-security-tool"}`

func writeSelection(t *testing.T, root, document string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(root, NativeStoreFile), []byte(document), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestNativeStoreSelectionAbsentIsTheDefault(t *testing.T) {
	selection, err := ReadNativeStoreSelection(t.TempDir(), "darwin")
	if err != nil || !selection.IsDefault() {
		t.Fatalf("got %+v, %v", selection, err)
	}
	for _, name := range defaultServices {
		if selection.Service(name) != name {
			t.Errorf("default renamed %s to %s", name, selection.Service(name))
		}
	}
}

func TestNativeStoreSelectionDefaultWrittenDown(t *testing.T) {
	root := t.TempDir()
	writeSelection(t, root, `{"format": "connection_hub.native_store.v1", "backend": "default"}`)
	selection, err := ReadNativeStoreSelection(root, "linux")
	if err != nil || !selection.IsDefault() {
		t.Fatalf("got %+v, %v", selection, err)
	}
}

func TestNativeStoreSelectionSecurityToolOnMacOS(t *testing.T) {
	root := t.TempDir()
	writeSelection(t, root, selectedDocument)
	selection, err := ReadNativeStoreSelection(root, "darwin")
	if err != nil || selection.IsDefault() {
		t.Fatalf("got %+v, %v", selection, err)
	}
	seen := map[string]bool{}
	for _, name := range defaultServices {
		renamed := selection.Service(name)
		if renamed != name+SecurityToolServiceSuffix || containsString(defaultServices, renamed) || seen[renamed] {
			t.Errorf("%s became %s", name, renamed)
		}
		seen[renamed] = true
	}
}

func TestNativeStoreSelectionInvalidIsRefused(t *testing.T) {
	for _, c := range []struct{ document, reason string }{
		{"not json", "not JSON"},
		{"[]", "exactly"},
		{`{"format": "connection_hub.native_store.v1"}`, "exactly"},
		{`{"format": "connection_hub.native_store.v1", "backend": "macos-security-tool", "extra": 1}`, "exactly"},
		{`{"format": "connection_hub.native_store.v2", "backend": "macos-security-tool"}`, "format"},
		{`{"format": "connection_hub.native_store.v1", "backend": "keyring"}`, "backend"},
		{`{"format": "connection_hub.native_store.v1", "backend": null}`, "backend"},
		{strings.Repeat("x", 5000), "too large"},
		{"\xef\xbb\xbf" + selectedDocument, "not JSON"},
		{selectedDocument + " {}", "not JSON"},
		{selectedDocument + "}", "not JSON"},
		{selectedDocument + "]", "not JSON"},
		{selectedDocument + " } ", "not JSON"},
	} {
		root := t.TempDir()
		writeSelection(t, root, c.document)
		_, err := ReadNativeStoreSelection(root, "darwin")
		e, ok := AsError(err)
		if !ok || e.Code != "native_store_selection_invalid" || !strings.Contains(e.Message, c.reason) ||
			!strings.Contains(e.Message, filepath.Join(root, NativeStoreFile)) {
			t.Errorf("%.40q: got %v", c.document, err)
		}
	}
}

func TestNativeStoreSelectionTrailingWhitespaceIsAccepted(t *testing.T) {
	// json.loads allows whitespace after the value, and nothing else.
	root := t.TempDir()
	writeSelection(t, root, selectedDocument+" \n\t\r ")
	if selection, err := ReadNativeStoreSelection(root, "darwin"); err != nil || selection.IsDefault() {
		t.Fatalf("got %+v, %v", selection, err)
	}
}

func TestNativeStoreSelectionUnreadable(t *testing.T) {
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, NativeStoreFile), 0o700); err != nil {
		t.Fatal(err)
	}
	_, err := ReadNativeStoreSelection(root, "darwin")
	if e, ok := AsError(err); !ok || e.Code != "native_store_selection_invalid" || !strings.Contains(e.Message, "cannot be read") {
		t.Fatalf("got %v", err)
	}
}

func TestNativeStoreSelectionSecurityToolOffMacOSIsUnsupported(t *testing.T) {
	for _, goos := range []string{"linux", "windows"} {
		root := t.TempDir()
		writeSelection(t, root, selectedDocument)
		if _, err := ReadNativeStoreSelection(root, goos); CodeOf(err) != "native_store_selection_unsupported" {
			t.Errorf("%s: got %v", goos, err)
		}
	}
}

func TestBuildCallerServicesUsesTheSelectionForEveryStore(t *testing.T) {
	root := t.TempDir()
	writeSelection(t, root, selectedDocument)
	backend := NewMemoryBackend()
	services := BuildCallerServices(NewStatePaths(root), WithNativeBackend(backend), withPlatform("darwin"),
		WithCredentialLockDir(filepath.Join(root, "locks")))
	ctx := context.Background()
	if err := services.Credentials.Put(ctx, "0123456789abcdef0123456789abcdef", NewBearer("static-1")); err != nil {
		t.Fatal(err)
	}
	token := NewOAuthTokenSetForTest("access-1", "refresh-1", 0, "mcp:tools", strPtr("acc_1"), strPtr("agent"))
	if err := services.OAuthProfileSessions.credentials.Put(ctx, "fedcba9876543210fedcba9876543210", token); err != nil {
		t.Fatal(err)
	}
	services2 := map[string]bool{}
	for key := range backend.Entries() {
		services2[key[0]] = true
	}
	for _, want := range []string{KeyringServiceDelegatedCaller, KeyringServiceOAuthProfile} {
		if !services2[want+SecurityToolServiceSuffix] || services2[want] {
			t.Errorf("%s: stored services %v", want, services2)
		}
	}
}

func TestBuildCallerServicesUsesCustomCredentialServiceNames(t *testing.T) {
	root := t.TempDir()
	writeSelection(t, root, selectedDocument)
	backend := NewMemoryBackend()
	names := CredentialServiceNames{DelegatedCaller: "example.delegated-caller", OAuthProfile: "example.oauth-profile"}
	paths := NewStatePaths(root)
	services := BuildCallerServices(paths, WithNativeBackend(backend), withPlatform("darwin"), WithCredentialServiceNames(names))
	const credentialRef = "0123456789abcdef0123456789abcdef"
	ctx := context.Background()
	if err := services.Credentials.Put(ctx, credentialRef, NewBearer("fixture-static")); err != nil {
		t.Fatal(err)
	}
	token := NewOAuthTokenSetForTest("fixture-access", "fixture-refresh", 0, "mcp:tools", strPtr("acc_1"), strPtr("agent"))
	if err := services.OAuthProfileSessions.credentials.Put(ctx, credentialRef, token); err != nil {
		t.Fatal(err)
	}
	stored := map[string]bool{}
	for key := range backend.Entries() {
		stored[key[0]] = true
	}
	if len(stored) != 2 || !stored[names.DelegatedCaller+SecurityToolServiceSuffix] || !stored[names.OAuthProfile+SecurityToolServiceSuffix] {
		t.Fatalf("unexpected native services: %v", stored)
	}
	defaults := BuildCallerServices(paths, WithNativeBackend(backend), withPlatform("darwin"))
	if _, ok, err := defaults.Credentials.Get(ctx, credentialRef); err != nil || ok {
		t.Fatalf("default namespace unexpectedly found the custom credential: %v, %v", ok, err)
	}
}

func TestAnInvalidSelectionLeavesTheStoresUnavailableWithoutFallingBack(t *testing.T) {
	root := t.TempDir()
	writeSelection(t, root, `{"format": "connection_hub.native_store.v1", "backend": "keyring"}`)
	backend := NewMemoryBackend()
	services := BuildCallerServices(NewStatePaths(root), WithNativeBackend(backend), withPlatform("darwin"))
	ctx := context.Background()
	if err := services.Credentials.Put(ctx, "0123456789abcdef0123456789abcdef", NewBearer("x")); CodeOf(err) != "native_store_selection_invalid" {
		t.Errorf("static store: got %v", err)
	}
	if _, _, err := services.OAuthProfileSessions.credentials.Get(ctx, "fedcba9876543210fedcba9876543210"); CodeOf(err) != "oauth_profile_store_failed" {
		t.Errorf("OAuth store: got %v", err)
	}
	if len(backend.Entries()) != 0 {
		t.Errorf("the backend was used: %v", backend.Entries())
	}
}
