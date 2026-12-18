// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
	"sync"
)

// Moving a caller's credentials to new native service names
// (WithCredentialServiceNames) while an older release of the same caller may
// still run on the machine, or be rolled back to. The stored values change
// after a move: a token refresh and a bearer replacement rewrite them. A
// one-time copy would leave the old item holding a spent refresh token, and a
// rollback would fail its first sign-in. So during the transition the stores:
//
//   - read both names; when the old one holds a value the new one lacks or
//     differs from, the old value is current (an older release wrote it after
//     a rollback), so it is copied to the new name and read back there (the
//     move, item by item on first use, so no list of items is needed);
//   - write the new name and then the old one, so the old item stays current;
//     an old item the write could not reach is removed, never left stale;
//   - remove both.
//
// A move or an old-name read that fails is reported once and not tried again
// until the process starts again: the old value is still used, so nothing is
// lost, and a store that refuses (a Keychain item another binary wrote, a
// locked store) is not asked again on every read. On macOS a failed move was
// retried on every read, about twice a second for 45 credentials, and the
// caller's other work failed until it was rolled back.
//
// A later release ends the transition with
// WithRetiredLegacyCredentialServiceNames: it writes the new names only, and
// removes each old item once the new name holds its value. Every release of the
// transition reads the new name first, so a rollback to one of them still finds
// the value; a release from before the transition would not. No value is ever
// reported.

// LegacyCredentialEvent reports one step of the transition: the service names,
// the account (a credential reference, never a value) and the outcome code.
type LegacyCredentialEvent struct {
	// Step is "moved" (the old name's value, missing or different under the
	// new name, copied there and read back), "legacy_removed" (closing: the
	// old item was removed because the new name holds the value), "move_unverified" (the copy did
	// not read back equal; the old value is used), "move_failed" (the old value
	// is used), "legacy_read_failed" (the old name could not be read; the new
	// name's value is used): these three are reported once per process and the
	// move is not tried again until the next start; "mirror_failed" (a
	// write reached the new name but not the old one, whose item is then
	// removed) or
	// "legacy_remove_failed" (the old item is still there; Remove returns the
	// error, because a credential the caller removes must not stay behind; in
	// the closing mode a read that could not remove it reports this once per
	// process and still returns the new name's value).
	Step       string
	Service    string
	OldService string
	Account    string
	// Code is the store's error code when the step failed, else empty.
	Code string
	// Cause is the code of the store failure under Code when there is one: a
	// cleanup's reason (native_secret_cleanup_failed alone hid why the
	// candidate was being removed), else empty.
	Cause string
	// ExitCode is the native tool's exit code when the store reported one (the
	// macOS security tool: -1 for an error it printed with exit 0), else 0.
	ExitCode int
	// Printed is a fixed label for what the native tool printed when it
	// failed ("duplicate_item", "auth_failed", "bad_command", "other", ...),
	// or "timeout" when it did not answer in time; never the printed text,
	// which may echo the value. Empty when not known.
	Printed string
	// LineBytes is the length of the command line the tool was given (the
	// macOS security tool's -i line), else 0.
	LineBytes int
	// Part is which item of a chunked write failed ("chunk 2 of 3",
	// "manifest"), else empty.
	Part string
	// CleanupCode, CleanupExitCode and CleanupPrinted describe a cleanup's
	// own failure the same way (native_secret_cleanup_failed: the candidate's
	// chunks could not all be removed), else empty and 0.
	CleanupCode     string
	CleanupExitCode int
	CleanupPrinted  string
}

// failedMoves holds, for this process, each service, old service and account
// whose move or old-name read failed, with the step: it is not tried again
// until the next start.
var failedMoves = struct {
	sync.Mutex
	steps map[string]string
}{steps: map[string]string{}}

func (s *nativeValueStore) moveKey(account string) string {
	return s.service + "\x00" + s.legacy.service + "\x00" + account
}

func failedMove(key string) string {
	failedMoves.Lock()
	defer failedMoves.Unlock()
	return failedMoves.steps[key]
}

// failOnce reports a failed move step and keeps it from being tried again in this process.
func (s *nativeValueStore) failOnce(account, step string, err error) {
	failedMoves.Lock()
	failedMoves.steps[s.moveKey(account)] = step
	failedMoves.Unlock()
	s.emit(step, account, err)
}

