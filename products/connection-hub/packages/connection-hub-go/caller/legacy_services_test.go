// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"strings"
	"sync"
	"testing"
)

var transitionNames = CredentialServiceNames{
	DelegatedCaller: "example.connection-hub.delegated-caller",
	OAuthProfile:    "example.connection-hub.oauth-profile",
}

type legacyEvents struct {
	mu     sync.Mutex
	events []LegacyCredentialEvent
}

func (l *legacyEvents) report(event LegacyCredentialEvent) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.events = append(l.events, event)
}

func (l *legacyEvents) steps() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	var steps []string
	for _, event := range l.events {
		steps = append(steps, event.Step)
	}
	return steps
}

func transitionServices(t *testing.T, backend NativeBackend, events *legacyEvents) *CallerServices {
	t.Helper()
	return BuildCallerServices(NewStatePaths(t.TempDir()), WithNativeBackend(backend), withPlatform("linux"),
		WithCredentialServiceNames(transitionNames), WithLegacyCredentialServiceNames(CredentialServiceNames{}, events.report))
}

func olderRelease(t *testing.T, backend NativeBackend) *CallerServices {
	t.Helper()
	return BuildCallerServices(NewStatePaths(t.TempDir()), WithNativeBackend(backend), withPlatform("linux"))
}

// A bearer an older release stored is found by the new release, moved to the
// new name and read back there, without a value in the report.
func TestTransitionMovesAnOldItemOnFirstRead(t *testing.T) {
	ctx := context.Background()
	backend := NewMemoryBackend()
	if err := olderRelease(t, backend).Credentials.Put(ctx, "cred-one", NewBearer("old-secret-value")); err != nil {
		t.Fatal(err)
	}
	events := &legacyEvents{}
	bearer, ok, err := transitionServices(t, backend, events).Credentials.Get(ctx, "cred-one")
	if err != nil || !ok || bearer.Reveal() != "old-secret-value" {
		t.Fatalf("get = %v %v", ok, err)
	}
	if value, ok, _ := backend.Get(ctx, transitionNames.DelegatedCaller, "cred-one"); !ok || value != "old-secret-value" {
		t.Fatalf("the item was not moved to the new name: %v", backend.Entries())
	}
	if _, ok, _ := backend.Get(ctx, KeyringServiceDelegatedCaller, "cred-one"); !ok {
		t.Fatal("the old item must stay until the transition ends")
	}
	if got := strings.Join(events.steps(), ","); got != "moved" {
		t.Fatalf("steps = %s", got)
	}
	for _, event := range events.events {
		if strings.Contains(event.Service+event.OldService+event.Account+event.Code, "secret") {
			t.Fatalf("a report carried the value: %+v", event)
		}
		if event.Service != transitionNames.DelegatedCaller || event.OldService != KeyringServiceDelegatedCaller || event.Account != "cred-one" {
			t.Fatalf("report = %+v", event)
		}
	}
	// A second read finds it under the new name and moves nothing.
	if _, ok, err := transitionServices(t, backend, events).Credentials.Get(ctx, "cred-one"); err != nil || !ok {
		t.Fatalf("second get = %v %v", ok, err)
	}
	if got := strings.Join(events.steps(), ","); got != "moved" {
		t.Fatalf("a second read moved again: %s", got)
	}
}

