// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"strings"
	"sync"
	"testing"
)

// closingServices is a release that ends the transition, started as a new process would.
func closingServices(t *testing.T, backend NativeBackend, events *legacyEvents) *CallerServices {
	t.Helper()
	forgetFailedMoves(t)
	return BuildCallerServices(NewStatePaths(t.TempDir()), WithNativeBackend(backend), withPlatform("linux"),
		WithCredentialServiceNames(transitionNames), WithRetiredLegacyCredentialServiceNames(CredentialServiceNames{}, events.report))
}

// countingOldDeletes counts the removals asked under the old delegated-caller name, and refuses them while refuse is set.
type countingOldDeletes struct {
	NativeBackend
	mu      sync.Mutex
	deletes int
	refuse  bool
}

func (b *countingOldDeletes) Delete(ctx context.Context, service, account string) (bool, error) {
	if service == KeyringServiceDelegatedCaller {
		b.mu.Lock()
		b.deletes++
		refuse := b.refuse
		b.mu.Unlock()
		if refuse {
			return false, &storeExitError{message: "the Keychain did not remove the item", code: 44, printed: "other"}
		}
	}
	return b.NativeBackend.Delete(ctx, service, account)
}

func (b *countingOldDeletes) fitsOneLine(service, account, value string) bool {
	if lines, ok := b.NativeBackend.(oneLineBackend); ok {
		return lines.fitsOneLine(service, account, value)
	}
	return true
}

func (b *countingOldDeletes) count() int {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.deletes
}

// A value only the old name holds is moved, read back, and the old item removed; no value is reported.
func TestClosingMovesAnOldItemAndRemovesIt(t *testing.T) {
	ctx := context.Background()
	backend := NewMemoryBackend()
	if err := olderRelease(t, backend).Credentials.Put(ctx, "cred-one", NewBearer("old-secret-value")); err != nil {
		t.Fatal(err)
	}
	events := &legacyEvents{}
	bearer, ok, err := closingServices(t, backend, events).Credentials.Get(ctx, "cred-one")
	if err != nil || !ok || bearer.Reveal() != "old-secret-value" {
		t.Fatalf("get = %v %v", ok, err)
	}
	if value, ok, _ := backend.Get(ctx, transitionNames.DelegatedCaller, "cred-one"); !ok || value != "old-secret-value" {
		t.Fatalf("the item was not moved: %v", backend.Entries())
	}
	if _, ok, _ := backend.Get(ctx, KeyringServiceDelegatedCaller, "cred-one"); ok {
		t.Fatalf("the old item must be removed once moved: %v", backend.Entries())
	}
	if got := strings.Join(events.steps(), ","); got != "moved,legacy_removed" {
		t.Fatalf("steps = %s", got)
	}
	for _, event := range events.events {
		if strings.Contains(event.Service+event.OldService+event.Account+event.Code+event.Printed, "secret") {
			t.Fatalf("a report carried the value: %+v", event)
		}
	}
}

// With the value under both names (a transition wrote both), a read uses the new one and removes the old item,
// once per process: later reads ask the store for no further removal.
func TestClosingRemovesTheOldCopyOncePerProcess(t *testing.T) {
	ctx := context.Background()
	backend := &countingOldDeletes{NativeBackend: NewMemoryBackend()}
	if err := transitionServices(t, backend, &legacyEvents{}).Credentials.Put(ctx, "cred-one", NewBearer("v1")); err != nil {
		t.Fatal(err)
	}
	events := &legacyEvents{}
	closing := closingServices(t, backend, events)
	for i := 0; i < 3; i++ {
		if bearer, ok, err := closing.Credentials.Get(ctx, "cred-one"); err != nil || !ok || bearer.Reveal() != "v1" {
			t.Fatalf("read %d = %v %v", i, ok, err)
		}
	}
	if _, ok, _ := backend.Get(ctx, KeyringServiceDelegatedCaller, "cred-one"); ok {
		t.Fatalf("the old copy must be removed: %v", backend.NativeBackend.(*MemoryBackend).Entries())
	}
	if got := backend.count(); got != 1 {
		t.Fatalf("old-name removals = %d, want 1 in a process", got)
	}
	if got := strings.Join(events.steps(), ","); got != "legacy_removed" {
		t.Fatalf("steps = %s", got)
	}
}