// WithLegacyCredentialServiceNames names the service names the caller used
// before WithCredentialServiceNames moved them. Empty fields keep the
// defaults (KeyringServiceDelegatedCaller, KeyringServiceOAuthProfile). A name
// equal to its new one is no transition and is ignored. report, when not nil,
// receives each step; it must not block.
func WithLegacyCredentialServiceNames(old CredentialServiceNames, report func(LegacyCredentialEvent)) ServicesOption {
	return func(c *servicesConfig) {
		c.legacyServices = &old
		c.legacyReport = report
	}
}

// WithRetiredLegacyCredentialServiceNames ends the transition that
// WithLegacyCredentialServiceNames began, for the same old names:
//
//   - a read uses the new name's value whenever it holds one, and then removes
//     the old item: once a release writes only the new name, a different old
//     value is stale (an old item whose removal failed must never overwrite a
//     refreshed token);
//   - a value only the old name holds is moved as in the transition (copied
//     and read back), and the old item is then removed;
//   - writes reach the new name only; removal reaches both.
//
// An old item is removed only once the new name holds the value, and only when
// a caller reads it: items under the old name that no caller reads are left
// alone. Each old name is tried once per process.
func WithRetiredLegacyCredentialServiceNames(old CredentialServiceNames, report func(LegacyCredentialEvent)) ServicesOption {
	return func(c *servicesConfig) {
		c.legacyServices = &old
		c.legacyReport = report
		c.legacyClosing = true
	}
}

func (s *nativeValueStore) withLegacy(service string, report func(LegacyCredentialEvent), closing bool) error {
	if service == "" || service == s.service {
		return nil
	}
	legacy, err := newNativeValueStore(service, s.backend, s.goos)
	if err != nil {
		return err
	}
	s.legacy, s.report, s.closing = legacy, report, closing
	return nil
}

// stepClosed marks, for this process, an account whose old item the closing mode has removed or found gone.
const stepClosed = "closed"

// closeOld removes the old item of account once the new name holds its value (closing mode), once per process.
func (s *nativeValueStore) closeOld(ctx context.Context, account string) {
	removed, err := s.legacy.removeOwn(ctx, account)
	if err != nil {
		s.failOnce(account, "legacy_remove_failed", err)
		return
	}
	failedMoves.Lock()
	failedMoves.steps[s.moveKey(account)] = stepClosed
	failedMoves.Unlock()
	if removed {
		s.emit("legacy_removed", account, nil)
	}
}

// getClosing is Get in the closing mode: the new name wins when it holds a value.
func (s *nativeValueStore) getClosing(ctx context.Context, account, value string, ok bool) (string, bool, error) {
	failed := failedMove(s.moveKey(account))
	if ok {
		if failed == "" {
			s.closeOld(ctx, account)
		}
		return value, true, nil
	}
	if failed == "legacy_read_failed" {
		return "", false, nil
	}
	old, found, err := s.legacy.getOwn(ctx, account)
	if err != nil {
		if failed == "" || failed == stepClosed {
			s.failOnce(account, "legacy_read_failed", err)
		}
		return "", false, nil
	}
	if !found {
		return "", false, nil
	}
	if failed != "" && failed != stepClosed {
		// Tried once in this process: the old value is used, the move waits for the next start.
		return old, true, nil
	}
	if err := s.replaceOwn(ctx, account, old); err != nil {
		s.failOnce(account, "move_failed", err)
		return old, true, nil
	}
	if copied, present, err := s.getOwn(ctx, account); err != nil || !present || copied != old {
		s.failOnce(account, "move_unverified", err)
		if _, removeErr := s.removeOwn(ctx, account); removeErr != nil {
			s.emit("move_failed", account, removeErr)
		}
		return old, true, nil
	}
	s.emit("moved", account, nil)
	s.closeOld(ctx, account)
	return old, true, nil
}

func (s *nativeValueStore) emit(step, account string, err error) {
	if s.report == nil {
		return
	}
	event := LegacyCredentialEvent{Step: step, Service: s.service, OldService: s.legacy.service, Account: account,
		Code: legacyErrorCode(err), Cause: legacyCauseCode(err), ExitCode: legacyExitCode(err)}
	cause, cleanup := legacyCauses(err)
	event.Printed, event.LineBytes, event.Part = toolDetail(cause)
	if cleanup != nil {
		event.CleanupCode, event.CleanupExitCode = legacyErrorCode(cleanup), legacyExitCode(cleanup)
		event.CleanupPrinted, _, _ = toolDetail(cleanup)
	}
	s.report(event)
}

// legacyCauses splits a failure into what went wrong and, for a cleanup failure, the cleanup's own failure:
// cleanupFailure keeps the cause first and the cleanup's error second. Any other failure is its own cause.
func legacyCauses(err error) (cause, cleanup error) {
	var native *nativeSecretError
	if errors.As(err, &native) && native.code == "native_secret_cleanup_failed" && len(native.causes) == 2 {
		return native.causes[0], native.causes[1]
	}
	return err, nil
}

