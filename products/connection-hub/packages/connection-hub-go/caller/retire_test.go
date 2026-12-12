// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// stallingBackend is a native store that does not answer a read while
// stalled, the way a locked store waiting for a prompt nobody sees does, and
// can refuse writes.
type stallingBackend struct {
	*MemoryBackend
	stalled     atomic.Bool
	refuseSet   atomic.Bool
	abandoned   atomic.Int32
	readStarted chan struct{}
}

func (b *stallingBackend) Get(ctx context.Context, service, account string) (string, bool, error) {
	if b.stalled.Load() {
		select {
		case b.readStarted <- struct{}{}:
		default:
		}
		<-ctx.Done()
		b.abandoned.Add(1)
		return "", false, ctx.Err()
	}
	return b.MemoryBackend.Get(ctx, service, account)
}

func (b *stallingBackend) Set(ctx context.Context, service, account, value string) error {
	if b.refuseSet.Load() {
		return errors.New("the store refused the write")
	}
	return b.MemoryBackend.Set(ctx, service, account, value)
}

func stallingFixture(t *testing.T) (*sessionFixture, *stallingBackend) {
	t.Helper()
	f := newSessionFixture(t, time.Now().Unix()+3600)
	backend := &stallingBackend{MemoryBackend: f.backend, readStarted: make(chan struct{}, 1)}
	f.services.OAuthProfileSessions.credentials = newOAuthCredentialStore(KeyringServiceOAuthProfile, "oauth_profile", backend, "linux")
	previous := custodyDeadline
	custodyDeadline = 50 * time.Millisecond
	t.Cleanup(func() { custodyDeadline = previous })
	return f, backend
}

func TestCustodyReadsGiveUpAtTheDeadline(t *testing.T) {
	f, backend := stallingFixture(t)
	backend.stalled.Store(true)
	ctx := context.Background()
	sessions := f.services.OAuthProfileSessions
	check := func(label string, err error, message string) {
		t.Helper()
		e, ok := AsError(err)
		if !ok || e.Code != "oauth_credential_custody_timeout" || e.Message != message {
			t.Errorf("%s: got %v", label, err)
		}
	}
	_, err := sessions.CredentialPresentBounded(ctx, f.profile)
	check("CredentialPresentBounded", err, custodyTimeoutOneShot)
	_, err = f.services.RetireRevoked(ctx, f.profile.Name, "acc_42")
	check("RetireRevoked", err, custodyTimeoutOneShot)
	_, err = sessions.AccessToken(ctx, f.profile.Name)
	check("AccessToken", err, custodyTimeoutRead)
	_, err = f.services.ProbeProfile(ctx, f.profile.Name)
	check("ProbeProfile", err, custodyTimeoutRead)
	// Each abandoned read was stopped, not left waiting.
	deadline := time.Now().Add(2 * time.Second)
	for backend.abandoned.Load() < 4 && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	if got := backend.abandoned.Load(); got != 4 {
		t.Errorf("abandoned reads stopped: %d, want 4", got)
	}
	// The record is untouched: a timeout never removes it.
	if _, err := f.services.Profiles.Require(ctx, f.profile.Name); err != nil {
		t.Errorf("the profile was removed: %v", err)
	}
	backend.stalled.Store(false)
	if present, err := sessions.CredentialPresentBounded(ctx, f.profile); err != nil || !present {
		t.Errorf("after the store answers again: %v, %v", present, err)
	}
}

func TestCustodyReadReturnsWhenTheCallerCancels(t *testing.T) {
	f, backend := stallingFixture(t)
	custodyDeadline = time.Minute
	backend.stalled.Store(true)
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		<-backend.readStarted
		cancel()
	}()
	if _, err := f.services.OAuthProfileSessions.CredentialPresentBounded(ctx, f.profile); !errors.Is(err, context.Canceled) {
		t.Fatalf("got %v", err)
	}
}

func TestCredentialPresentBoundedNeverReturnsTheValue(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+3600)
	present, err := f.services.OAuthProfileSessions.CredentialPresentBounded(context.Background(), f.profile)
	if err != nil || !present {
		t.Fatalf("got %v, %v", present, err)
	}
}