// A value the new release writes (a refreshed token) reaches the old name too,
// so a rollback to an older release reads the current value, not a spent one.
func TestTransitionWritesKeepRollbackCurrent(t *testing.T) {
	ctx := context.Background()
	backend := NewMemoryBackend()
	older := olderRelease(t, backend)
	if err := older.Credentials.Put(ctx, "cred-one", NewBearer("first")); err != nil {
		t.Fatal(err)
	}
	current := transitionServices(t, backend, &legacyEvents{})
	if err := current.Credentials.Put(ctx, "cred-one", NewBearer("rotated")); err != nil {
		t.Fatal(err)
	}
	for _, release := range []*CallerServices{current, older} {
		if bearer, ok, err := release.Credentials.Get(ctx, "cred-one"); err != nil || !ok || bearer.Reveal() != "rotated" {
			t.Fatalf("after a rotation each release must read the rotated value: %v %v", ok, err)
		}
	}
	if err := current.OAuthProfileSessions.credentials.Put(ctx, "0123456789abcdef0123456789abcdef", OAuthTokenSet{accessToken: "a", refreshToken: "r", TokenType: "Bearer"}); err != nil {
		t.Fatal(err)
	}
	if token, ok, err := older.OAuthProfileSessions.credentials.Get(ctx, "0123456789abcdef0123456789abcdef"); err != nil || !ok || token.refreshToken != "r" {
		t.Fatalf("the OAuth profile store must mirror too: %v %v", ok, err)
	}
}

// Removing a credential removes it under both names, so a forgotten Card's
// bearer does not stay behind under the old one.
func TestTransitionRemovesBothNames(t *testing.T) {
	ctx := context.Background()
	backend := NewMemoryBackend()
	if err := olderRelease(t, backend).Credentials.Put(ctx, "cred-one", NewBearer("value")); err != nil {
		t.Fatal(err)
	}
	current := transitionServices(t, backend, &legacyEvents{})
	if removed, err := current.Credentials.Remove(ctx, "cred-one"); err != nil || !removed {
		t.Fatalf("remove = %v %v", removed, err)
	}
	if len(backend.Entries()) != 0 {
		t.Fatalf("items left: %v", backend.Entries())
	}
}

type failingServiceBackend struct {
	*MemoryBackend
	service string
}

func (b failingServiceBackend) Set(ctx context.Context, service, account, value string) error {
	if service == b.service {
		return nativeFailure("native_store_unavailable", "set refused")
	}
	return b.MemoryBackend.Set(ctx, service, account, value)
}

func (b failingServiceBackend) Delete(ctx context.Context, service, account string) (bool, error) {
	if service == b.service {
		return false, nativeFailure("native_store_unavailable", "delete refused")
	}
	return b.MemoryBackend.Delete(ctx, service, account)
}

// A write the old name refuses still succeeds for this release, and is
// reported with its code; a removal the old name refuses is returned.
func TestTransitionReportsAFailedMirror(t *testing.T) {
	ctx := context.Background()
	backend := failingServiceBackend{MemoryBackend: NewMemoryBackend(), service: KeyringServiceDelegatedCaller}
	events := &legacyEvents{}
	current := transitionServices(t, backend, events)
	if err := current.Credentials.Put(ctx, "cred-one", NewBearer("value")); err != nil {
		t.Fatalf("a failed mirror must not fail the write: %v", err)
	}
	if got := strings.Join(events.steps(), ","); got != "mirror_failed,legacy_remove_failed" || events.events[0].Code != "native_secret_write_failed" {
		t.Fatalf("events = %+v", events.events)
	}
	if _, err := current.Credentials.Remove(ctx, "cred-one"); err == nil || legacyErrorCode(err) == "native_store_error" {
		t.Fatalf("a removal the old name refused must be returned as the store's error, got %v", err)
	}
}

// Without the option, or with old names equal to the new ones, nothing is
// mirrored: the stores read and write their own names only.
func TestNoTransitionWithoutLegacyNames(t *testing.T) {
	ctx := context.Background()
	backend := NewMemoryBackend()
	same := BuildCallerServices(NewStatePaths(t.TempDir()), WithNativeBackend(backend), withPlatform("linux"),
		WithCredentialServiceNames(transitionNames), WithLegacyCredentialServiceNames(transitionNames, nil))
	plain := BuildCallerServices(NewStatePaths(t.TempDir()), WithNativeBackend(backend), withPlatform("linux"),
		WithCredentialServiceNames(transitionNames))
	for _, services := range []*CallerServices{same, plain} {
		if err := services.Credentials.Put(ctx, "cred-one", NewBearer("value")); err != nil {
			t.Fatal(err)
		}
	}
	for key := range backend.Entries() {
		if key[0] != transitionNames.DelegatedCaller {
			t.Fatalf("wrote outside the new name: %v", backend.Entries())
		}
	}
}