// toolDetail is the native tool's printed label, line length and failing part under err, when it has them; a
// tool call that ran out of time is labelled "timeout".
func toolDetail(err error) (printed string, lineBytes int, part string) {
	if err == nil {
		return "", 0, ""
	}
	var exit *storeExitError
	if errors.As(err, &exit) {
		return exit.printed, exit.lineBytes, exit.part
	}
	if errors.Is(err, errToolTimeout) {
		return "timeout", 0, ""
	}
	return "", 0, ""
}

// legacyCauseCode is the code of the first coded failure under err's own, or empty.
func legacyCauseCode(err error) string {
	var native *nativeSecretError
	if !errors.As(err, &native) {
		return ""
	}
	for _, cause := range native.causes {
		if code := legacyErrorCode(cause); code != "native_store_error" {
			return code
		}
	}
	return ""
}

// legacyExitCode is the first native tool exit code found under err, or 0.
func legacyExitCode(err error) int {
	var exit *storeExitError
	if errors.As(err, &exit) {
		return exit.code
	}
	return 0
}

func legacyErrorCode(err error) string {
	if err == nil {
		return ""
	}
	var native *nativeSecretError
	if errors.As(err, &native) && native.code != "" {
		return native.code
	}
	var coded *Error
	if errors.As(err, &coded) && coded.Code != "" {
		return coded.Code
	}
	return "native_store_error"
}

// Replace stores value under account; in a transition the old name too, and in the closing mode the new name only.
func (s *nativeValueStore) Replace(ctx context.Context, account, value string) error {
	if err := s.replaceOwn(ctx, account, value); err != nil {
		return err
	}
	if s.legacy != nil && !s.closing {
		if err := s.legacy.replaceOwn(ctx, account, value); err != nil {
			// The value is stored under the new name, which this release
			// reads, and the caller's write stands. The old item is now
			// stale: an older release would use it, and Get would take it as
			// the newer value. So it is removed: a rollback then finds
			// nothing and signs in again instead of using a spent token.
			s.emit("mirror_failed", account, err)
			if _, removeErr := s.legacy.removeOwn(ctx, account); removeErr != nil {
				s.emit("legacy_remove_failed", account, removeErr)
			}
		}
	}
	return nil
}

// Get returns the value under account, or ok=false. In a transition both
// names are read. This release writes both, so when they differ an older
// release wrote the old name later (after a rollback, before this upgrade):
// the old value is the current one, and it is moved to the new name. A value
// found only under the old name is moved the same way.
func (s *nativeValueStore) Get(ctx context.Context, account string) (string, bool, error) {
	value, ok, err := s.getOwn(ctx, account)
	if err != nil || s.legacy == nil {
		return value, ok, err
	}
	if s.closing {
		return s.getClosing(ctx, account, value, ok)
	}
	failed := failedMove(s.moveKey(account))
	if failed == "legacy_read_failed" {
		return value, ok, nil
	}
	old, found, oldErr := s.legacy.getOwn(ctx, account)
	if oldErr != nil {
		if failed == "" {
			s.failOnce(account, "legacy_read_failed", oldErr)
		}
		return value, ok, nil
	}
	if !found || ok && old == value {
		return value, ok, nil
	}
	if failed != "" {
		// Tried once in this process: the old value is current and used, the move waits for the next start.
		return old, true, nil
	}
	if err := s.replaceOwn(ctx, account, old); err != nil {
		s.failOnce(account, "move_failed", err)
		return old, true, nil
	}
	if copied, present, err := s.getOwn(ctx, account); err != nil || !present || copied != old {
		s.failOnce(account, "move_unverified", err)
		if _, removeErr := s.removeOwn(ctx, account); removeErr != nil {
			s.emit("move_failed", account, removeErr)
		}
		return old, true, nil
	}
	s.emit("moved", account, nil)
	return old, true, nil
}

// Remove deletes the value under account; in a transition under the old name
// too. It is true when either held one.
func (s *nativeValueStore) Remove(ctx context.Context, account string) (bool, error) {
	removed, err := s.removeOwn(ctx, account)
	if err != nil || s.legacy == nil {
		return removed, err
	}
	old, err := s.legacy.removeOwn(ctx, account)
	if err != nil {
		s.emit("legacy_remove_failed", account, err)
		return removed, err
	}
	return removed || old, nil
}
