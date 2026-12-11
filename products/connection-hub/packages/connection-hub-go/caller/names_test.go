// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"
)

var rejectedNames = []string{
	"", "   ", "../x", "..", ".", "/abs/path", "a/b", `a\b`, "a\x00b", "x\x00", "-x", ".hidden",
	strings.Repeat("x", 65), "a b", "é",
}

// snapshot lists every path under root, with its mode.
func snapshot(t *testing.T, root string) []string {
	t.Helper()
	var entries []string
	_ = filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		info, _ := entry.Info()
		entries = append(entries, path+" "+info.Mode().String())
		return nil
	})
	sort.Strings(entries)
	return entries
}

// TestRejectedNamesTouchNothing: every entry point that takes a profile name
// refuses a name ValidateName rejects before any file, directory or lock is
// made, under the state root or beside it.
func TestRejectedNamesTouchNothing(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+30)
	root := filepath.Dir(f.services.Paths.Root) // the temp dir holding the state root and the lock dir
	before := snapshot(t, root)
	ctx := context.Background()
	sessions := f.services.OAuthProfileSessions
	entryPoints := map[string]func(string) error{
		"AccessToken":        func(n string) error { _, err := sessions.AccessToken(ctx, n); return err },
		"RefreshAccessToken": func(n string) error { _, err := sessions.RefreshAccessToken(ctx, n); return err },
		"AccessTokenExpiry": func(n string) error {
			_, err := sessions.AccessTokenExpiry(ctx, n, NewBearer("x"))
			return err
		},
		"ResolveProfileBearer": func(n string) error { _, err := f.services.ResolveProfileBearer(ctx, n); return err },
		"ConnectProfileTools":  func(n string) error { _, err := f.services.ConnectProfileTools(ctx, n); return err },
		"Profiles.Get":         func(n string) error { _, err := f.services.Profiles.Get(ctx, n); return err },
		"Profiles.Require":     func(n string) error { _, err := f.services.Profiles.Require(ctx, n); return err },
		"Profiles.Remove":      func(n string) error { _, err := f.services.Profiles.Remove(ctx, n); return err },
		"Profiles.Add": func(n string) error {
			profile := f.profile
			profile.Name = n
			return f.services.Profiles.Add(ctx, profile)
		},
		"Profiles.Update": func(n string) error {
			profile := f.profile
			profile.Name = n
			return f.services.Profiles.Update(ctx, profile)
		},
		"refreshSlot": func(n string) error { _, err := sessions.refreshSlot(ctx, n); return err },
	}
	for entry, call := range entryPoints {
		for _, name := range rejectedNames {
			if err := call(name); CodeOf(err) != "invalid_name" {
				t.Errorf("%s(%q): want invalid_name, got %v", entry, name, err)
			}
		}
	}
	if after := snapshot(t, root); !reflect.DeepEqual(before, after) {
		t.Fatalf("a rejected name changed the filesystem\nbefore: %v\nafter:  %v", before, after)
	}
	if f.hub.formCount() != 0 {
		t.Fatalf("a rejected name reached the token endpoint")
	}
	// The non-canonical spelling of a valid name is refused where a canonical
	// name is required, rather than used for a path.
	if _, err := sessions.refreshSlot(ctx, " card "); CodeOf(err) != "invalid_name" {
		t.Fatalf("refreshSlot took a non-canonical name: %v", err)
	}
}

// TestAlternateSpellingsShareOneLock: the spellings Python's validate_name
// accepts for one profile (surrounding whitespace) resolve to the same lock
// and pending key, and refreshes through them run one at a time.
func TestAlternateSpellingsShareOneLock(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+3600)
	f.hub.tokenDelay = 150 * time.Millisecond
	ctx := context.Background()
	sessions := f.services.OAuthProfileSessions
	spellings := []string{"card", "  card  ", "\tcard\n", "card　"}
	var wg sync.WaitGroup
	errs := make([]error, len(spellings))
	for index, spelling := range spellings {
		wg.Add(1)
		go func(index int, spelling string) {
			defer wg.Done()
			_, errs[index] = sessions.RefreshAccessToken(ctx, spelling)
		}(index, spelling)
	}
	wg.Wait()
	for index, err := range errs {
		if err != nil {
			t.Fatalf("refresh through %q: %v", spellings[index], err)
		}
	}
	if got := f.hub.maxInflight.Load(); got != 1 {
		t.Fatalf("%d refreshes of one profile ran at once through different spellings", got)
	}
	if f.hub.formCount() != len(spellings) {
		t.Fatalf("%d refreshes for %d forced calls", f.hub.formCount(), len(spellings))
	}
	locks, _ := filepath.Glob(filepath.Join(f.services.Paths.Root, "*.oauth.refresh.lock"))
	if len(locks) != 1 || filepath.Base(locks[0]) != "profiles.json.card.oauth.refresh.lock" {
		t.Fatalf("refresh locks: %v", locks)
	}
	bearer, err := f.services.ResolveProfileBearer(ctx, " card ")
	if err != nil || bearer.Reveal() != f.stored(t).accessToken {
		t.Fatalf("a padded spelling resolved a different bearer: %v", err)
	}
	if _, err := os.Stat(filepath.Join(f.services.Paths.Root, "profiles.json. card .oauth.refresh.lock")); err == nil {
		t.Fatalf("a lock was made under the padded spelling")
	}
}
