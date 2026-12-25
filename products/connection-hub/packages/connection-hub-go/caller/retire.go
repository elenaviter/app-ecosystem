// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"time"
)

// custodyDeadline is CUSTODY_DEADLINE_SECONDS: how long a credential-store
// READ may run before it is abandoned with oauth_credential_custody_timeout
// (a locked store waiting for a prompt nobody sees). A write is never
// abandoned, because a late write landing after a newer one would overwrite
// it with an older value.
var custodyDeadline = 30 * time.Second

const (
	// The two messages Python gives: _abandonable_read (one-shot checks) and
	// _in_custody_read (a token read).
	custodyTimeoutOneShot = "The credential store did not answer in time (a locked store waiting for a prompt?)."
	custodyTimeoutRead    = "The credential store did not answer in time (a locked store waiting for a " +
		"prompt?); the next attempt uses a fresh custody thread."
)

// boundedRead runs read and gives up after custodyDeadline with
// oauth_credential_custody_timeout. The abandoned read's context is
// cancelled, so a native store command still running is stopped rather than
// left behind; its late result is dropped. A cancelled ctx returns at once.
func boundedRead[T any](ctx context.Context, message string, read func(context.Context) (T, error)) (T, error) {
	type outcome struct {
		value T
		err   error
	}
	readCtx, cancel := context.WithCancel(ctx)
	done := make(chan outcome, 1)
	go func() {
		value, err := read(readCtx)
		done <- outcome{value, err}
	}()
	timer := time.NewTimer(custodyDeadline)
	defer timer.Stop()
	var zero T
	select {
	case result := <-done:
		cancel()
		return result.value, result.err
	case <-timer.C:
		cancel()
		return zero, authorizationError("oauth_credential_custody_timeout", message)
	case <-ctx.Done():
		cancel()
		return zero, ctx.Err()
	}
}

// credentialPresentWithin is whether credentialRef has a token in custody,
// read within custodyDeadline. The value read is never returned.
func (s *OAuthProfileSessions) credentialPresentWithin(ctx context.Context, credentialRef string) (bool, error) {
	return boundedRead(ctx, custodyTimeoutOneShot, func(readCtx context.Context) (bool, error) {
		_, ok, err := s.credentials.Get(readCtx, credentialRef)
		return ok, err
	})
}

// CredentialPresentBounded is credential_present_bounded: whether this
// profile's credential is in custody, within 30 s. One read, no lock, no
// network call, and the value is never returned. A store that does not
// answer in time is oauth_credential_custody_timeout.
func (s *OAuthProfileSessions) CredentialPresentBounded(ctx context.Context, profile CallerProfile) (bool, error) {
	if _, err := requireOAuth(profile); err != nil {
		return false, err
	}
	return s.credentialPresentWithin(ctx, profile.CredentialRef)
}

// Probe is OAuthProfileSessionService.probe: the profile's current access
// token (refreshed when it lapses) checked against its endpoint.
func (s *OAuthProfileSessions) Probe(ctx context.Context, profileName string) (ProbeResult, error) {
	profile, err := s.requireOAuthProfile(ctx, profileName)
	if err != nil {
		return ProbeResult{}, err
	}
	bearer, err := s.AccessToken(ctx, profile.Name)
	if err != nil {
		return ProbeResult{}, err
	}
	return s.probe(ctx, profile.Endpoint, bearer)
}

// revoke is OAuthProfileSessionService.revoke: the refresh token (or, without
// one, the access token) revoked at the revocation endpoint recorded at
// sign-in, which the server must still publish.
func (s *OAuthProfileSessions) revoke(ctx context.Context, profile CallerProfile) error {
	metadata, err := requireOAuth(profile)
	if err != nil {
		return err
	}
	token, err := s.loadToken(ctx, profile)
	if err != nil {
		return err
	}
	server, err := s.discoverServer(ctx, profile)
	if err != nil {
		return err
	}
	if metadata.RevocationEndpoint == nil || server.RevocationEndpoint != *metadata.RevocationEndpoint {
		return authorizationError("oauth_profile_server_changed",
			"The OAuth revocation service changed; revoke this caller card in Connection Hub.")
	}
	value, hint := token.accessToken, "access_token"
	if token.refreshToken != "" {
		value, hint = token.refreshToken, "refresh_token"
	}
	registration := oauthClientRegistration{ClientID: metadata.ClientID, Source: metadata.ClientSource}
	if metadata.ClientMetadataURL != nil {
		registration.ClientMetadataURL = *metadata.ClientMetadataURL
	}
	return s.oauth.revoke(ctx, server, registration, value, hint)
}

