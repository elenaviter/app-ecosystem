// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// A dump-keychain excerpt shaped as security prints it without -d: generic
// and internet passwords, quoted and hex attributes, octal escapes, <NULL>.
const keychainDump = `keychain: "/Users/someone/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    0x00000007 <blob>="svc-a"
    "acct"<blob>="card-1.profile"
    "svce"<blob>="svc-a"
keychain: "/Users/someone/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    "acct"<blob>=0x636172642D32  "card-2"
    "svce"<blob>="svc-a"
keychain: "/Users/someone/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    "acct"<blob>="other\134app"
    "svce"<blob>="svc-b"
keychain: "/Users/someone/Library/Keychains/login.keychain-db"
version: 512
class: "inet"
attributes:
    "acct"<blob>="web-user"
    "svce"<blob>="svc-a"
keychain: "/Users/someone/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    "acct"<blob>=<NULL>
    "svce"<blob>="svc-a"
keychain: "/Users/someone/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    "acct"<blob>="card\0563"
    "svce"<blob>="svc-a"
keychain: "/Users/someone/Library/Keychains/login.keychain-db"
version: 512
class: "genp"
attributes:
    "acct"<blob>="card-1.profile"
    "svce"<blob>="svc-a"
`

func TestKeychainAccountsKeepsOnlyTheServicesGenericPasswords(t *testing.T) {
	got, err := keychainAccounts(keychainDump, "svc-a")
	if err != nil {
		t.Fatal(err)
	}
	// card-1.profile once (it appears twice), card-2 from hex, card.3 from an
	// octal escape; never the internet password, the <NULL> account or svc-b's.
	if want := []string{"card-1.profile", "card-2", "card.3"}; !slices.Equal(got, want) {
		t.Fatalf("got %q, want %q", got, want)
	}
	if got, _ := keychainAccounts(keychainDump, "svc-b"); !slices.Equal(got, []string{`other\app`}) {
		t.Fatalf("svc-b: %q", got)
	}
	if got, _ := keychainAccounts(keychainDump, "svc-none"); len(got) != 0 {
		t.Fatalf("no such service: %q", got)
	}
}

func TestMemoryBackendListsOneServicesAccounts(t *testing.T) {
	ctx := context.Background()
	backend := NewMemoryBackend()
	for _, kv := range [][3]string{{"svc-a", "b", "1"}, {"svc-a", "a", "2"}, {"svc-b", "c", "3"}} {
		if err := backend.Set(ctx, kv[0], kv[1], kv[2]); err != nil {
			t.Fatal(err)
		}
	}
	got, err := ListNativeAccounts(ctx, backend, "svc-a")
	if err != nil || !slices.Equal(got, []string{"a", "b"}) {
		t.Fatal(got, err)
	}
}

// notLister is a NativeBackend without List.
type notLister struct{ NativeBackend }

func TestABackendWithoutListIsRefusedByCode(t *testing.T) {
	_, err := ListNativeAccounts(context.Background(), notLister{NewMemoryBackend()}, "svc-a")
	var coded *nativeSecretError
	if !errors.As(err, &coded) || coded.code != "native_list_unsupported" {
		t.Fatal(err)
	}
}

func TestAnUnreadableDumpIsAnErrorNotAShortList(t *testing.T) {
	huge := keychainDump + "    \"acct\"<blob>=\"" + strings.Repeat("x", 5*1024*1024) + "\"\n"
	if got, err := keychainAccounts(huge, "svc-a"); err == nil {
		t.Fatalf("a line past the cap gave %q and no error", got)
	}
}

