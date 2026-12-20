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
	if removed, err := f.services.OAuthProfileSessions.RemoveUnfinishedWrite(context.Background(), f.profile.Name, find(t, f)); err != nil || removed != 3 {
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
