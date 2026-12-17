// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
)

// Moving a caller's credentials to new native service names
// (WithCredentialServiceNames) while an older release of the same caller may
// still run on the machine, or be rolled back to. The stored values change
// after a move: a token refresh and a bearer replacement rewrite them. A
// one-time copy would leave the old item holding a spent refresh token, and a
// rollback would fail its first sign-in. So during the transition the stores:
//
//   - read the new name first; when it holds nothing, read the old name, copy
//     the value to the new name and read it back there (the move, item by item,
//     the first time each is used, so no list of items is needed);
//   - write the new name and then the old one, so the old item stays current;
//   - remove both.
//
// A later release that drops WithLegacyCredentialServiceNames writes only the
// new names; the old items can then be removed. No value is ever reported.

// LegacyCredentialEvent reports one step of the transition: the service names,
// the account (a credential reference, never a value) and the outcome code.
type LegacyCredentialEvent struct {
	// Step is "moved" (copied from the old name and read back under the new
	// one), "move_unverified" (the copy did not read back equal; the old value
	// is used and the move is tried again on the next read), "move_failed",
	// "mirror_failed" (a write reached the new name but not the old one) or
	// "legacy_remove_failed" (the old item is still there; Remove returns the
	// error, because a credential the caller removes must not stay behind).
	Step       string
	Service    string
	OldService string
	Account    string
	// Code is the store's error code when the step failed, else empty.
	Code string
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

func (s *nativeValueStore) withLegacy(service string, report func(LegacyCredentialEvent)) error {
	if service == "" || service == s.service {
		return nil
	}
	legacy, err := newNativeValueStore(service, s.backend, s.goos)
	if err != nil {
		return err
	}
	s.legacy, s.report = legacy, report
	return nil
}

func (s *nativeValueStore) emit(step, account string, err error) {
	if s.report == nil {
		return
	}
	s.report(LegacyCredentialEvent{Step: step, Service: s.service, OldService: s.legacy.service, Account: account,
		Code: legacyErrorCode(err)})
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

// Replace stores value under account; in a transition the old name too.
func (s *nativeValueStore) Replace(ctx context.Context, account, value string) error {
	if err := s.replaceOwn(ctx, account, value); err != nil {
		return err
	}
	if s.legacy != nil {
		if err := s.legacy.replaceOwn(ctx, account, value); err != nil {
			// The value is stored under the new name, which this release
			// reads; only a rollback would miss it. The caller's write stands.
			s.emit("mirror_failed", account, err)
		}
	}
	return nil
}

// Get returns the value under account, or ok=false; in a transition a value
// found only under the old name is moved to the new one.
func (s *nativeValueStore) Get(ctx context.Context, account string) (string, bool, error) {
	value, ok, err := s.getOwn(ctx, account)
	if err != nil || ok || s.legacy == nil {
		return value, ok, err
	}
	value, ok, err = s.legacy.getOwn(ctx, account)
	if err != nil || !ok {
		return value, ok, err
	}
	if err := s.replaceOwn(ctx, account, value); err != nil {
		s.emit("move_failed", account, err)
		return value, true, nil
	}
	if copied, found, err := s.getOwn(ctx, account); err != nil || !found || copied != value {
		s.emit("move_unverified", account, err)
		if _, removeErr := s.removeOwn(ctx, account); removeErr != nil {
			s.emit("move_failed", account, removeErr)
		}
		return value, true, nil
	}
	s.emit("moved", account, nil)
	return value, true, nil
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
