// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

//go:build linux

package caller

import (
	"context"
	"os"
	"testing"
	"time"
)

// TestLiveSecretService runs against a real Secret Service, in steps that
// ../conformance/live_keyring.sh interleaves with the Python caller in a
// throwaway keyring; it is skipped unless that script sets the step.
func TestLiveSecretService(t *testing.T) {
	step := os.Getenv("CONNECTION_HUB_GO_LIVE_KEYRING_STEP")
	if step == "" {
		t.Skip("run through conformance/live_keyring.sh")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	backend, err := platformBackend()
	if err != nil {
		t.Fatal(err)
	}
	store := NewCredentialStore(backend, "linux")
	switch step {
	case "read-write":
		if state := backend.LockState(ctx); state != LockUnlocked {
			t.Fatalf("lock state %s", state)
		}
		bearer, ok, err := store.Get(ctx, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
		if err != nil || !ok || bearer.Reveal() != "py-written-value" {
			t.Fatalf("read of the Python item: ok=%v err=%v", ok, err)
		}
		if err := store.Put(ctx, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", NewBearer("go-written-value")); err != nil {
			t.Fatal(err)
		}
		if err := store.Put(ctx, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", NewBearer("go-written-value")); err != nil {
			t.Fatalf("a replace: %v", err)
		}
		if removed, err := store.Remove(ctx, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"); err != nil || !removed {
			t.Fatalf("remove: %v %v", removed, err)
		}
		if removed, err := store.Remove(ctx, "cccccccccccccccccccccccccccccccc"); err != nil || removed {
			t.Fatalf("remove of nothing: %v %v", removed, err)
		}
	case "locked":
		if state := backend.LockState(ctx); state != LockLocked {
			t.Fatalf("lock state %s", state)
		}
		if _, _, err := store.Get(ctx, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"); CodeOf(err) != "credential_store_locked" {
			t.Fatalf("a locked store: %v", err)
		}
	default:
		t.Fatalf("unknown step %s", step)
	}
}
