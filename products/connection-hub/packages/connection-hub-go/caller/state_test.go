// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestBearerNeverPrints(t *testing.T) {
	bearer := NewBearer("super-secret-token")
	for _, text := range []string{
		fmt.Sprint(bearer), fmt.Sprintf("%v %+v %#v %s %q", bearer, bearer, bearer, bearer, bearer),
	} {
		if strings.Contains(text, "super-secret-token") {
			t.Fatalf("a Bearer printed its value: %s", text)
		}
	}
	encoded, _ := json.Marshal(map[string]any{"b": bearer})
	if strings.Contains(string(encoded), "super-secret-token") {
		t.Fatalf("a Bearer encoded its value")
	}
	token := NewOAuthTokenSetForTest("access-secret", "refresh-secret", 1, "s", nil, nil)
	if text := fmt.Sprintf("%v %+v %#v", token, token, token); strings.Contains(text, "secret") {
		t.Fatalf("a token set printed a token: %s", text)
	}
}

func TestProfileStoreKeepsUnknownRecordsAndFields(t *testing.T) {
	path := filepath.Join(t.TempDir(), "profiles.json")
	original := `{"schema":"connection_hub_cli.profiles.v1","future_key":{"x":1},"profiles":{"other":{"name":"other","new_field":true}}}`
	if err := os.WriteFile(path, []byte(original), 0o600); err != nil {
		t.Fatal(err)
	}
	store := NewProfileStore(path)
	profile := CallerProfile{Name: "relay", Endpoint: "https://hub.example/mcp", CredentialRef: "0123456789abcdef0123456789abcdef",
		AuthType: AuthTypeStaticBearer, CreatedAt: "c", UpdatedAt: "u"}
	if err := store.Add(context.Background(), profile); err != nil {
		t.Fatal(err)
	}
	written, _ := os.ReadFile(path)
	for _, kept := range []string{`"future_key"`, `"new_field": true`, `"other"`} {
		if !strings.Contains(string(written), kept) {
			t.Fatalf("a write dropped %s:\n%s", kept, written)
		}
	}
	info, _ := os.Stat(path)
	parent, _ := os.Stat(filepath.Dir(path))
	if info.Mode().Perm() != 0o600 || parent.Mode().Perm() != 0o700 {
		t.Fatalf("modes: file %o, directory %o", info.Mode().Perm(), parent.Mode().Perm())
	}
	if _, err := store.Get(context.Background(), "other"); CodeOf(err) != "invalid_profile_record" {
		t.Fatalf("an invalid record must be refused when read: %v", err)
	}
	if err := store.Add(context.Background(), profile); CodeOf(err) != "profile_exists" {
		t.Fatalf("duplicate add: %v", err)
	}
	if _, err := store.Remove(context.Background(), "absent"); CodeOf(err) != "profile_not_found" {
		t.Fatalf("remove absent: %v", err)
	}
}

func TestProfileStoreRefusesSymlinkAndBadSchema(t *testing.T) {
	directory := t.TempDir()
	target := filepath.Join(directory, "elsewhere.json")
	_ = os.WriteFile(target, []byte(`{}`), 0o600)
	link := filepath.Join(directory, "profiles.json")
	if err := os.Symlink(target, link); err != nil {
		t.Skip(err)
	}
	if _, err := NewProfileStore(link).List(context.Background()); CodeOf(err) != "state_symlink_rejected" {
		t.Fatalf("symlink: %v", err)
	}
	bad := filepath.Join(t.TempDir(), "profiles.json")
	_ = os.WriteFile(bad, []byte(`{"schema":"other","profiles":{}}`), 0o600)
	if _, err := NewProfileStore(bad).List(context.Background()); CodeOf(err) != "invalid_state_schema" {
		t.Fatalf("schema: %v", err)
	}
	_ = os.WriteFile(bad, []byte(`{not json`), 0o600)
	if _, err := NewProfileStore(bad).List(context.Background()); CodeOf(err) != "invalid_state_file" {
		t.Fatalf("json: %v", err)
	}
	missing := NewProfileStore(filepath.Join(t.TempDir(), "none", "profiles.json"))
	if profiles, err := missing.List(context.Background()); err != nil || len(profiles) != 0 {
		t.Fatalf("missing file: %v", err)
	}
}

func TestStateLockTimeoutAndCancellation(t *testing.T) {
	path := filepath.Join(t.TempDir(), "profiles.json")
	held, err := acquireFileLock(context.Background(), path+".lock", time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer held.release()
	store := NewProfileStore(path)
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	defer cancel()
	profile := CallerProfile{Name: "relay", Endpoint: "https://hub.example/mcp", CredentialRef: "0123456789abcdef0123456789abcdef",
		AuthType: AuthTypeStaticBearer, CreatedAt: "c", UpdatedAt: "u"}
	started := time.Now()
	err = store.Add(ctx, profile)
	if err == nil || time.Since(started) > 2*time.Second {
		t.Fatalf("a held lock did not stop the write in time: %v", err)
	}
}