// revokeAndRetire is revoke_and_retire: the Card revoked at its server, then
// removed locally, under the profile's credential lock, so no refresh commit
// or reconnect runs between the two. profile is the record as the caller read
// it, before the lock: under the lock the record is read again, and when it is
// gone or now names another credential (it was forgotten and signed in again
// under the same name meanwhile) nothing is revoked and nothing is removed
// (profile_changed). Otherwise the record read under the lock is the one
// revoked and removed, so a refresh commit that changed it in between is no
// reason to refuse.
func (s *OAuthProfileSessions) revokeAndRetire(ctx context.Context, profile CallerProfile) (CallerProfile, error) {
	if _, err := requireOAuth(profile); err != nil {
		return CallerProfile{}, err
	}
	release, err := s.credentialLock(ctx, profile.CredentialRef)
	if err != nil {
		return CallerProfile{}, err
	}
	defer release()
	current, err := s.rereadUnderCredentialLock(ctx, profile)
	if err != nil {
		return CallerProfile{}, err
	}
	if err := s.revoke(ctx, current); err != nil {
		return CallerProfile{}, err
	}
	// A started removal finishes even when the caller is cancelled, so the
	// credential and the record never end half removed.
	return s.retireUnlocked(context.WithoutCancel(ctx), current)
}

// rereadUnderCredentialLock is _reread_under_credential_lock: the record
// named like profile, read again under the store-wide lock held only for that
// read. The caller holds profile's credential lock. A record that is gone,
// no longer OAuth or names another credential is refused with profile_changed.
func (s *OAuthProfileSessions) rereadUnderCredentialLock(ctx context.Context, profile CallerProfile) (CallerProfile, error) {
	releaseTransaction, err := s.timedLock(ctx, s.transactionLock, oauthLockTimeoutReason)
	if err != nil {
		return CallerProfile{}, err
	}
	current, err := s.profiles.Get(ctx, profile.Name)
	releaseTransaction()
	if err != nil {
		return CallerProfile{}, err
	}
	if current == nil || current.AuthType != AuthTypeOAuth || current.OAuth == nil || current.CredentialRef != profile.CredentialRef {
		return CallerProfile{}, profileError("profile_changed",
			"Caller profile '"+profile.Name+"' changed while it was being disconnected; nothing was revoked or removed.")
	}
	return *current, nil
}

// retireUnlocked is _retire_unlocked: the credential and then the record
// removed, the credential put back when the record cannot be removed. The
// caller holds the credential lock; profile is the record it read under that
// lock, and the record is removed only while it is still exactly that one.
func (s *OAuthProfileSessions) retireUnlocked(ctx context.Context, profile CallerProfile) (CallerProfile, error) {
	previous, held, err := s.credentials.Get(ctx, profile.CredentialRef)
	if err != nil {
		return CallerProfile{}, err
	}
	if held {
		if _, err := s.credentials.Remove(ctx, profile.CredentialRef); err != nil {
			return CallerProfile{}, err
		}
	}
	removed, err := s.profiles.RemoveMatching(ctx, profile)
	if err != nil {
		if held {
			if putErr := s.credentials.Put(ctx, profile.CredentialRef, previous); putErr != nil {
				return CallerProfile{}, authorizationError("oauth_profile_store_rollback_failed",
					"The OAuth profile removal failed and its previous credential could not be restored.")
			}
		}
		return CallerProfile{}, err
	}
	return removed, nil
}

// retireRevokedWithoutCustody is retire_revoked_without_custody: forget a
// local record whose Card the person revoked in Connection Hub, when this
// machine holds no credential for it. Under the profile's credential lock,
// with the record read again under it: the exact recorded access_id, no
// credential in custody (a bounded read whose failure refuses), and the
// record still exactly the one read when it is removed. It removes the
// metadata only, never a credential, and claims no server revocation.
func (s *OAuthProfileSessions) retireRevokedWithoutCustody(ctx context.Context, profileName, accessID string) (CallerProfile, error) {
	var removed CallerProfile
	err := s.custodySection(ctx, profileName, func(current CallerProfile) error {
		if current.AccessID == nil || *current.AccessID == "" || accessID != *current.AccessID {
			return profileError("oauth_profile_access_id_confirmation_required",
				"Local OAuth profile removal requires its exact recorded access_id.")
		}
		held, err := s.credentialPresentWithin(ctx, current.CredentialRef)
		if err != nil {
			return err
		}
		if held {
			return profileError("oauth_profile_credential_present",
				"This machine still holds this profile's credential: revoke and retire it with that "+
					"credential ('profile disconnect') instead of forgetting it.")
		}
		// The state-lock wait is never abandoned, so a cancel cannot release
		// custody while the removal continues.
		removed, err = s.profiles.RemoveMatching(context.WithoutCancel(ctx), current)
		return err
	})
	return removed, err
}
