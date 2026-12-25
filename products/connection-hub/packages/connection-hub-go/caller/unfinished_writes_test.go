// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"maps"
	"strings"
	"testing"
	"time"
)

const leftover, underWay = "11111111111111111111111111111111", "22222222222222222222222222222222"

// longSignIn is a profile whose credential takes several chunks, in the store
// a macOS machine has.
func longSignIn(t *testing.T) (*sessionFixture, *lineBackend) {
	t.Helper()
	f := newSessionFixture(t, time.Now().Unix()+3600)
	backend := newLineBackend()
	f.services.OAuthProfileSessions.credentials = newOAuthCredentialStore(KeyringServiceOAuthProfile, "oauth_profile", backend, "darwin")
	putLong(t, f, "a")
	return f, backend
}

func putLong(t *testing.T, f *sessionFixture, letter string) {
	t.Helper()
	token := NewOAuthTokenSetForTest(strings.Repeat(letter, 6000), "refresh-0", time.Now().Unix()+3600, "mcp:tools", strPtr("acc_42"), strPtr("agent"))
	if err := f.services.OAuthProfileSessions.credentials.Put(context.Background(), f.profile.CredentialRef, token); err != nil {
		t.Fatal(err)
	}
}

func leave(t *testing.T, backend *lineBackend, ref, generation string, count int) {
	t.Helper()
	for index := range count {
		if err := backend.Set(context.Background(), KeyringServiceOAuthProfile, chunkKey(ref, generation, index), "cGllY2U="); err != nil {
			t.Fatal(err)
		}
	}
}