// disconnectFixture is the fixture state of the disconnect case: a signed-in
// "relay" profile, against the fake authorization server.
func disconnectFixture(t *testing.T) (*flowRun, *fakeAuthorizationServer) {
	t.Helper()
	var fixture profileOperationsFixture
	loadFixture(t, "profile_operations.json", &fixture)
	for _, c := range fixture.Operations {
		if c.Name == "disconnect" {
			fake := newFakeAuthorizationServer(t)
			run := newFlowRun(t)
			writeState(t, run, fake, c.Before)
			fake.use(flowScenario{})
			return run, fake
		}
	}
	t.Fatal("no disconnect case")
	return nil, nil
}

func TestDisconnectPutsTheCredentialBackWhenTheRecordCannotBeRemoved(t *testing.T) {
	run, fake := disconnectFixture(t)
	before := run.keyring(t)
	lock := filepath.Join(run.root, "profiles.json.lock")
	// After the server revoked the Card, the state lock becomes a symbolic
	// link, so removing the record fails.
	fake.afterRevoke = func() {
		_ = os.Remove(lock)
		if err := os.Symlink(filepath.Join(run.root, "elsewhere"), lock); err != nil {
			t.Error(err)
		}
	}
	_, err := run.services.Disconnect(context.Background(), "relay", DisconnectOptions{})
	if CodeOf(err) != "state_symlink_rejected" {
		t.Fatalf("got %v", err)
	}
	if after := run.keyring(t); !jsonEqual(before, after) {
		t.Errorf("credential records %v, want them restored to %v", after, before)
	}
}

func TestDisconnectRollbackFailureIsNamed(t *testing.T) {
	run, fake := disconnectFixture(t)
	backend := &stallingBackend{MemoryBackend: run.backend, readStarted: make(chan struct{}, 1)}
	run.services.OAuthProfileSessions.credentials = newOAuthCredentialStore(KeyringServiceOAuthProfile, "oauth_profile", backend, "linux")
	lock := filepath.Join(run.root, "profiles.json.lock")
	fake.afterRevoke = func() {
		_ = os.Remove(lock)
		_ = os.Symlink(filepath.Join(run.root, "elsewhere"), lock)
		backend.refuseSet.Store(true)
	}
	_, err := run.services.Disconnect(context.Background(), "relay", DisconnectOptions{})
	e, ok := AsError(err)
	if !ok || e.Code != "oauth_profile_store_rollback_failed" ||
		e.Message != "The OAuth profile removal failed and its previous credential could not be restored." {
		t.Fatalf("got %v", err)
	}
}

func TestRemoveMatchingRefusesANonCanonicalName(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+3600)
	profile := f.profile
	profile.Name = " card"
	if _, err := f.services.Profiles.RemoveMatching(context.Background(), profile); CodeOf(err) != "invalid_name" {
		t.Fatalf("got %v", err)
	}
}

// replaceBySignIn does what another process does when it forgets the profile
// and signs in again under the same name: the old credential and record go,
// and a new record names a new credential. It returns the new record.
func replaceBySignIn(t *testing.T, run *flowRun, old CallerProfile) CallerProfile {
	t.Helper()
	ctx := context.Background()
	sessions := run.services.OAuthProfileSessions
	token, held, err := sessions.credentials.Get(ctx, old.CredentialRef)
	if err != nil || !held {
		t.Fatalf("the old credential: %v, %v", held, err)
	}
	if _, err := sessions.credentials.Remove(ctx, old.CredentialRef); err != nil {
		t.Fatal(err)
	}
	if _, err := run.services.Profiles.Remove(ctx, old.Name); err != nil {
		t.Fatal(err)
	}
	replacement := old
	replacement.CredentialRef = "9a8b7c6d5e4f40312a1b2c3d4e5f6a7b"
	if err := sessions.credentials.Put(ctx, replacement.CredentialRef, token); err != nil {
		t.Fatal(err)
	}
	if err := run.services.Profiles.Add(ctx, replacement); err != nil {
		t.Fatal(err)
	}
	return replacement
}

func fakeRequests(fake *fakeAuthorizationServer) []flowRequest {
	fake.mu.Lock()
	defer fake.mu.Unlock()
	return append([]flowRequest(nil), fake.requests...)
}