// The reviewer's case: a refreshed value is written to the new name only, the old copy's removal fails, and the
// next reads, in this process and the next, keep the refreshed value: a stale old value never overwrites it.
func TestClosingKeepsTheNewValueWhenTheOldCopyCannotBeRemoved(t *testing.T) {
	ctx := context.Background()
	backend := &countingOldDeletes{NativeBackend: NewMemoryBackend(), refuse: true}
	if err := transitionServices(t, backend, &legacyEvents{}).Credentials.Put(ctx, "cred-one", NewBearer("spent")); err != nil {
		t.Fatal(err)
	}
	events := &legacyEvents{}
	closing := closingServices(t, backend, events)
	if err := closing.Credentials.Put(ctx, "cred-one", NewBearer("refreshed")); err != nil {
		t.Fatal(err)
	}
	if value, ok, _ := backend.Get(ctx, KeyringServiceDelegatedCaller, "cred-one"); !ok || value != "spent" {
		t.Fatalf("a closing write must reach the new name only: %q %v", value, ok)
	}
	for i := 0; i < 2; i++ {
		if bearer, ok, err := closing.Credentials.Get(ctx, "cred-one"); err != nil || !ok || bearer.Reveal() != "refreshed" {
			t.Fatalf("read %d kept %q, want the refreshed value: %v %v", i, bearer.Reveal(), ok, err)
		}
	}
	if got := strings.Join(events.steps(), ","); got != "legacy_remove_failed" {
		t.Fatalf("steps = %s, want one failed removal", got)
	}
	// The next process tries the removal again, and still reads the refreshed value.
	next := closingServices(t, backend, events)
	if bearer, ok, err := next.Credentials.Get(ctx, "cred-one"); err != nil || !ok || bearer.Reveal() != "refreshed" {
		t.Fatalf("next process kept %q: %v %v", bearer.Reveal(), ok, err)
	}
	if value, ok, _ := backend.NativeBackend.Get(ctx, transitionNames.DelegatedCaller, "cred-one"); !ok || value != "refreshed" {
		t.Fatalf("the stale old value overwrote the new one: %q", value)
	}
}

// A move the store refuses leaves the old item in place and in use; nothing is removed.
func TestClosingRemovesNothingWhenTheMoveFails(t *testing.T) {
	ctx := context.Background()
	backend := &refusingNewNames{NativeBackend: NewMemoryBackend()}
	if err := olderRelease(t, backend.NativeBackend).Credentials.Put(ctx, "cred-one", NewBearer("old-value")); err != nil {
		t.Fatal(err)
	}
	events := &legacyEvents{}
	bearer, ok, err := closingServices(t, backend, events).Credentials.Get(ctx, "cred-one")
	if err != nil || !ok || bearer.Reveal() != "old-value" {
		t.Fatalf("get = %v %v", ok, err)
	}
	if value, ok, _ := backend.NativeBackend.Get(ctx, KeyringServiceDelegatedCaller, "cred-one"); !ok || value != "old-value" {
		t.Fatalf("a failed move must leave the old item: %q %v", value, ok)
	}
	if got := strings.Join(events.steps(), ","); got != "move_failed" {
		t.Fatalf("steps = %s", got)
	}
}

// Removing a credential in the closing mode removes it under both names.
func TestClosingRemovesBothNames(t *testing.T) {
	ctx := context.Background()
	backend := NewMemoryBackend()
	if err := transitionServices(t, backend, &legacyEvents{}).Credentials.Put(ctx, "cred-one", NewBearer("v1")); err != nil {
		t.Fatal(err)
	}
	if _, err := closingServices(t, backend, &legacyEvents{}).Credentials.Remove(ctx, "cred-one"); err != nil {
		t.Fatal(err)
	}
	for _, service := range []string{transitionNames.DelegatedCaller, KeyringServiceDelegatedCaller} {
		if _, ok, _ := backend.Get(ctx, service, "cred-one"); ok {
			t.Fatalf("%s still holds it: %v", service, backend.Entries())
		}
	}
}

// A transition release can still read what the closing release wrote: the rollback that stays safe.
func TestATransitionReleaseReadsWhatTheClosingReleaseWrote(t *testing.T) {
	ctx := context.Background()
	backend := NewMemoryBackend()
	if err := closingServices(t, backend, &legacyEvents{}).Credentials.Put(ctx, "cred-one", NewBearer("closing")); err != nil {
		t.Fatal(err)
	}
	if bearer, ok, err := transitionServices(t, backend, &legacyEvents{}).Credentials.Get(ctx, "cred-one"); err != nil || !ok || bearer.Reveal() != "closing" {
		t.Fatalf("a transition release read %q: %v %v", bearer.Reveal(), ok, err)
	}
}
