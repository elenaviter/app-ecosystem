// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

//go:build darwin

package caller

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// keychainStepTimeout bounds every security call of the test. A Keychain
// dialog blocks the call instead of failing it, and nobody can see or dismiss
// it from here, so a call that does not answer in time is taken as a dialog.
const keychainStepTimeout = 20 * time.Second

// TestLiveThrowawayKeychain runs the Keychain backend against a real
// keychain that exists only while the test runs, in its own temporary folder.
// Every command names that keychain file, so the login keychain is never
// read or written, and the test checks that the user's keychain search list
// and default keychain are the same before, during and after.
// It is skipped unless CONNECTION_HUB_GO_LIVE_KEYCHAIN=1.
func TestLiveThrowawayKeychain(t *testing.T) {
	if os.Getenv("CONNECTION_HUB_GO_LIVE_KEYCHAIN") != "1" {
		t.Skip("set CONNECTION_HUB_GO_LIVE_KEYCHAIN=1 to run against a throwaway keychain")
	}
	before := keychainSettings(t)
	path := filepath.Join(t.TempDir(), "throwaway.keychain-db")
	// The keychain's own password locks nothing but this keychain and dies
	// with it; it is not a credential of anyone's.
	password := randomHex(t, 16)
	security(t, "create", "create-keychain", "-p", password, path)
	t.Cleanup(func() {
		security(t, "delete", "delete-keychain", path)
		if after := keychainSettings(t); after != before {
			t.Errorf("the user's keychain settings changed after the run")
		}
	})
	// No idle timeout and no lock on sleep, so the keychain cannot lock and
	// ask for its password in the middle of the run.
	security(t, "settings", "set-keychain-settings", path)
	security(t, "unlock", "unlock-keychain", "-p", password, path)
	if during := keychainSettings(t); during != before {
		t.Fatalf("creating the throwaway keychain changed the user's keychain settings")
	}

	backend := keychainBackend{keychain: path}
	const service = "connection-hub-go-throwaway-test"
	// Printable ASCII only: find-generic-password -w prints any other value
	// (a tab, a non-ASCII letter) as hex, which Get does not decode. Bearers,
	// refresh tokens and the store's manifests are printable ASCII.
	values := map[string]string{
		"plain":     "Bearer abc.def-ghi",
		"quotes":    `it's "quoted" and 'single'`,
		"backslash": `a\b \' \\ end\`,
		"shell":     "a b c $HOME `id` ; | & > < * ? ! #",
		"equals":    "a=b=c",
		"leading-":  "-w -s -a",
		"trailing ": "value with trailing space ",
	}
	for account, value := range values {
		step(t, "set "+account, func(ctx context.Context) error { return backend.Set(ctx, service, account, value) })
		got := get(t, backend, service, account)
		if got != value {
			t.Errorf("account %q: read back a different value (%d bytes, want %d)", account, len(got), len(value))
		}
	}

	step(t, "replace", func(ctx context.Context) error { return backend.Set(ctx, service, "plain", "Bearer replaced") })
	if got := get(t, backend, service, "plain"); got != "Bearer replaced" {
		t.Errorf("a replace did not take")
	}

	long := strings.Repeat("x", 3800)
	step(t, "set long", func(ctx context.Context) error { return backend.Set(ctx, service, "long", long) })
	if got := get(t, backend, service, "long"); got != long {
		t.Errorf("a long value read back with %d bytes, want %d", len(got), len(long))
	}
	tooLong := strings.Repeat("x", maxSecurityCommandBytes)
	ctx, cancel := context.WithTimeout(context.Background(), keychainStepTimeout)
	if err := backend.Set(ctx, service, "too-long", tooLong); err == nil {
		t.Errorf("a value longer than security's line was accepted")
	}
	cancel()

	// A line break would start a second security command; it is refused
	// before anything runs, and nothing is stored under that account.
	ctx, cancel = context.WithTimeout(context.Background(), keychainStepTimeout)
	if err := backend.Set(ctx, service, "newline", "x\nhelp"); err == nil {
		t.Errorf("a value with a line break was accepted")
	}
	cancel()
	var stored bool
	step(t, "get newline", func(ctx context.Context) (err error) {
		_, stored, err = backend.Get(ctx, service, "newline")
		return err
	})
	if stored {
		t.Errorf("a refused value was stored")
	}

	for account := range values {
		var removed bool
		step(t, "delete "+account, func(ctx context.Context) (err error) {
			removed, err = backend.Delete(ctx, service, account)
			return err
		})
		if !removed {
			t.Errorf("account %q: the delete found nothing", account)
		}
	}
	var removedAgain bool
	step(t, "delete missing", func(ctx context.Context) (err error) {
		removedAgain, err = backend.Delete(ctx, service, "plain")
		return err
	})
	if removedAgain {
		t.Errorf("a second delete reported a removal")
	}
	var found bool
	step(t, "get missing", func(ctx context.Context) (err error) {
		_, found, err = backend.Get(ctx, service, "plain")
		return err
	})
	if found {
		t.Errorf("a deleted item was still found")
	}

	// The credential store's own layout over the same keychain.
	store := NewCredentialStore(backend, "darwin")
	ref := strings.Repeat("d", 32)
	step(t, "store put", func(ctx context.Context) error { return store.Put(ctx, ref, NewBearer("store-written-value")) })
	var bearer Bearer
	step(t, "store get", func(ctx context.Context) (err error) {
		bearer, found, err = store.Get(ctx, ref)
		return err
	})
	if !found || bearer.Reveal() != "store-written-value" {
		t.Errorf("the store did not read back its own bearer (found=%v)", found)
	}
	step(t, "store remove", func(ctx context.Context) (err error) {
		removedAgain, err = store.Remove(ctx, ref)
		return err
	})
	if !removedAgain {
		t.Errorf("the store's remove found nothing")
	}

	liveChunkedValues(t, backend, path)
}

// liveChunkedValues stores a value longer than security's line through the
// value store over the throwaway keychain, as chunks and their manifest, and
// reads it back. With CONNECTION_HUB_GO_LIVE_PYTHON naming an interpreter that
// imports app_foundation, the Python store reads what Go wrote and writes a
// value Go reads: the two callers share one format on a real keychain. Python
// prints only a digest, never a value.
func liveChunkedValues(t *testing.T, backend keychainBackend, path string) {
	const service = "connection-hub-go-throwaway-chunked"
	store, err := newNativeValueStore(service, backend, "darwin")
	if err != nil {
		t.Fatal(err)
	}
	goValue := `{"access_token":"` + randomHex(t, 2700) + `","token_type":"Bearer"}`
	step(t, "chunked replace", func(ctx context.Context) error { return store.Replace(ctx, "go-wrote", goValue) })
	var got string
	var found bool
	step(t, "chunked get", func(ctx context.Context) (err error) {
		got, found, err = store.Get(ctx, "go-wrote")
		return err
	})
	if !found || got != goValue {
		t.Fatalf("a chunked value read back with %d bytes, want %d", len(got), len(goValue))
	}

	python := os.Getenv("CONNECTION_HUB_GO_LIVE_PYTHON")
	if python == "" {
		t.Log("CONNECTION_HUB_GO_LIVE_PYTHON is unset: the Python store's side was not run")
	} else {
		pyValue := `{"refresh_token":"` + randomHex(t, 2700) + `","token_type":"Bearer"}`
		goDigest := sha256.Sum256([]byte(goValue))
		script := `
import hashlib, sys
from app_foundation.secrets import MacOSSecurityToolBackend, NativeSecretValueStore
path, service, value = sys.argv[1], sys.argv[2], sys.stdin.read()
store = NativeSecretValueStore(service=service, backend=MacOSSecurityToolBackend(keychain=path), platform_name="Darwin")
print(hashlib.sha256(store.get("go-wrote").encode()).hexdigest())
store.replace("python-wrote", value)
`
		ctx, cancel := context.WithTimeout(context.Background(), 6*keychainStepTimeout)
		cmd := exec.CommandContext(ctx, python, "-c", script, path, service)
		cmd.Stdin = strings.NewReader(pyValue)
		var stderr bytes.Buffer
		cmd.Stderr = &stderr
		out, err := cmd.Output()
		cancel()
		if err != nil {
			t.Fatalf("the Python store: exit %d (%d bytes of output)", exitCode(err), stderr.Len())
		}
		if strings.TrimSpace(string(out)) != hex.EncodeToString(goDigest[:]) {
			t.Errorf("the Python store read back a different value than the Go store wrote")
		}
		step(t, "get python-wrote", func(ctx context.Context) (err error) {
			got, found, err = store.Get(ctx, "python-wrote")
			return err
		})
		if !found || got != pyValue {
			t.Errorf("the Go store read the Python store's value with %d bytes, want %d", len(got), len(pyValue))
		}
	}

	for _, account := range []string{"go-wrote", "python-wrote"} {
		step(t, "chunked remove "+account, func(ctx context.Context) error {
			_, err := store.Remove(ctx, account)
			return err
		})
	}
}

// step runs one Keychain call under the step timeout and stops the test on an
// error, naming the step; a timeout is reported as a likely dialog.
func step(t *testing.T, name string, call func(context.Context) error) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), keychainStepTimeout)
	defer cancel()
	err := call(ctx)
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		t.Fatalf("step %s: no answer in %s; taken as a Keychain dialog", name, keychainStepTimeout)
	}
	if err != nil {
		t.Fatalf("step %s: %v", name, err)
	}
}

func get(t *testing.T, backend keychainBackend, service, account string) string {
	t.Helper()
	var value string
	var ok bool
	step(t, "get "+account, func(ctx context.Context) (err error) {
		value, ok, err = backend.Get(ctx, service, account)
		return err
	})
	if !ok {
		t.Fatalf("account %q: not found after a write", account)
	}
	return value
}

// security runs one security command on the throwaway keychain under the
// step timeout; its output is shown only by length, never by content.
func security(t *testing.T, name string, args ...string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), keychainStepTimeout)
	defer cancel()
	var output bytes.Buffer
	cmd := exec.CommandContext(ctx, securityTool, args...)
	cmd.Stdout = &output
	cmd.Stderr = &output
	err := cmd.Run()
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		t.Fatalf("security %s: no answer in %s; taken as a Keychain dialog", name, keychainStepTimeout)
	}
	if err != nil {
		t.Fatalf("security %s: exit %d (%d bytes of output)", name, exitCode(err), output.Len())
	}
}

// keychainSettings reads the user's keychain search list and default
// keychain, which the test must leave as it found them. (security
// login-keychain -d user exits 1 on macOS 14, so it is not read.)
func keychainSettings(t *testing.T) string {
	t.Helper()
	var all strings.Builder
	for _, args := range [][]string{
		{"list-keychains", "-d", "user"},
		{"default-keychain", "-d", "user"},
	} {
		ctx, cancel := context.WithTimeout(context.Background(), keychainStepTimeout)
		out, err := exec.CommandContext(ctx, securityTool, args...).CombinedOutput()
		cancel()
		if err != nil {
			t.Fatalf("security %s: exit %d", args[0], exitCode(err))
		}
		all.Write(out)
	}
	return all.String()
}

func randomHex(t *testing.T, n int) string {
	t.Helper()
	raw := make([]byte, n)
	if _, err := rand.Read(raw); err != nil {
		t.Fatal(err)
	}
	return hex.EncodeToString(raw)
}

// TestQuoteForSecurity pins the quoting security -i reads back verbatim:
// a backslash and a single quote are each escaped with a backslash inside
// single quotes (measured on macOS 14 with a throwaway keychain).
func TestQuoteForSecurity(t *testing.T) {
	for value, want := range map[string]string{
		"plain":   `'plain'`,
		`it's`:    `'it\'s'`,
		`a\b`:     `'a\\b'`,
		`x\`:      `'x\\'`,
		`q'q\'z`:  `'q\'q\\\'z'`,
		`"$x" ;#`: `'"$x" ;#'`,
	} {
		if got := quoteForSecurity(value); got != want {
			t.Errorf("quoteForSecurity(%q) = %q, want %q", value, got, want)
		}
	}
}

// TestSecurityLineRefusesControlCharacters: security -i reads a line at a
// time, so a line break in any argument would start a second security
// command. Each control character is refused before the line is built.
func TestSecurityLineRefusesControlCharacters(t *testing.T) {
	backend := keychainBackend{}
	for _, bad := range []string{"x\ndelete-keychain login.keychain", "x\rhelp", "x\x00y", "x\x7fy", "x\ty"} {
		if line, err := backend.addLine("svc", "acct", bad); err == nil {
			t.Errorf("value %q was accepted as %d bytes", bad, len(line))
		}
		if _, err := backend.addLine(bad, "acct", "v"); err == nil {
			t.Errorf("service %q was accepted", bad)
		}
		if _, err := backend.addLine("svc", bad, "v"); err == nil {
			t.Errorf("account %q was accepted", bad)
		}
		if _, err := (keychainBackend{keychain: bad}).addLine("svc", "acct", "v"); err == nil {
			t.Errorf("keychain %q was accepted", bad)
		}
	}
	line, err := backend.addLine("svc", "acct", `it's ok`)
	if err != nil || strings.Count(line, "\n") != 1 || !strings.HasSuffix(line, "\n") {
		t.Fatalf("a plain value: %q %v", line, err)
	}
}
