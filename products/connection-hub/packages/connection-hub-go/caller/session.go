// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"time"
)

const (
	oauthLockTimeout       = 10 * time.Second
	refreshCommitAttempts  = 12
	refreshLeewaySeconds   = 60
	oauthLockTimeoutReason = "Timed out waiting for the OAuth profile lock."
)

type pendingReplacement struct {
	profile     CallerProfile
	refreshed   OAuthTokenSet
	replacement *OAuthTokenSet
}

// Process-wide, as the Python module's _PENDING_REPLACEMENTS and
// _UNSPLIT_REFRESHES are: a replacement the server issued outlives the
// service value that asked for it.
var (
	pendingMu           sync.Mutex
	pendingReplacements = map[[2]string]pendingReplacement{}
	unsplitMu           sync.Mutex
	unsplitRunning      int
)

// OAuthProfileSessions is OAuthProfileSessionService: sign-in (Authorize,
// Reconnect) and the operations an existing profile needs (its current access
// token, a forced refresh, the token's expiry).
type OAuthProfileSessions struct {
	profiles          *ProfileStore
	credentials       *OAuthCredentialStore
	transport         *oauthTransport
	discovery         *oauthDiscovery
	endpointDiscovery *endpointDiscovery
	oauth             *oauthClient
	credentialLockDir string
	transactionLock   string
	// beforeCredentialLock, when set (tests only), runs before a credential
	// lock is taken, so a test can change the state in the window between an
	// operation's first read and its lock.
	beforeCredentialLock func(credentialRef string)
	now                  func() time.Time
	// The sign-in's endpoint check, device polling clock, new credential
	// reference and record timestamp; tests replace them.
	probe            ProbeFunc
	deviceClock      deviceClock
	newCredentialRef func() (string, error)
	timestamp        func() string
}

// NewOAuthProfileSessions builds the session service over profiles and credentials.
// credentialLockDir "" means DefaultCredentialLockDir().
func NewOAuthProfileSessions(profiles *ProfileStore, credentials *OAuthCredentialStore, credentialLockDir string) *OAuthProfileSessions {
	transport := newOAuthTransport(30 * time.Second)
	if credentialLockDir == "" {
		credentialLockDir = DefaultCredentialLockDir()
	}
	sessions := &OAuthProfileSessions{
		profiles:          profiles,
		credentials:       credentials,
		transport:         transport,
		discovery:         &oauthDiscovery{transport: transport},
		endpointDiscovery: newEndpointDiscovery(transport, 30*time.Second),
		credentialLockDir: credentialLockDir,
		transactionLock:   profiles.Path() + ".oauth.transaction.lock",
		now:               time.Now,
		probe:             ProbeRemoteTools,
		deviceClock:       realDeviceClock(),
		newCredentialRef:  uuid4Hex,
		timestamp:         utcNow,
	}
	sessions.oauth = &oauthClient{transport: transport, now: func() time.Time { return sessions.now() }}
	return sessions
}

// AccessToken is access_token: the profile's current access token, refreshed
// first when it lapses within a minute.
func (s *OAuthProfileSessions) AccessToken(ctx context.Context, profileName string) (Bearer, error) {
	profileName, err := ValidateName(profileName)
	if err != nil {
		return Bearer{}, err
	}
	_, token, err := s.readToken(ctx, profileName)
	if err != nil {
		return Bearer{}, err
	}
	if !token.IsExpiring(s.now().Unix(), refreshLeewaySeconds) && !s.hasPending(profileName) {
		return token.AccessToken(), nil
	}
	return s.refreshUnsplit(ctx, profileName, false, nil)
}

// RefreshAccessToken is refresh_access_token: a new access token now, whatever
// the local expiry says. Use it once after the server refused a bearer this
// side still trusts.
func (s *OAuthProfileSessions) RefreshAccessToken(ctx context.Context, profileName string) (Bearer, error) {
	profileName, err := ValidateName(profileName)
	if err != nil {
		return Bearer{}, err
	}
	return s.refreshUnsplit(ctx, profileName, true, nil)
}

