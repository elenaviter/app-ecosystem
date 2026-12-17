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
	return transitionServicesOn(t, "linux", backend, events)
}

// transitionServicesOn is a transition on one platform. Each test starts as a new process would: no failed move remembered.
func transitionServicesOn(t *testing.T, goos string, backend NativeBackend, events *legacyEvents) *CallerServices {
	t.Helper()
	forgetFailedMoves(t)
	return BuildCallerServices(NewStatePaths(t.TempDir()), WithNativeBackend(backend), withPlatform(goos),
		WithCredentialServiceNames(transitionNames), WithLegacyCredentialServiceNames(CredentialServiceNames{}, events.report))
}

func forgetFailedMoves(t *testing.T) {
	t.Helper()
	reset := func() {
		failedMoves.Lock()
		failedMoves.steps = map[string]string{}
		failedMoves.Unlock()
	}
	reset()
	t.Cleanup(reset)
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

// refusingNewNames is a store that refuses every write and removal under the new names, as a macOS Keychain did,
// and counts what it is asked to do there.
type refusingNewNames struct {
	NativeBackend
	mu             sync.Mutex
	sets, deletes  int
	refuseSetAfter int // the writes that land before one is refused: 2 refuses a 3-chunk value's last chunk
}

func (b *refusingNewNames) newName(service string) bool {
	return service == transitionNames.DelegatedCaller || service == transitionNames.OAuthProfile
}

func (b *refusingNewNames) Set(ctx context.Context, service, account, value string) error {
	if b.newName(service) {
		b.mu.Lock()
		b.sets++
		landed := b.sets <= b.refuseSetAfter
		b.mu.Unlock()
		if !landed {
			return &storeExitError{message: "the Keychain did not store the item", code: 36, printed: "auth_failed", lineBytes: 2950}
		}
	}
	return b.NativeBackend.Set(ctx, service, account, value)
}

func (b *refusingNewNames) Delete(ctx context.Context, service, account string) (bool, error) {
	if b.newName(service) {
		b.mu.Lock()
		b.deletes++
		b.mu.Unlock()
		return false, &storeExitError{message: "the Keychain did not remove the item", code: 44, printed: "other"}
	}
	return b.NativeBackend.Delete(ctx, service, account)
}

func (b *refusingNewNames) fitsOneLine(service, account, value string) bool {
	if lines, ok := b.NativeBackend.(oneLineBackend); ok {
		return lines.fitsOneLine(service, account, value)
	}
	return true
}

// A move the store refuses is tried once in a process, reported once with its cause and exit code, and the
// old value is still used on every read; the next process tries again. On Linux a refused write; on macOS a long
// value goes as chunks, the manifest is refused and the chunks cannot be removed (native_secret_cleanup_failed),
// the case that looped twice a second.
func TestAFailedMoveIsTriedOncePerProcess(t *testing.T) {
	for _, tc := range []struct {
		goos, value, code, cause string
		backend                  *refusingNewNames
		part, cleanupCode        string
		cleanupExit              int
		cleanupPrinted           string
	}{
		{"linux", "old-value", "native_secret_write_failed", "", &refusingNewNames{NativeBackend: NewMemoryBackend()},
			"", "", 0, ""},
		{"darwin", tokenSet(5379), "native_secret_cleanup_failed", "native_secret_write_failed",
			&refusingNewNames{NativeBackend: newLineBackend(), refuseSetAfter: 2}, "chunk 3 of 3",
			"native_secret_delete_failed", 44, "other"},
	} {
		t.Run(tc.goos, func(t *testing.T) {
			ctx := context.Background()
			if err := olderRelease(t, tc.backend.NativeBackend).Credentials.Put(ctx, "cred-one", NewBearer(tc.value)); err != nil {
				t.Fatal(err)
			}
			events := &legacyEvents{}
			current := transitionServicesOn(t, tc.goos, tc.backend, events)
			for read := 0; read < 5; read++ {
				bearer, ok, err := current.Credentials.Get(ctx, "cred-one")
				if err != nil || !ok || bearer.Reveal() != tc.value {
					t.Fatalf("read %d: the old value must still be used, got ok=%v err=%v", read, ok, err)
				}
			}
			// A store rebuilt in the same process (pb builds one per command) remembers it too.
			if _, _, err := transitionServicesOnSameProcess(t, tc.goos, tc.backend, events).Credentials.Get(ctx, "cred-one"); err != nil {
				t.Fatal(err)
			}
			if got := strings.Join(events.steps(), ","); got != "move_failed" {
				t.Fatalf("a failed move must be reported once, got %s", got)
			}
			event := events.events[0]
			if event.Code != tc.code || event.Cause != tc.cause || event.ExitCode != 36 {
				t.Fatalf("event = %+v; want code %s, cause %q, exit 36", event, tc.code, tc.cause)
			}
			// What the tool printed is named by its fixed label, with the line's length and the failing part; a
			// cleanup's own failure has its own code, exit and label.
			if event.Printed != "auth_failed" || event.LineBytes != 2950 || event.Part != tc.part {
				t.Fatalf("event = %+v; want printed auth_failed, 2950 line bytes, part %q", event, tc.part)
			}
			if event.CleanupCode != tc.cleanupCode || event.CleanupExitCode != tc.cleanupExit || event.CleanupPrinted != tc.cleanupPrinted {
				t.Fatalf("event = %+v; want cleanup %q exit %d printed %q", event, tc.cleanupCode, tc.cleanupExit, tc.cleanupPrinted)
			}
			tc.backend.mu.Lock()
			sets, deletes := tc.backend.sets, tc.backend.deletes
			tc.backend.mu.Unlock()
			if want := tc.backend.refuseSetAfter + 1; sets != want {
				t.Fatalf("%d writes under the new name; one move must write %d", sets, want)
			}
			if deletes != tc.backend.refuseSetAfter {
				t.Fatalf("%d removals under the new name; one cleanup must try %d", deletes, tc.backend.refuseSetAfter)
			}
			// The next process tries the move again, once.
			again := transitionServicesOn(t, tc.goos, tc.backend, events)
			if _, _, err := again.Credentials.Get(ctx, "cred-one"); err != nil {
				t.Fatal(err)
			}
			if got := strings.Join(events.steps(), ","); got != "move_failed,move_failed" {
				t.Fatalf("the next start must try once more, got %s", got)
			}
		})
	}
}

func transitionServicesOnSameProcess(t *testing.T, goos string, backend NativeBackend, events *legacyEvents) *CallerServices {
	t.Helper()
	return BuildCallerServices(NewStatePaths(t.TempDir()), WithNativeBackend(backend), withPlatform(goos),
		WithCredentialServiceNames(transitionNames), WithLegacyCredentialServiceNames(CredentialServiceNames{}, events.report))
}

// An old name that cannot be read is reported once; the new name's value is used and the old one is not read again.
func TestAFailedOldNameReadIsReportedOnce(t *testing.T) {
	ctx := context.Background()
	backend := &unreadableOldNames{MemoryBackend: NewMemoryBackend()}
	events := &legacyEvents{}
	current := transitionServices(t, backend, events)
	if err := backend.MemoryBackend.Set(ctx, transitionNames.DelegatedCaller, "cred-one", "new-value"); err != nil {
		t.Fatal(err)
	}
	for read := 0; read < 3; read++ {
		if bearer, ok, err := current.Credentials.Get(ctx, "cred-one"); err != nil || !ok || bearer.Reveal() != "new-value" {
			t.Fatalf("read %d = %v %v", read, ok, err)
		}
	}
	if got := strings.Join(events.steps(), ","); got != "legacy_read_failed" || backend.oldReads != 1 {
		t.Fatalf("steps %s, %d old reads; want one of each", got, backend.oldReads)
	}
}

type unreadableOldNames struct {
	*MemoryBackend
	oldReads int
}

func (b *unreadableOldNames) Get(ctx context.Context, service, account string) (string, bool, error) {
	if service == KeyringServiceDelegatedCaller {
		b.oldReads++
		return "", false, &storeExitError{message: "the Keychain did not return the item", code: 51}
	}
	return b.MemoryBackend.Get(ctx, service, account)
}

// TestPrintedKindIsAFixedLabel: what the security tool printed is reported only as one of a few fixed labels, so a
// log line never carries the text, which may echo the value.
func TestPrintedKindIsAFixedLabel(t *testing.T) {
	for text, want := range map[string]string{
		"":     "",
		"  \n": "",
		"security: SecKeychainItemCreateFromContent (<default>): The specified item already exists in the keychain.": "duplicate_item",
		"security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain.":                "item_not_found",
		"User interaction is not allowed.":                                               "interaction_not_allowed",
		"security: The authorization was denied since no user interaction was possible.": "auth_failed",
		"Unmatched quote":                   "bad_command",
		"security: unknown command \"zzz\"": "bad_command",
		"The keychain is locked.":           "keychain_locked",
		"something else went wrong: error":  "other",
		"security: SecKeychainOpen: The specified keychain could not be found.": "no_such_keychain",
		// An echoed piece of a value on the tool's line is not its message: only the part after the last ": " is.
		"security: add-generic-password -w '{\"authorization_endpoint\"': The specified item already exists in the keychain.": "duplicate_item",
		"security> security: SecKeychainItemCreateFromContent (<default>): User interaction is not allowed.":                  "interaction_not_allowed",
	} {
		if got := printedKind(text); got != want {
			t.Errorf("printedKind(%q) = %q, want %q", text, got, want)
		}
	}
	if printed, _, _ := toolDetail(errToolTimeout); printed != "timeout" {
		t.Errorf("a tool call that ran out of time is labelled %q, want timeout", printed)
	}
	if printed, _, part := toolDetail(markPart(&storeExitError{printed: "other"}, "chunk 2 of 3")); printed != "other" || part != "chunk 2 of 3" {
		t.Errorf("markPart: printed %q part %q", printed, part)
	}
}
