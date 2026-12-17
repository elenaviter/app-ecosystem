// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
	"slices"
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
	got := keychainAccounts(keychainDump, "svc-a")
	// card-1.profile once (it appears twice), card-2 from hex, card.3 from an
	// octal escape; never the internet password, the <NULL> account or svc-b's.
	if want := []string{"card-1.profile", "card-2", "card.3"}; !slices.Equal(got, want) {
		t.Fatalf("got %q, want %q", got, want)
	}
	if got := keychainAccounts(keychainDump, "svc-b"); !slices.Equal(got, []string{`other\app`}) {
		t.Fatalf("svc-b: %q", got)
	}
	if got := keychainAccounts(keychainDump, "svc-none"); len(got) != 0 {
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