// RefreshAccessTokenFrom is RefreshAccessToken for a caller that holds an
// access token already: when the stored token is another one, with more than
// minLeft to live, someone else on this host has refreshed the profile since,
// and that token is returned without asking the server. Several parts of one
// program may hold the same profile, each renewing by its own clock or after a
// refusal of the same token; each used to rotate it once more.
//
// The stored token is compared under the lock a refresh holds, so callers that
// come together share one refresh. A token of unknown expiry is never taken in
// place of a refresh. A zero held always refreshes.
func (s *OAuthProfileSessions) RefreshAccessTokenFrom(ctx context.Context, profileName string, held Bearer, minLeft time.Duration) (Bearer, error) {
	profileName, err := ValidateName(profileName)
	if err != nil {
		return Bearer{}, err
	}
	return s.refreshUnsplit(ctx, profileName, true, func(stored OAuthTokenSet) bool {
		return !held.IsZero() && stored.ExpiresAt > s.now().Add(minLeft).Unix() &&
			subtle.ConstantTimeCompare([]byte(stored.accessToken), []byte(held.value)) != 1
	})
}

// AccessTokenExpiry is access_token_expiry: when bearer lapses (epoch
// seconds), or 0 when bearer is not the stored token or its expiry is unknown.
func (s *OAuthProfileSessions) AccessTokenExpiry(ctx context.Context, profileName string, bearer Bearer) (int64, error) {
	profileName, err := ValidateName(profileName)
	if err != nil {
		return 0, err
	}
	_, token, err := s.readToken(ctx, profileName)
	if err != nil {
		return 0, err
	}
	if bearer.IsZero() || subtle.ConstantTimeCompare([]byte(token.accessToken), []byte(bearer.value)) != 1 {
		return 0, nil
	}
	if token.ExpiresAt < 0 {
		return 0, nil
	}
	return token.ExpiresAt, nil
}