func find(t *testing.T, f *sessionFixture) *UnfinishedWrites {
	t.Helper()
	found, err := f.services.OAuthProfileSessions.UnfinishedWrites(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	return found
}

// later lets the listing become old enough.
func later(f *sessionFixture) {
	f.services.OAuthProfileSessions.now = func() time.Time { return time.Now().Add(UnfinishedWriteAge + time.Second) }
}

func TestWhatAnUnfinishedWriteLeftIsRemovedAndNothingElse(t *testing.T) {
	f, backend := longSignIn(t)
	if found := find(t, f); found.Len() != 0 || found.Has(f.profile.CredentialRef) {
		t.Fatalf("a store with complete values: %d found", found.Len())
	}
	leave(t, backend, "another-ref", leftover, 2) // its ref is gone: not this method's
	before := backend.Entries()
	leave(t, backend, f.profile.CredentialRef, leftover, 3)
	found := find(t, f)
	if found.Len() != 1 || !found.Has(f.profile.CredentialRef) {
		t.Fatalf("found %d", found.Len())
	}
	later(f)
	removed, err := f.services.OAuthProfileSessions.RemoveUnfinishedWrite(context.Background(), f.profile.Name, found)
	if err != nil || removed != 3 {
		t.Fatalf("removed %d, %v", removed, err)
	}
	if !maps.Equal(backend.Entries(), before) {
		t.Error("the store is not what it was before the unfinished write")
	}
	if again, err := f.services.OAuthProfileSessions.RemoveUnfinishedWrite(context.Background(), f.profile.Name, found); err != nil || again != 0 {
		t.Errorf("a second time: %d, %v", again, err)
	}
}

func TestAWholeValueKeepsNoChunks(t *testing.T) {
	f, backend := longSignIn(t)
	token := NewOAuthTokenSetForTest("short", "refresh-0", time.Now().Unix()+3600, "mcp:tools", strPtr("acc_42"), strPtr("agent"))
	if err := f.services.OAuthProfileSessions.credentials.Put(context.Background(), f.profile.CredentialRef, token); err != nil {
		t.Fatal(err)
	}
	before := backend.Entries()
	leave(t, backend, f.profile.CredentialRef, leftover, 2)
	leave(t, backend, f.profile.CredentialRef, underWay, 1)
	found := find(t, f)
	later(f)
	if removed, err := f.services.OAuthProfileSessions.RemoveUnfinishedWrite(context.Background(), f.profile.Name, found); err != nil || removed != 3 {
		t.Fatalf("removed %d, %v", removed, err)
	}
	if !maps.Equal(backend.Entries(), before) {
		t.Error("the whole value changed")
	}
}

// Nothing goes beside a sign-in that can't be read in full: the leftovers may be what a person needs to recover it.
func TestNothingIsRemovedBesideAnIncompleteSignIn(t *testing.T) {
	damage := map[string]func(*lineBackend, *sessionFixture){
		"a chunk is missing": func(b *lineBackend, f *sessionFixture) {
			raw, _, _ := b.Get(context.Background(), KeyringServiceOAuthProfile, f.profile.CredentialRef)
			manifest, _ := parseManifest(raw)
			_, _ = b.Delete(context.Background(), KeyringServiceOAuthProfile, chunkKey(f.profile.CredentialRef, manifest.Generation, 0))
		},
		"the manifest is damaged": func(b *lineBackend, f *sessionFixture) {
			_ = b.Set(context.Background(), KeyringServiceOAuthProfile, f.profile.CredentialRef, manifestPrefix+"{}")
		},
		"the value is no sign-in": func(b *lineBackend, f *sessionFixture) {
			_ = b.Set(context.Background(), KeyringServiceOAuthProfile, f.profile.CredentialRef, "something else")
		},
	}
	for name, apply := range damage {
		t.Run(name, func(t *testing.T) {
			f, backend := longSignIn(t)
			leave(t, backend, f.profile.CredentialRef, leftover, 2)
			leave(t, backend, f.profile.CredentialRef, underWay, 2)
			found := find(t, f)
			later(f)
			apply(backend, f)
			before := backend.Entries()
			removed, err := f.services.OAuthProfileSessions.RemoveUnfinishedWrite(context.Background(), f.profile.Name, found)
			if err == nil || removed != 0 || !maps.Equal(backend.Entries(), before) {
				t.Errorf("removed %d, %v", removed, err)
			}
		})
	}
	t.Run("the sign-in is gone", func(t *testing.T) {
		f, backend := longSignIn(t)
		leave(t, backend, f.profile.CredentialRef, leftover, 2)
		found := find(t, f)
		later(f)
		_, _ = backend.Delete(context.Background(), KeyringServiceOAuthProfile, f.profile.CredentialRef)
		before := backend.Entries()
		removed, err := f.services.OAuthProfileSessions.RemoveUnfinishedWrite(context.Background(), f.profile.Name, found)
		if err != nil || removed != 0 || !maps.Equal(backend.Entries(), before) {
			t.Errorf("removed %d, %v", removed, err)
		}
	})
}

// The listing shows a write under way as a second generation. When that write finishes before the removal has the
// lock, its chunks are the live value and stay; the value it replaced is already gone.
func TestAWriteThatFinishedAfterTheListingStays(t *testing.T) {
	f, backend := longSignIn(t)
	raw, _, _ := backend.Get(context.Background(), KeyringServiceOAuthProfile, f.profile.CredentialRef)
	old, _ := parseManifest(raw)
	fixedGeneration(t, underWay)
	leave(t, backend, f.profile.CredentialRef, underWay, 2) // the listing sees these beside the live ones
	found := find(t, f)
	later(f)
	sessions := f.services.OAuthProfileSessions
	sessions.beforeCredentialLock = func(string) {
		sessions.beforeCredentialLock = nil
		putLong(t, f, "b")
	}
	removed, err := sessions.RemoveUnfinishedWrite(context.Background(), f.profile.Name, found)
	if err != nil || removed != 0 {
		t.Fatalf("removed %d, %v", removed, err)
	}
	if got := f.stored(t); got.accessToken != strings.Repeat("b", 6000) {
		t.Error("the new sign-in is not whole")
	}
	for key := range backend.Entries() {
		if strings.Contains(key[1], old.Generation) {
			t.Error("a chunk of the replaced value is left")
		}
	}
}

// While another process holds the credential's lock, nothing is read or removed.
func TestTheRemovalWaitsForAWriteUnderWay(t *testing.T) {
	f, backend := longSignIn(t)
	leave(t, backend, f.profile.CredentialRef, leftover, 2)
	found := find(t, f)
	later(f)
	before := backend.Entries()
	sessions := f.services.OAuthProfileSessions
	release, err := sessions.credentialLock(context.Background(), f.profile.CredentialRef)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	if removed, err := sessions.RemoveUnfinishedWrite(ctx, f.profile.Name, found); err == nil || removed != 0 {
		t.Errorf("removed %d, %v", removed, err)
	}
	if !maps.Equal(backend.Entries(), before) {
		t.Error("something was removed under another writer")
	}
	release()
	if removed, err := sessions.RemoveUnfinishedWrite(context.Background(), f.profile.Name, found); err != nil || removed != 2 {
		t.Errorf("after the write: removed %d, %v", removed, err)
	}
}

// hookBackend runs onManifest once, right before the next manifest is written.
type hookBackend struct {
	*lineBackend
	onManifest func()
}

func (h *hookBackend) Set(ctx context.Context, service, account, value string) error {
	if strings.HasPrefix(value, manifestPrefix) && h.onManifest != nil {
		run := h.onManifest
		h.onManifest = nil
		run()
	}
	return h.lineBackend.Set(ctx, service, account, value)
}

// Two processes move the same sign-in from its old service name, which takes no lock, and a removal runs between the
// second one's read-back and its manifest. Removing the second one's chunks there would make its rollback delete the
// sign-in, when the first one had already closed the old name. The listing is too young, so nothing goes.
func TestARemovalBetweenTwoMovesLosesNoSignIn(t *testing.T) {
	ctx := context.Background()
	f, line := longSignIn(t)
	ref := f.profile.CredentialRef
	signIn, _, err := f.services.OAuthProfileSessions.credentials.values.getOwn(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	hook := &hookBackend{lineBackend: line}
	open := func(service string) *nativeValueStore {
		store, err := newNativeValueStore(service, hook, "darwin")
		if err != nil {
			t.Fatal(err)
		}
		return store
	}
	old, first, second := open("old-name"), open(KeyringServiceOAuthProfile), open(KeyringServiceOAuthProfile)
	if _, err := first.removeOwn(ctx, ref); err != nil {
		t.Fatal(err)
	}
	if err := old.replaceOwn(ctx, ref, signIn); err != nil {
		t.Fatal(err)
	}
	hook.onManifest = func() {
		if err := first.replaceOwn(ctx, ref, signIn); err != nil {
			t.Fatal(err)
		}
		_, _ = old.removeOwn(ctx, ref)
		found := find(t, f)
		if !found.Has(ref) || found.Wait(time.Now()) <= 0 {
			t.Error("the listing does not show the second move, or says it may be removed now")
		}
		removed, err := f.services.OAuthProfileSessions.RemoveUnfinishedWrite(ctx, f.profile.Name, found)
		if e, ok := AsError(err); !ok || e.Code != "unfinished_write_too_recent" || removed != 0 {
			t.Errorf("removed %d, %v", removed, err)
		}
	}
	if err := second.replaceOwn(ctx, ref, signIn); err != nil {
		t.Fatal(err)
	}
	if got, ok, err := first.getOwn(ctx, ref); !ok || err != nil || got != signIn {
		t.Fatalf("the sign-in is lost (%v, %v)", ok, err)
	}
}