// The listing names what the store wrote: on a macos-security-tool root that
// is the suffixed service, and during a transition the old name too. A chunked
// value's chunks are counted for their ref; a chunk whose ref is gone is named.
func TestStoredAccountsListsTheNamesTheSelectedStoreWrote(t *testing.T) {
	root := t.TempDir()
	writeSelection(t, root, selectedDocument)
	backend := newLineBackend() // the security tool's one-line limit, so the large value is chunked
	old := CredentialServiceNames{DelegatedCaller: "example.old-delegated", OAuthProfile: "example.old-oauth"}
	services := BuildCallerServices(NewStatePaths(root), WithNativeBackend(backend), withPlatform("darwin"),
		WithCredentialLockDir(filepath.Join(root, "locks")), WithLegacyCredentialServiceNames(old, nil))
	ctx := context.Background()
	const small, large = "0123456789abcdef0123456789abcdef", "fedcba9876543210fedcba9876543210"
	if err := services.OAuthProfileSessions.credentials.Put(ctx, small,
		NewOAuthTokenSetForTest("access-1", "refresh-1", 0, "mcp:tools", strPtr("acc_1"), strPtr("agent"))); err != nil {
		t.Fatal(err)
	}
	if err := services.OAuthProfileSessions.credentials.Put(ctx, large,
		NewOAuthTokenSetForTest(strings.Repeat("a", 6000), "refresh-2", 0, "mcp:tools", strPtr("acc_1"), strPtr("agent"))); err != nil {
		t.Fatal(err)
	}
	stray := chunkKey("a-ref-long-gone", strings.Repeat("0", 32), 0)
	if err := backend.Set(ctx, KeyringServiceOAuthProfile+SecurityToolServiceSuffix, stray, "x"); err != nil {
		t.Fatal(err)
	}
	if err := backend.Set(ctx, old.OAuthProfile+SecurityToolServiceSuffix, "11111111111111111111111111111111", "{}"); err != nil {
		t.Fatal(err)
	}
	listed, err := services.OAuthProfileSessions.credentials.StoredAccounts(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if len(listed) != 2 {
		t.Fatalf("listed %+v", listed)
	}
	current, legacy := listed[0], listed[1]
	if current.Service != KeyringServiceOAuthProfile+SecurityToolServiceSuffix || current.Legacy ||
		!slices.Contains(current.Refs, small) || !slices.Contains(current.Refs, large) ||
		current.Chunks == 0 || !slices.Equal(current.OrphanChunks, []string{stray}) {
		t.Fatalf("current %+v", current)
	}
	for _, ref := range current.Refs {
		if _, isChunk := chunkOwner(ref); isChunk {
			t.Fatalf("a chunk listed as a ref: %s", ref)
		}
	}
	if legacy.Service != old.OAuthProfile+SecurityToolServiceSuffix || !legacy.Legacy ||
		!slices.Contains(legacy.Refs, "11111111111111111111111111111111") {
		t.Fatalf("legacy %+v", legacy)
	}
	if len(current.MultiGenerationRefs) != 0 {
		t.Fatalf("one write per ref left one generation each, got %v", current.MultiGenerationRefs)
	}
	// A failed write leaves its generation's chunks under a listed ref: the ref then carries two generations,
	// which the listing names without reading the manifest that says which one is live.
	left := chunkKey(large, strings.Repeat("f", 32), 0)
	if err := backend.Set(ctx, KeyringServiceOAuthProfile+SecurityToolServiceSuffix, left, "x"); err != nil {
		t.Fatal(err)
	}
	again, err := services.OAuthProfileSessions.credentials.StoredAccounts(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(again[0].MultiGenerationRefs, []string{large}) || again[0].Chunks != current.Chunks+1 ||
		!slices.Equal(again[0].OrphanChunks, []string{stray}) {
		t.Fatalf("after a failed write's chunk: %+v", again[0])
	}
}

func TestANamespaceListsAndRemovesByNameOnly(t *testing.T) {
	ctx := context.Background()
	backend := newLineBackend()
	values, err := newNativeValueStore("svc-n", backend, "darwin")
	if err != nil {
		t.Fatal(err)
	}
	if err := values.replaceOwn(ctx, "ref-big", strings.Repeat("v", 6000)); err != nil {
		t.Fatal(err)
	}
	if err := values.replaceOwn(ctx, "ref-small", "v"); err != nil {
		t.Fatal(err)
	}
	stray := chunkKey("gone", strings.Repeat("1", 32), 0)
	if err := backend.Set(ctx, "svc-n", stray, "x"); err != nil {
		t.Fatal(err)
	}
	namespace, err := OpenNativeNamespace("svc-n", WithNativeBackend(backend), withPlatform("darwin"))
	if err != nil {
		t.Fatal(err)
	}
	listed, err := namespace.StoredAccounts(ctx)
	if err != nil || !slices.Equal(listed.Refs, []string{"ref-big", "ref-small"}) || listed.Chunks == 0 ||
		!slices.Equal(listed.OrphanChunks, []string{stray}) {
		t.Fatalf("%+v %v", listed, err)
	}
	if _, err := namespace.Remove(ctx, stray); err == nil {
		t.Fatal("Remove took a chunk name")
	}
	if _, err := namespace.RemoveOrphanChunk(ctx, "ref-small"); err == nil {
		t.Fatal("RemoveOrphanChunk took a ref")
	}
	reads := &countingReads{lineBackend: backend}
	namespace, _ = OpenNativeNamespace("svc-n", WithNativeBackend(reads), withPlatform("darwin"))
	if ok, err := namespace.Remove(ctx, "ref-big"); !ok || err != nil {
		t.Fatal(ok, err)
	}
	if reads.gets != 0 {
		t.Fatalf("Remove read %d values; it must remove by name only", reads.gets)
	}
	if ok, err := namespace.RemoveOrphanChunk(ctx, stray); !ok || err != nil {
		t.Fatal(ok, err)
	}
	after, _ := namespace.StoredAccounts(ctx)
	if !slices.Equal(after.Refs, []string{"ref-small"}) || after.Chunks != 0 || len(after.OrphanChunks) != 0 {
		t.Fatalf("after %+v", after)
	}
}

func TestALockedStoreIsNotListed(t *testing.T) {
	backend := NewMemoryBackend()
	backend.State = LockLocked
	namespace, err := OpenNativeNamespace("svc-n", WithNativeBackend(backend), withPlatform("linux"))
	if err != nil {
		t.Fatal(err)
	}
	_, err = namespace.StoredAccounts(context.Background())
	var coded *nativeSecretError
	if !errors.As(err, &coded) || coded.code != "native_secret_store_locked" {
		t.Fatalf("a locked store: %v", err)
	}
}

// countingReads counts value reads: a removal must make none.
type countingReads struct {
	*lineBackend
	gets int
}

func (c *countingReads) Get(ctx context.Context, service, account string) (string, bool, error) {
	c.gets++
	return c.lineBackend.Get(ctx, service, account)
}