// W279 (a): Disconnect read the record, and before it took that record's
// credential lock another process forgot the profile and signed in again
// under the same name. The replacement holds a different credential lock, so
// only the read under the lock can see it: nothing is revoked (no request at
// all reaches the server), and the new record and its credential stay.
func TestDisconnectRefusesARecordReplacedBeforeTheLock(t *testing.T) {
	run, fake := disconnectFixture(t)
	ctx := context.Background()
	read, err := run.services.Profiles.Require(ctx, "relay")
	if err != nil {
		t.Fatal(err)
	}
	replacement := replaceBySignIn(t, run, read)
	keyringBefore := run.keyring(t)
	_, err = run.services.OAuthProfileSessions.revokeAndRetire(ctx, read)
	e, ok := AsError(err)
	if !ok || e.Code != "profile_changed" || e.Message !=
		"Caller profile 'relay' changed while it was being disconnected; nothing was revoked or removed." {
		t.Fatalf("got %v", err)
	}
	if requests := fakeRequests(fake); len(requests) != 0 {
		t.Errorf("requests sent: %v, want none", requests)
	}
	current, err := run.services.Profiles.Require(ctx, "relay")
	if err != nil || !current.equal(replacement) {
		t.Errorf("the new record: %+v, %v", current, err)
	}
	if after := run.keyring(t); !jsonEqual(keyringBefore, after) {
		t.Errorf("credential records %v, want %v", after, keyringBefore)
	}
}

// W279 (a), through Disconnect: the replacement is made concurrently, in the
// window between Disconnect's read and its credential lock.
func TestDisconnectRefusesAConcurrentReplacement(t *testing.T) {
	run, fake := disconnectFixture(t)
	ctx := context.Background()
	sessions := run.services.OAuthProfileSessions
	read, err := run.services.Profiles.Require(ctx, "relay")
	if err != nil {
		t.Fatal(err)
	}
	inWindow, replaced := make(chan struct{}), make(chan struct{})
	var once sync.Once
	sessions.beforeCredentialLock = func(credentialRef string) {
		once.Do(func() {
			close(inWindow)
			<-replaced
		})
	}
	done := make(chan error, 1)
	go func() {
		_, err := run.services.Disconnect(ctx, "relay", DisconnectOptions{})
		done <- err
	}()
	<-inWindow
	replacement := replaceBySignIn(t, run, read)
	keyringBefore := run.keyring(t)
	close(replaced)
	err = <-done
	if CodeOf(err) != "profile_changed" {
		t.Fatalf("got %v", err)
	}
	if requests := fakeRequests(fake); len(requests) != 0 {
		t.Errorf("requests sent: %v, want none", requests)
	}
	if current, err := run.services.Profiles.Require(ctx, "relay"); err != nil || !current.equal(replacement) {
		t.Errorf("the new record: %+v, %v", current, err)
	}
	if after := run.keyring(t); !jsonEqual(keyringBefore, after) {
		t.Errorf("credential records %v, want %v", after, keyringBefore)
	}
}

// W279 (b): a refresh commit between the read and the lock changes the record
// but not its credential. The record read under the lock is the one revoked
// and removed, so the change is no reason to refuse.
func TestDisconnectAfterARefreshCommitBeforeTheLockStillDisconnects(t *testing.T) {
	run, fake := disconnectFixture(t)
	ctx := context.Background()
	read, err := run.services.Profiles.Require(ctx, "relay")
	if err != nil {
		t.Fatal(err)
	}
	metadata := *read.OAuth
	metadata.Scope = "mcp:tools offline_access"
	refreshed, err := read.withOAuthReplaced(metadata, "2026-12-12T09:31:00+00:00")
	if err != nil {
		t.Fatal(err)
	}
	if err := run.services.Profiles.Update(ctx, refreshed); err != nil {
		t.Fatal(err)
	}
	removed, err := run.services.OAuthProfileSessions.revokeAndRetire(ctx, read)
	if err != nil {
		t.Fatal(err)
	}
	if !removed.equal(refreshed) {
		t.Errorf("removed %+v, want the refreshed record %+v", removed, refreshed)
	}
	revocations := 0
	for _, request := range fakeRequests(fake) {
		if request.Path == "/oauth/revoke" {
			revocations++
		}
	}
	if revocations != 1 {
		t.Errorf("revocation requests: %d, want 1", revocations)
	}
	if _, err := run.services.Profiles.Require(ctx, "relay"); CodeOf(err) != "profile_not_found" {
		t.Errorf("the record is still there: %v", err)
	}
	if after := run.keyring(t); len(after) != 0 {
		t.Errorf("credential records left: %v", after)
	}
}