// An upgrade after a rollback: the older release wrote the old name last, so
// the new release must read that value, not the one it wrote before the
// rollback (claude-dev@spark1's HOLD on #1562: it read v2, not v3).
func TestTransitionUpgradeAfterRollbackReadsTheCurrentValue(t *testing.T) {
	ctx := context.Background()
	backend := NewMemoryBackend()
	older := olderRelease(t, backend)
	if err := older.Credentials.Put(ctx, "cred-one", NewBearer("v1")); err != nil {
		t.Fatal(err)
	}
	if err := transitionServices(t, backend, &legacyEvents{}).Credentials.Put(ctx, "cred-one", NewBearer("v2")); err != nil {
		t.Fatal(err)
	}
	if err := older.Credentials.Put(ctx, "cred-one", NewBearer("v3")); err != nil {
		t.Fatal(err)
	}
	events := &legacyEvents{}
	upgraded := transitionServices(t, backend, events)
	if bearer, ok, err := upgraded.Credentials.Get(ctx, "cred-one"); err != nil || !ok || bearer.Reveal() != "v3" {
		t.Fatalf("after rollback and upgrade the new release must read v3, got %q %v %v", bearer.Reveal(), ok, err)
	}
	if value, _, _ := backend.Get(ctx, transitionNames.DelegatedCaller, "cred-one"); value != "v3" {
		t.Fatalf("the current value must be moved to the new name, got %q", value)
	}
	if got := strings.Join(events.steps(), ","); got != "moved" {
		t.Fatalf("steps = %s", got)
	}
	if _, _, err := upgraded.Credentials.Get(ctx, "cred-one"); err != nil || strings.Join(events.steps(), ",") != "moved" {
		t.Fatalf("equal names must not move again: %v %s", err, strings.Join(events.steps(), ","))
	}
}

type refusingSetBackend struct {
	*MemoryBackend
	service string
}

func (b refusingSetBackend) Set(ctx context.Context, service, account, value string) error {
	if service == b.service {
		return nativeFailure("native_store_unavailable", "set refused")
	}
	return b.MemoryBackend.Set(ctx, service, account, value)
}

// A write the old name refuses leaves the old item stale, so it is removed: a
// rollback then signs in again instead of using a spent token, and the new
// release does not take the stale value for a newer one.
func TestTransitionFailedMirrorRemovesTheStaleOldItem(t *testing.T) {
	ctx := context.Background()
	backend := refusingSetBackend{MemoryBackend: NewMemoryBackend(), service: KeyringServiceDelegatedCaller}
	if err := backend.MemoryBackend.Set(ctx, KeyringServiceDelegatedCaller, "cred-one", "v1"); err != nil {
		t.Fatal(err)
	}
	events := &legacyEvents{}
	current := transitionServices(t, backend, events)
	if err := current.Credentials.Put(ctx, "cred-one", NewBearer("v2")); err != nil {
		t.Fatal(err)
	}
	if _, ok, _ := backend.Get(ctx, KeyringServiceDelegatedCaller, "cred-one"); ok {
		t.Fatalf("the stale old item must be removed: %v", backend.Entries())
	}
	if bearer, ok, err := current.Credentials.Get(ctx, "cred-one"); err != nil || !ok || bearer.Reveal() != "v2" {
		t.Fatalf("the new release must keep its own value, got %q %v %v", bearer.Reveal(), ok, err)
	}
	if got := strings.Join(events.steps(), ","); got != "mirror_failed" {
		t.Fatalf("steps = %s", got)
	}
}