// DrainPendingRefreshes is drain_pending_refreshes: waits, at most timeout,
// for refreshes still in their token round trip or commit, so a process that
// stops stores a rotated token rather than losing it. Returns how many were
// still running at the bound.
func DrainPendingRefreshes(timeout time.Duration) int {
	deadline := time.Now().Add(maxDuration(timeout, 0))
	for {
		unsplitMu.Lock()
		running := unsplitRunning
		unsplitMu.Unlock()
		if running == 0 || !time.Now().Before(deadline) {
			return running
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func maxDuration(a, b time.Duration) time.Duration {
	if a > b {
		return a
	}
	return b
}

// pendingKey takes a canonical name (every entry point validates first).
func (s *OAuthProfileSessions) pendingKey(profileName string) [2]string {
	return [2]string{s.profiles.Path(), profileName}
}

func (s *OAuthProfileSessions) hasPending(profileName string) bool {
	pendingMu.Lock()
	defer pendingMu.Unlock()
	_, ok := pendingReplacements[s.pendingKey(profileName)]
	return ok
}

type refreshResult struct {
	bearer Bearer
	err    error
}

// refreshUnsplit runs the refresh and its commit in a goroutine the caller's
// cancellation does not stop: a token the server rotated is the only copy of
// the new chain, so it is stored even when the caller has gone. newer, when
// set, says that the stored token answers a forced refresh.
func (s *OAuthProfileSessions) refreshUnsplit(ctx context.Context, profileName string, force bool, newer func(OAuthTokenSet) bool) (Bearer, error) {
	result := make(chan refreshResult, 1)
	unsplitMu.Lock()
	unsplitRunning++
	unsplitMu.Unlock()
	go func() {
		defer func() {
			unsplitMu.Lock()
			unsplitRunning--
			unsplitMu.Unlock()
		}()
		bearer, err := s.refreshAndCommit(context.WithoutCancel(ctx), profileName, force, newer)
		result <- refreshResult{bearer, err}
	}()
	select {
	case outcome := <-result:
		return outcome.bearer, outcome.err
	case <-ctx.Done():
		return Bearer{}, ctx.Err()
	}
}

func (s *OAuthProfileSessions) refreshAndCommit(ctx context.Context, profileName string, force bool, newer func(OAuthTokenSet) bool) (Bearer, error) {
	release, err := s.refreshSlot(ctx, profileName)
	if err != nil {
		return Bearer{}, err
	}
	defer release()
	key := s.pendingKey(profileName)
	pendingMu.Lock()
	pending, ok := pendingReplacements[key]
	pendingMu.Unlock()
	if ok {
		return s.commitUntilStored(ctx, pending.profile, pending.refreshed, pending.replacement)
	}
	profile, token, err := s.readToken(ctx, profileName)
	if err != nil {
		return Bearer{}, err
	}
	if !force && !token.IsExpiring(s.now().Unix(), refreshLeewaySeconds) {
		return token.AccessToken(), nil
	}
	if newer != nil && newer(token) {
		return token.AccessToken(), nil
	}
	replacement, err := s.refresh(ctx, profile, token)
	if err != nil {
		return Bearer{}, err
	}
	pendingMu.Lock()
	pendingReplacements[key] = pendingReplacement{profile: profile, refreshed: token, replacement: &replacement}
	pendingMu.Unlock()
	return s.commitUntilStored(ctx, profile, token, &replacement)
}

func (s *OAuthProfileSessions) clearPending(key [2]string, replacement *OAuthTokenSet) {
	pendingMu.Lock()
	defer pendingMu.Unlock()
	if pending, ok := pendingReplacements[key]; ok && pending.replacement == replacement {
		delete(pendingReplacements, key)
	}
}

func (s *OAuthProfileSessions) commitUntilStored(ctx context.Context, profile CallerProfile, refreshed OAuthTokenSet, replacement *OAuthTokenSet) (Bearer, error) {
	key := s.pendingKey(profile.Name)
	for attempt := 1; attempt <= refreshCommitAttempts; attempt++ {
		bearer, err := s.commitRefreshedToken(ctx, profile, refreshed, *replacement)
		if err != nil {
			if CodeOf(err) != "oauth_profile_lock_timeout" {
				s.clearPending(key, replacement)
				return Bearer{}, err
			}
			if attempt == refreshCommitAttempts {
				return Bearer{}, err
			}
			continue
		}
		s.clearPending(key, replacement)
		return bearer, nil
	}
	panic("unreachable")
}

func (s *OAuthProfileSessions) readToken(ctx context.Context, profileName string) (CallerProfile, OAuthTokenSet, error) {
	var profile CallerProfile
	var token OAuthTokenSet
	err := s.custodySection(ctx, profileName, func(current CallerProfile) error {
		// _in_custody_read: a token read gives up after custodyDeadline (W558).
		loaded, err := boundedRead(ctx, custodyTimeoutRead, func(readCtx context.Context) (OAuthTokenSet, error) {
			return s.loadToken(readCtx, current)
		})
		profile, token = current, loaded
		return err
	})
	return profile, token, err
}

func (s *OAuthProfileSessions) commitRefreshedToken(ctx context.Context, profile CallerProfile, refreshed, replacement OAuthTokenSet) (Bearer, error) {
	var bearer Bearer
	err := s.custodySection(ctx, profile.Name, func(current CallerProfile) error {
		stored, err := s.loadToken(ctx, current)
		if err != nil {
			return err
		}
		if current.CredentialRef != profile.CredentialRef || !sameOptional(current.AccessID, profile.AccessID) ||
			!stored.sameChain(refreshed) {
			bearer = stored.AccessToken()
			return nil
		}
		bound, err := tokenForProfile(current, replacement, false)
		if err != nil {
			return err
		}
		if err := s.replaceToken(ctx, current, &stored, bound); err != nil {
			return err
		}
		bearer = bound.AccessToken()
		return nil
	})
	return bearer, err
}

func (s *OAuthProfileSessions) refresh(ctx context.Context, profile CallerProfile, token OAuthTokenSet) (OAuthTokenSet, error) {
	metadata, err := requireOAuth(profile)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	if token.refreshToken == "" {
		return OAuthTokenSet{}, authorizationError("oauth_profile_login_required",
			"The OAuth profile expired and requires browser authorization again.")
	}
	server, err := s.discoverServer(ctx, profile)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	token, err = s.withRefreshAttempt(ctx, profile, token)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	resource := ""
	if !wholeCardKind(metadata.CardKind) && metadata.Resource != nil {
		resource = *metadata.Resource
	}
	replacement, err := s.oauthRefresh(ctx, server, metadata.ClientID, resource, token.refreshToken, metadata.Scope, token.refreshAttempt)
	if err != nil {
		if tokenEndpointRefused(err) {
			s.clearRefreshAttempt(ctx, profile, token)
		}
		return OAuthTokenSet{}, err
	}
	return replacement, nil
}

// oauthValue is client._oauth_value.
func oauthValue(value string, maximum int) (string, error) {
	candidate := pyStrip(value)
	if candidate == "" || runeLen(candidate) > maximum || !printableASCII(candidate) {
		return "", authorizationError("oauth_value_invalid", "An OAuth request value is invalid.")
	}
	return candidate, nil
}

// refreshForm is the form OAuthClient.refresh posts.
func refreshForm(clientID, resource, refreshToken, scope, refreshAttempt string) (map[string]string, string, error) {
	current, err := oauthValue(refreshToken, 65536)
	if err != nil {
		return nil, "", err
	}
	form := map[string]string{"grant_type": "refresh_token", "refresh_token": current, "client_id": clientID}
	if pyStrip(resource) != "" {
		validated, err := validateResourceIdentifier(resource)
		if err != nil {
			return nil, "", err
		}
		form["resource"] = validated
	}
	if normalized := pyStrip(scope); normalized != "" {
		value, err := oauthValue(normalized, 8192)
		if err != nil {
			return nil, "", err
		}
		form["scope"] = value
	}
	if validRefreshAttempt(refreshAttempt) {
		form["refresh_attempt"] = refreshAttempt
	}
	return form, current, nil
}

// oauthRefresh is OAuthClient.refresh.
func (s *OAuthProfileSessions) oauthRefresh(ctx context.Context, server authorizationServerMetadata, clientID, resource, refreshToken, scope, refreshAttempt string) (OAuthTokenSet, error) {
	if !server.SupportsRefresh {
		return OAuthTokenSet{}, authorizationError("oauth_refresh_unsupported", "The authorization server does not support session refresh.")
	}
	form, current, err := refreshForm(clientID, resource, refreshToken, scope, refreshAttempt)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	response, err := s.transport.postForm(ctx, server.TokenEndpoint, form)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	return OAuthTokenSetFromMapping(response, pyStrip(scope), current, s.now().Unix())
}

// tokenEndpointRefused is _token_endpoint_refused: a 4xx (not 408 or 429)
// carrying a registered OAuth error code.
func tokenEndpointRefused(err error) bool {
	e, ok := AsError(err)
	if !ok || e.HTTPStatus < 400 || e.HTTPStatus >= 500 || e.HTTPStatus == 408 || e.HTTPStatus == 429 {
		return false
	}
	code, _ := e.Details["oauth_error"].(string)
	return code != ""
}

func (s *OAuthProfileSessions) clearRefreshAttempt(ctx context.Context, profile CallerProfile, token OAuthTokenSet) {
	_ = s.custodySection(ctx, profile.Name, func(current CallerProfile) error {
		stored, err := s.loadToken(ctx, current)
		if err != nil {
			return err
		}
		if stored.sameChain(token) && stored.refreshAttempt != "" {
			return s.credentials.Put(ctx, current.CredentialRef, stored.withRefreshAttempt(""))
		}
		return nil
	})
}

func (s *OAuthProfileSessions) withRefreshAttempt(ctx context.Context, profile CallerProfile, token OAuthTokenSet) (OAuthTokenSet, error) {
	if validRefreshAttempt(token.refreshAttempt) {
		return token, nil
	}
	attempt, err := newRefreshAttempt()
	if err != nil {
		return OAuthTokenSet{}, authorizationError("oauth_refresh_attempt_unstored", refreshAttemptUnstored)
	}
	result := token.withRefreshAttempt(attempt)
	err = s.custodySection(ctx, profile.Name, func(current CallerProfile) error {
		stored, err := s.loadToken(ctx, current)
		if err != nil {
			return err
		}
		if current.CredentialRef != profile.CredentialRef || !stored.sameChain(token) {
			result = token
			return nil
		}
		if validRefreshAttempt(stored.refreshAttempt) {
			result = token.withRefreshAttempt(stored.refreshAttempt)
			return nil
		}
		return s.credentials.Put(ctx, current.CredentialRef, stored.withRefreshAttempt(attempt))
	})
	if err != nil {
		if _, ok := AsError(err); ok {
			return OAuthTokenSet{}, err
		}
		return OAuthTokenSet{}, authorizationError("oauth_refresh_attempt_unstored", refreshAttemptUnstored)
	}
	return result, nil
}

const refreshAttemptUnstored = "The credential store could not record this refresh before it was sent, " +
	"so the refresh was not sent. The stored credential is unchanged and still " +
	"valid. Retry when the credential store is available."

func (s *OAuthProfileSessions) discoverServer(ctx context.Context, profile CallerProfile) (authorizationServerMetadata, error) {
	metadata, err := requireOAuth(profile)
	if err != nil {
		return authorizationServerMetadata{}, err
	}
	var server authorizationServerMetadata
	if metadata.ProtectedResourceMetadataURL != nil && *metadata.ProtectedResourceMetadataURL != "" &&
		metadata.Resource != nil && *metadata.Resource != "" {
		_, server, err = s.discovery.discover(ctx, *metadata.ProtectedResourceMetadataURL, *metadata.Resource)
	} else {
		var located mcpOAuthDiscoveryResult
		located, err = s.endpointDiscovery.discover(ctx, profile.Endpoint, metadata.Scope)
		server = located.AuthorizationServer
	}
	if err != nil {
		return authorizationServerMetadata{}, err
	}
	if server.Issuer != metadata.Issuer || server.TokenEndpoint != metadata.TokenEndpoint {
		return authorizationServerMetadata{}, authorizationError("oauth_profile_server_changed",
			"The OAuth server changed; browser authorization is required again.")
	}
	return server, nil
}

// metadataForRefreshedToken is _metadata_for_refreshed_token.
func metadataForRefreshedToken(metadata ProfileOAuthMetadata, token OAuthTokenSet) (ProfileOAuthMetadata, error) {
	cardKind := ""
	if token.CardKind != nil {
		cardKind = pyStrip(*token.CardKind)
	}
	if cardKind == "" {
		return ProfileOAuthMetadata{}, authorizationError("oauth_card_kind_missing",
			"The refreshed OAuth credential did not declare its delegated Card kind.")
	}
	if metadata.CardKind != cardKind {
		return ProfileOAuthMetadata{}, authorizationError("oauth_profile_card_kind_mismatch",
			"The refreshed OAuth credential belongs to a different Card kind.")
	}
	if wholeCardKind(cardKind) {
		metadata.ProtectedResourceMetadataURL, metadata.Resource = nil, nil
		metadata.CardKind = cardKind
		return metadata, nil
	}
	if cardKind != CardKindConnector {
		return ProfileOAuthMetadata{}, authorizationError("oauth_profile_card_kind_invalid",
			"The refreshed OAuth credential declared an invalid Card kind.")
	}
	if metadata.ProtectedResourceMetadataURL == nil || *metadata.ProtectedResourceMetadataURL == "" ||
		metadata.Resource == nil || *metadata.Resource == "" {
		return ProfileOAuthMetadata{}, authorizationError("oauth_profile_resource_missing",
			"A connector OAuth profile requires its protected resource.")
	}
	metadata.CardKind = cardKind
	return metadata, nil
}

// replaceToken is _replace_token for a refreshed token: the credential first,
// then the profile record, the credential rolled back if the record fails.
func (s *OAuthProfileSessions) replaceToken(ctx context.Context, profile CallerProfile, previous *OAuthTokenSet, replacement OAuthTokenSet) error {
	return s.replaceTokenWith(ctx, profile, previous, replacement, nil)
}

// replaceTokenWith is _replace_token: oauth replaces the profile's metadata,
// or nil derives it from the refreshed token.
func (s *OAuthProfileSessions) replaceTokenWith(ctx context.Context, profile CallerProfile, previous *OAuthTokenSet,
	replacement OAuthTokenSet, oauth *ProfileOAuthMetadata) error {
	current, err := requireOAuth(profile)
	if err != nil {
		return err
	}
	var replacementOAuth ProfileOAuthMetadata
	if oauth != nil {
		replacementOAuth = *oauth
	} else if replacementOAuth, err = metadataForRefreshedToken(current, replacement); err != nil {
		return err
	}
	if current.CardKind != "" && replacementOAuth.CardKind != current.CardKind {
		return authorizationError("oauth_profile_card_kind_mismatch", "The OAuth credential belongs to a different Card kind.")
	}
	if err := s.credentials.Put(ctx, profile.CredentialRef, replacement); err != nil {
		return err
	}
	updated, err := profile.withOAuthReplaced(replacementOAuth, s.timestamp())
	if err == nil {
		err = s.profiles.Update(ctx, updated)
	}
	if err != nil {
		var rollback error
		if previous == nil {
			_, rollback = s.credentials.Remove(ctx, profile.CredentialRef)
		} else {
			rollback = s.credentials.Put(ctx, profile.CredentialRef, *previous)
		}
		if rollback != nil {
			return authorizationError("oauth_profile_store_rollback_failed",
				"The OAuth profile metadata update failed and its previous credential could not be restored.")
		}
		return err
	}
	return nil
}

func (s *OAuthProfileSessions) loadToken(ctx context.Context, profile CallerProfile) (OAuthTokenSet, error) {
	token, ok, err := s.credentials.Get(ctx, profile.CredentialRef)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	if !ok {
		return OAuthTokenSet{}, authorizationError("oauth_profile_credential_missing",
			"The OAuth profile credential is missing. Revoke its recorded access_id in Connection Hub before removing local profile state.")
	}
	return tokenForProfile(profile, token, true)
}

// tokenForProfile is _token_for_profile.
func tokenForProfile(profile CallerProfile, token OAuthTokenSet, requireExplicit bool) (OAuthTokenSet, error) {
	if token.AccessID == nil {
		if requireExplicit {
			return OAuthTokenSet{}, authorizationError("oauth_profile_access_id_mismatch",
				"The stored OAuth credential does not match its caller card.")
		}
		return token.withAccessID(profile.AccessID), nil
	}
	tokenAccessID, err := ValidateAccessID(*token.AccessID)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	if profile.AccessID == nil || tokenAccessID != *profile.AccessID {
		return OAuthTokenSet{}, authorizationError("oauth_profile_access_id_mismatch",
			"The OAuth credential does not match its caller card.")
	}
	profileKind := ""
	if profile.OAuth != nil {
		profileKind = profile.OAuth.CardKind
	}
	tokenKind := ""
	if token.CardKind != nil {
		tokenKind = *token.CardKind
	}
	if profile.AuthType == AuthTypeOAuth && tokenKind == "" {
		return OAuthTokenSet{}, authorizationError("oauth_card_kind_missing",
			"The OAuth credential does not declare its delegated Card kind.")
	}
	if profileKind != tokenKind {
		return OAuthTokenSet{}, authorizationError("oauth_profile_card_kind_mismatch",
			"The OAuth credential does not match its caller Card kind.")
	}
	return token, nil
}

func requireOAuth(profile CallerProfile) (ProfileOAuthMetadata, error) {
	if profile.AuthType != AuthTypeOAuth || profile.OAuth == nil {
		return ProfileOAuthMetadata{}, profileError("profile_not_oauth", "Caller profile '"+profile.Name+"' is not OAuth-backed.")
	}
	return *profile.OAuth, nil
}

func (s *OAuthProfileSessions) requireOAuthProfile(ctx context.Context, profileName string) (CallerProfile, error) {
	name, err := ValidateName(profileName)
	if err != nil {
		return CallerProfile{}, err
	}
	profile, err := s.profiles.Require(ctx, name)
	if err != nil {
		return CallerProfile{}, err
	}
	if _, err := requireOAuth(profile); err != nil {
		return CallerProfile{}, err
	}
	return profile, nil
}

// prepareLock is _prepare_lock.
func (s *OAuthProfileSessions) prepareLock(lockPath string) error {
	parent := filepath.Dir(s.profiles.Path())
	if err := os.MkdirAll(parent, 0o700); err != nil {
		return authorizationError("oauth_profile_directory_permissions", "Connection Hub cannot secure its OAuth profile directory.")
	}
	if info, err := os.Lstat(lockPath); err == nil && info.Mode()&os.ModeSymlink != 0 {
		return authorizationError("oauth_profile_lock_symlink_rejected", "Connection Hub refuses to use a symbolic link as a profile lock.")
	}
	if err := os.Chmod(parent, 0o700); err != nil {
		return authorizationError("oauth_profile_directory_permissions", "Connection Hub cannot secure its OAuth profile directory.")
	}
	return nil
}

// timedLock is _timed_lock: one OAuth file lock, its wait bounded by 10 s.
func (s *OAuthProfileSessions) timedLock(ctx context.Context, lockPath, timeoutMessage string) (func(), error) {
	if err := s.prepareLock(lockPath); err != nil {
		return nil, err
	}
	lock, err := acquireFileLock(ctx, lockPath, oauthLockTimeout)
	if errors.Is(err, errLockTimeout) {
		return nil, authorizationError("oauth_profile_lock_timeout", timeoutMessage)
	}
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, authorizationError("oauth_profile_lock_failed", "Connection Hub cannot secure its OAuth profile lock.")
	}
	if err := chmodLock(lockPath); err != nil {
		lock.release()
		return nil, err
	}
	return lock.release, nil
}

// chmodLock is _secure_lock.
func chmodLock(lockPath string) error {
	if err := os.Chmod(lockPath, 0o600); err != nil {
		return authorizationError("oauth_profile_lock_failed", "Connection Hub cannot secure its OAuth profile lock.")
	}
	return nil
}

func (s *OAuthProfileSessions) credentialLockPath(credentialRef string) string {
	digest := sha256.Sum256([]byte(KeyringServiceOAuthProfile + "\x00" + credentialRef))
	return filepath.Join(s.credentialLockDir, "cred-"+hex.EncodeToString(digest[:])[:32]+".lock")
}

func (s *OAuthProfileSessions) credentialLock(ctx context.Context, credentialRef string) (func(), error) {
	if s.beforeCredentialLock != nil {
		s.beforeCredentialLock(credentialRef)
	}
	lockPath := s.credentialLockPath(credentialRef)
	if err := os.MkdirAll(s.credentialLockDir, 0o700); err != nil {
		return nil, authorizationError("oauth_profile_directory_permissions", "Connection Hub cannot secure its credential lock directory.")
	}
	if err := os.Chmod(s.credentialLockDir, 0o700); err != nil {
		return nil, authorizationError("oauth_profile_directory_permissions", "Connection Hub cannot secure its credential lock directory.")
	}
	return s.timedLock(ctx, lockPath, oauthLockTimeoutReason)
}

// custodySection is _custody_section: the profile's credential lock, the
// record read again under the store-wide lock held only for that read, and
// operation run under the credential lock alone.
func (s *OAuthProfileSessions) custodySection(ctx context.Context, profileName string, operation func(CallerProfile) error) error {
	for range 2 {
		first, err := s.requireOAuthProfile(ctx, profileName)
		if err != nil {
			return err
		}
		releaseCredential, err := s.credentialLock(ctx, first.CredentialRef)
		if err != nil {
			return err
		}
		releaseTransaction, err := s.timedLock(ctx, s.transactionLock, oauthLockTimeoutReason)
		if err != nil {
			releaseCredential()
			return err
		}
		current, err := s.requireOAuthProfile(ctx, profileName)
		releaseTransaction()
		if err != nil {
			releaseCredential()
			return err
		}
		if current.CredentialRef == first.CredentialRef {
			err := operation(current)
			releaseCredential()
			return err
		}
		releaseCredential()
	}
	return authorizationError("oauth_profile_credential_changed",
		"The OAuth profile's credential changed twice while it was being read; retry.")
}

// refreshSlot is _refresh_slot: one refresh at a time per profile.
func (s *OAuthProfileSessions) refreshSlot(ctx context.Context, profileName string) (func(), error) {
	if err := requireCanonicalName(profileName); err != nil {
		return nil, err
	}
	return s.timedLock(ctx, s.profiles.Path()+"."+profileName+".oauth.refresh.lock",
		"Timed out waiting for this profile's OAuth refresh lock.")
}

// requireCanonicalName refuses a name that ValidateName would change or
// reject. Every function that derives a path, lock or key from a profile name
// checks it, so a caller that skipped validation fails before any file is made.
func requireCanonicalName(name string) error {
	canonical, err := ValidateName(name)
	if err != nil {
		return err
	}
	if canonical != name {
		return profileError("invalid_name", "The profile name must be passed in its canonical form.")
	}
	return nil
}
