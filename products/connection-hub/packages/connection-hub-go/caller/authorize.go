// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
	"math"
	"reflect"
	"strings"
	"time"
)

const defaultAuthorizationTimeout = 300 * time.Second

// ProbeResult is what the endpoint check after a sign-in found
// (connection_hub.caller.models.ProbeResult). ServerName and ServerVersion
// are nil when the server sent no serverInfo.
type ProbeResult struct {
	ToolCount     int     `json:"tool_count"`
	ServerName    *string `json:"server_name"`
	ServerVersion *string `json:"server_version"`
}

// ProbeRemoteTools is probe_remote_tools: open the governed MCP connection
// with bearer, list the tools once, and close it.
func ProbeRemoteTools(ctx context.Context, endpoint string, bearer Bearer) (ProbeResult, error) {
	remote, err := ConnectRemoteTools(ctx, endpoint, bearer)
	if err != nil {
		return ProbeResult{}, err
	}
	defer remote.Close()
	tools, err := remote.ListTools(ctx, "")
	if err != nil {
		if ctx.Err() != nil {
			return ProbeResult{}, ctx.Err()
		}
		if e, ok := AsError(err); ok && e.Kind == KindUpstream {
			return ProbeResult{}, err
		}
		return ProbeResult{}, upstreamError("mcp_connection_failed", connectionHubMCPMessages["mcp_connection_failed"]).withCause(err)
	}
	result := ProbeResult{ToolCount: len(tools.Tools)}
	if info := remote.ServerInfo(); info != (Implementation{}) {
		name, version := info.Name, info.Version
		result.ServerName, result.ServerVersion = &name, &version
	}
	return result, nil
}

// ProbeFunc checks a new credential against its endpoint (ProbeRemoteTools by default).
type ProbeFunc func(ctx context.Context, endpoint string, bearer Bearer) (ProbeResult, error)

// OAuthProfileAuthorizationResult is the profile a sign-in stored and the
// endpoint check that preceded it.
type OAuthProfileAuthorizationResult struct {
	Profile CallerProfile
	Probe   ProbeResult
}

// AuthorizeOptions are oauth_profile_sessions.authorize's parameters.
type AuthorizeOptions struct {
	Name     string // the new profile's name
	Endpoint string // the Connection Hub MCP endpoint
	// Scope overrides everything, the server's challenge included.
	Scope string
	// DefaultScope is the claims the caller's operations need; a server's
	// challenge wins over it, and it wins over the advertised set.
	DefaultScope string
	// ClientName is the registered client's name; "" means DefaultClientName.
	ClientName string
	// ClientMetadata is extra client identification for a dynamic
	// registration; it decides WholeCard when that is nil.
	ClientMetadata map[string]any
	// ProvisionedClientID uses a client the server already knows.
	ProvisionedClientID string
	// ClientMetadataURL uses a client metadata document (CIMD) where the
	// server supports it.
	ClientMetadataURL string
	// WholeCard asks for a credential for the whole Card rather than this
	// endpoint's resource; nil decides from ClientMetadata.
	WholeCard *bool
	// CallbackPort fixes the loopback callback's port (browser only).
	CallbackPort *int
	// Device uses the device authorization grant instead of the browser;
	// DevicePresenter is then required.
	Device          bool
	DevicePresenter DevicePresenter
	// Succeeds names the Card this one takes over from; device login only.
	Succeeds *Succession
	// Timeout bounds the wait for the person; 0 means 300 seconds.
	Timeout time.Duration
	// BrowserOpener shows the authorization page; nil means DefaultBrowserOpener.
	BrowserOpener BrowserOpener
	// OnServerAway hears, before each wait, that the server is away for a
	// moment: its HTTP status and the seconds until it is asked again.
	OnServerAway func(status int, seconds float64)
}

// Succession asks for a Card with which this caller takes over from another
// caller of the same person: the server gives it no more than the predecessor
// holds. This caller proves the Card it runs with already.
type Succession struct {
	ProofProfile        string // the profile of the Card this caller runs with
	PredecessorAccessID string // the Card it takes over from
}

// ReconnectOptions are oauth_profile_sessions.reconnect's parameters.
type ReconnectOptions struct {
	CallbackPort    *int
	Device          bool
	DevicePresenter DevicePresenter
	Timeout         time.Duration // 0 means 300 seconds
	BrowserOpener   BrowserOpener
	OnServerAway    func(status int, seconds float64) // as in AuthorizeOptions
}

// timeoutSeconds is the wait for the person: 0 means the default, and a
// negative wait is Python's, bounded below to one second.
func timeoutSeconds(timeout time.Duration) (time.Duration, float64) {
	if timeout == 0 {
		timeout = defaultAuthorizationTimeout
	}
	// The device poll reads a negative number as no bound; a negative wait
	// is Python's max(1.0, timeout_seconds) there, as it is for the callback.
	return timeout, math.Max(0, timeout.Seconds())
}

// Authorize is oauth_profile_sessions.authorize: sign in at endpoint in the
// browser (PKCE through a loopback callback) or by device login, check the
// credential against the endpoint, and store it with a new OAuth profile, in
// the same files and credential-store entries as the Python caller. A grant
// that cannot be stored is revoked.
func (s *OAuthProfileSessions) Authorize(ctx context.Context, options AuthorizeOptions) (OAuthProfileAuthorizationResult, error) {
	var none OAuthProfileAuthorizationResult
	profileName, err := ValidateName(options.Name)
	if err != nil {
		return none, err
	}
	target, err := ValidateEndpoint(options.Endpoint)
	if err != nil {
		return none, err
	}
	release, err := s.authorizationSlot(ctx, profileName, false)
	if err != nil {
		return none, err
	}
	defer release()
	if err := s.VerifyCredentialStore(ctx); err != nil {
		return none, err
	}
	wait := newSignInWait(s.deviceClock, options.OnServerAway)
	located, err := askPatiently(ctx, wait, func() (mcpOAuthDiscoveryResult, error) {
		return s.endpointDiscovery.discover(ctx, target, options.DefaultScope)
	})
	if err != nil {
		return none, err
	}
	selectedScope := options.Scope
	if selectedScope == "" {
		selectedScope = located.Scope
	}
	selectedScope = pyStrip(selectedScope)
	useWholeCard := clientUsesFullCardCatalog(options.ClientMetadata)
	if options.WholeCard != nil {
		useWholeCard = *options.WholeCard
	}
	authorizationResource := ""
	if !useWholeCard {
		authorizationResource = located.ProtectedResource.Resource
	}
	clientName := options.ClientName
	if clientName == "" {
		clientName = DefaultClientName
	}
	registration := registrationRequest{clientName: clientName, clientMetadata: options.ClientMetadata,
		provisionedClientID: options.ProvisionedClientID, clientMetadataURL: options.ClientMetadataURL}
	timeout, seconds := timeoutSeconds(options.Timeout)
	var grant oauthGrant
	if options.Device {
		if options.DevicePresenter == nil {
			return none, authorizationError("oauth_device_authorization_unavailable", "Device authorization is unavailable in this process.")
		}
		if options.Succeeds != nil && !located.AuthorizationServer.SupportsDeviceSuccession {
			// It would read the request as an ordinary sign-in, for a Card that nothing narrows.
			return none, authorizationError("oauth_succession_unsupported", "The authorization server can't give a Card that takes over from another yet.")
		}
		succession, err := s.successionProof(ctx, options.Succeeds, target)
		if err != nil {
			return none, err
		}
		grant, err = s.oauth.authorizeDevice(ctx, s.deviceClock, deviceAuthorization{
			protectedResourceMetadataURL: located.ProtectedResourceMetadataURL, resource: located.ProtectedResource,
			server: located.AuthorizationServer, authorizationResource: authorizationResource, scope: selectedScope,
			registration: registration, succession: succession, presenter: options.DevicePresenter, timeoutSeconds: seconds, wait: wait,
		})
		if err != nil {
			return none, err
		}
	} else {
		if options.Succeeds != nil {
			return none, authorizationError("oauth_succession_device_only", "A Card that takes over from another is asked for by device login.")
		}
		grant, err = s.oauth.authorizeBrowser(ctx, browserAuthorization{
			protectedResourceMetadataURL: located.ProtectedResourceMetadataURL, resource: located.ProtectedResource,
			server: located.AuthorizationServer, authorizationResource: authorizationResource, scope: selectedScope,
			registration: registration, callbackPort: options.CallbackPort, timeout: timeout, opener: options.BrowserOpener, wait: wait,
		})
	}
	if err != nil {
		return none, err
	}
	accessID := grantAccessID(grant)
	if accessID == "" {
		err := authorizationError("oauth_access_id_missing", "The OAuth credential is not bound to a delegated caller card.")
		return none, s.revokeGrant(ctx, grant, err)
	}
	grantScope := grant.token.Scope
	if grantScope == "" {
		grantScope = selectedScope
	}
	metadata, err := metadataFromGrant(grant, grantScope)
	if err != nil {
		return none, s.revokeGrant(ctx, grant, err)
	}
	// As in Python, a refusal from here to the probe leaves the grant unrevoked.
	profile, err := s.createOAuthProfile(profileName, target, accessID, metadata)
	if err != nil {
		return none, err
	}
	bound, err := tokenForProfile(profile, grant.token, false)
	if err != nil {
		return none, err
	}
	probe, err := s.probe(ctx, profile.Endpoint, bound.AccessToken())
	if err != nil {
		return none, s.revokeGrant(ctx, grant, err)
	}
	releaseCredential, err := s.credentialLock(ctx, profile.CredentialRef)
	if err != nil {
		return none, s.revokeGrant(ctx, grant, err)
	}
	// The credential and its profile are one commit; once it starts, a
	// cancellation of ctx no longer interrupts it.
	err = s.storeNewProfile(context.WithoutCancel(ctx), profile, bound)
	releaseCredential()
	if err != nil {
		return none, s.revokeGrant(ctx, grant, err)
	}
	return OAuthProfileAuthorizationResult{Profile: profile, Probe: probe}, nil
}

// grantAccessID is validate_access_id(grant.token.access_id), "" for None or invalid.
func grantAccessID(grant oauthGrant) string {
	if grant.token.AccessID == nil {
		return ""
	}
	accessID, err := ValidateAccessID(*grant.token.AccessID)
	if err != nil {
		return ""
	}
	return accessID
}

// createOAuthProfile is CallerProfile.create_oauth with a new credential reference.
func (s *OAuthProfileSessions) createOAuthProfile(name, endpoint, accessID string, metadata ProfileOAuthMetadata) (CallerProfile, error) {
	if err := metadata.Verify(); err != nil {
		return CallerProfile{}, err
	}
	credentialRef, err := s.newCredentialRef()
	if err != nil {
		return CallerProfile{}, authorizationError("oauth_profile_store_failed", "Connection Hub could not create a credential reference.")
	}
	now := s.timestamp()
	return CallerProfile{Name: name, Endpoint: endpoint, CredentialRef: credentialRef, AccessID: &accessID,
		AuthType: AuthTypeOAuth, OAuth: &metadata, CreatedAt: now, UpdatedAt: now}, nil
}

// storeNewProfile saves the credential and then its profile. Only a
// definitive lost-session response permits another credential write.
func (s *OAuthProfileSessions) storeNewProfile(ctx context.Context, profile CallerProfile, token OAuthTokenSet) error {
	err := s.credentials.Put(ctx, profile.CredentialRef, token)
	if errors.Is(err, errSecretServiceNoSession) {
		// Secret Service opens a new session for the second write.
		err = s.credentials.Put(ctx, profile.CredentialRef, token)
	}
	if err != nil {
		return err
	}
	if err := s.profiles.Add(ctx, profile); err != nil {
		_, _ = s.credentials.Remove(ctx, profile.CredentialRef)
		return err
	}
	return nil
}

// metadataFromGrant is _metadata_from_grant.
func metadataFromGrant(grant oauthGrant, scope string) (ProfileOAuthMetadata, error) {
	cardKind := ""
	if grant.token.CardKind != nil {
		cardKind = pyStrip(*grant.token.CardKind)
	}
	if cardKind == "" {
		return ProfileOAuthMetadata{}, authorizationError("oauth_card_kind_missing",
			"The OAuth credential did not declare its delegated Card kind.")
	}
	if !oauthCardKind(cardKind) {
		return ProfileOAuthMetadata{}, authorizationError("oauth_profile_card_kind_invalid",
			"The OAuth credential declared an invalid delegated Card kind.")
	}
	metadata := ProfileOAuthMetadata{
		Issuer:        grant.server.Issuer,
		TokenEndpoint: grant.server.TokenEndpoint,
		ClientID:      grant.registration.ClientID,
		ClientSource:  grant.registration.Source,
		Scope:         scope,
		CardKind:      cardKind,
	}
	if !wholeCardKind(cardKind) {
		metadataURL, resource := grant.protectedResourceMetadataURL, grant.resource.Resource
		metadata.ProtectedResourceMetadataURL, metadata.Resource = &metadataURL, &resource
	}
	if grant.server.RevocationEndpoint != "" {
		revocation := grant.server.RevocationEndpoint
		metadata.RevocationEndpoint = &revocation
	}
	if grant.registration.ClientMetadataURL != "" {
		clientMetadataURL := grant.registration.ClientMetadataURL
		metadata.ClientMetadataURL = &clientMetadataURL
	}
	return metadata, nil
}

// revokeGrant revokes an unrecorded grant even when ctx is cancelled. If
// cleanup fails during first sign-in, keep both error codes for diagnosis.
func (s *OAuthProfileSessions) revokeGrant(ctx context.Context, grant oauthGrant, firstFailure error) error {
	token, hint := grant.token.accessToken, "access_token"
	if grant.token.refreshToken != "" {
		token, hint = grant.token.refreshToken, "refresh_token"
	}
	if err := s.oauth.revoke(context.WithoutCancel(ctx), grant.server, grant.registration, token, hint); err != nil {
		suffix := ""
		if accessID := grantAccessID(grant); accessID != "" {
			suffix = " Recorded access_id: " + accessID + "."
		}
		failure := authorizationError("oauth_profile_cleanup_failed",
			"The OAuth profile could not be stored or revoked; revoke its caller card in Connection Hub."+suffix)
		if firstFailure != nil {
			failure.Details = map[string]any{
				"first_failure_code":   signInFailureCode(firstFailure),
				"cleanup_failure_code": signInFailureCode(err),
			}
		}
		return failure
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	return firstFailure
}

// signInFailureCode returns a fixed category safe to share.
func signInFailureCode(err error) string {
	switch code := CodeOf(err); code {
	case "oauth_access_id_missing", "oauth_card_kind_missing", "oauth_profile_card_kind_invalid",
		"mcp_authorization_rejected", "mcp_connection_closed", "mcp_connection_failed", "mcp_connection_timeout",
		"mcp_endpoint_invalid", "mcp_endpoint_unreachable", "mcp_rate_limited",
		"oauth_profile_directory_permissions", "oauth_profile_lock_failed", "oauth_profile_lock_symlink_rejected",
		"oauth_profile_lock_timeout", "oauth_profile_store_failed", "oauth_profile_store_locked",
		"oauth_profile_store_missing", "oauth_profile_store_probe_failed", "oauth_profile_store_rollback_failed",
		"oauth_profile_store_session_lost", "oauth_profile_store_write_failed", "unavailable_oauth_profile_store",
		"profile_exists", "state_write_failed",
		"oauth_endpoint_invalid", "oauth_response_invalid", "oauth_response_too_large",
		"oauth_token_request_failed", "oauth_revocation_unsupported", "oauth_value_invalid":
		return code
	}
	switch {
	case errors.Is(err, context.Canceled):
		return "context_canceled"
	case errors.Is(err, context.DeadlineExceeded):
		return "context_deadline_exceeded"
	default:
		return "unclassified"
	}
}

// authorizationSlot is _authorization_slot: one sign-in per profile name,
// for a profile that must not exist yet (authorize) or must exist (reconnect).
func (s *OAuthProfileSessions) authorizationSlot(ctx context.Context, profileName string, requireExisting bool) (func(), error) {
	if err := requireCanonicalName(profileName); err != nil {
		return nil, err
	}
	lockPath := s.profiles.Path() + "." + profileName + ".oauth.authorize.lock"
	if err := s.prepareLock(lockPath); err != nil {
		return nil, err
	}
	lock, err := acquireFileLock(ctx, lockPath, oauthLockTimeout)
	if errors.Is(err, errLockTimeout) {
		return nil, authorizationError("oauth_profile_authorization_in_progress", "Another browser authorization is active for this profile.")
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
	existing, err := s.profiles.Get(ctx, profileName)
	if err != nil {
		lock.release()
		return nil, err
	}
	if requireExisting && existing == nil {
		lock.release()
		return nil, profileError("profile_not_found", "Caller profile '"+profileName+"' does not exist.")
	}
	if !requireExisting && existing != nil {
		lock.release()
		return nil, profileError("profile_exists", "Caller profile '"+profileName+"' already exists.")
	}
	return lock.release, nil
}

// probeCleanupTimeout bounds the removal of VerifyCredentialStore's disposable
// value, which runs even after the caller's context is cancelled.
const probeCleanupTimeout = 10 * time.Second

// VerifyCredentialStore is verify_credential_store: write, read back and
// remove a disposable value, so a sign-in never starts against a store that
// cannot hold its result.
func (s *OAuthProfileSessions) VerifyCredentialStore(ctx context.Context) error {
	credentialRef, err := tokenHex(16)
	if err != nil {
		return authorizationError("oauth_profile_store_probe_failed", "The OAuth profile store did not return its disposable check value.")
	}
	accessToken, err := tokenURLSafe(32)
	if err != nil {
		return authorizationError("oauth_profile_store_probe_failed", "The OAuth profile store did not return its disposable check value.")
	}
	suffix, err := tokenHex(8)
	if err != nil {
		return authorizationError("oauth_profile_store_probe_failed", "The OAuth profile store did not return its disposable check value.")
	}
	accessID := "credential-store-probe-" + suffix
	token := OAuthTokenSet{accessToken: accessToken, TokenType: "Bearer", AccessID: &accessID}
	if err := s.credentials.Put(ctx, credentialRef, token); err != nil {
		return err
	}
	var result error
	stored, found, err := s.credentials.Get(ctx, credentialRef)
	switch {
	case err != nil:
		result = err
	case !found || !stored.equal(token):
		result = authorizationError("oauth_profile_store_probe_failed", "The OAuth profile store did not return its disposable check value.")
	}
	// The disposable value is stored now: its removal must not depend on the
	// caller's context, or a cancellation during Get would strand it.
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), probeCleanupTimeout)
	defer cancel()
	removed, err := s.credentials.Remove(cleanup, credentialRef)
	if err != nil {
		return err
	}
	if !removed {
		return authorizationError("oauth_profile_store_probe_cleanup_failed", "The disposable OAuth profile value could not be removed.")
	}
	return result
}

// successionProof reads what proves the Card this caller runs with: its own
// client and its latest refresh token, read under the credential's lock.
// The profile must be at the same endpoint, so the token goes nowhere else.
func (s *OAuthProfileSessions) successionProof(ctx context.Context, succeeds *Succession, endpoint string) (*successionProof, error) {
	if succeeds == nil {
		return nil, nil
	}
	name, err := ValidateName(succeeds.ProofProfile)
	if err != nil {
		return nil, err
	}
	predecessor, err := oauthValue(succeeds.PredecessorAccessID, 256)
	if err != nil {
		return nil, err
	}
	profile, err := s.requireOAuthProfile(ctx, name)
	if err != nil {
		return nil, err
	}
	unproven := authorizationError("oauth_succession_proof_missing", "The Card this caller runs with can't be proven here.")
	accessID, clientID := profile.AccessIDValue(), pyStrip(profile.OAuth.ClientID)
	if profile.Endpoint != endpoint || accessID == "" || clientID == "" || accessID == predecessor {
		return nil, unproven
	}
	releaseCredential, err := s.credentialLock(ctx, profile.CredentialRef)
	if err != nil {
		return nil, err
	}
	held, found, err := s.credentials.Get(context.WithoutCancel(ctx), profile.CredentialRef)
	releaseCredential()
	if err != nil {
		return nil, err
	}
	if !found || !held.HasRefreshToken() {
		return nil, unproven
	}
	return &successionProof{accessID: accessID, predecessorAccessID: predecessor, clientID: clientID, refreshToken: held.refreshToken}, nil
}

// Reconnect is oauth_profile_sessions.reconnect: sign in again for an
// existing OAuth profile with its recorded client, and replace its
// credential, keeping the same caller Card. A grant for another client or
// Card is revoked; a failure after the matching grant never revokes the Card.
func (s *OAuthProfileSessions) Reconnect(ctx context.Context, profileName string, options ReconnectOptions) (OAuthProfileAuthorizationResult, error) {
	var none OAuthProfileAuthorizationResult
	name, err := ValidateName(profileName)
	if err != nil {
		return none, err
	}
	release, err := s.authorizationSlot(ctx, name, true)
	if err != nil {
		return none, err
	}
	defer release()
	if err := s.VerifyCredentialStore(ctx); err != nil {
		return none, err
	}
	profile, err := s.requireOAuthProfile(ctx, name)
	if err != nil {
		return none, err
	}
	metadata := *profile.OAuth
	clientID := pyStrip(metadata.ClientID)
	if clientID == "" {
		return none, authorizationError("oauth_reconnect_client_id_missing",
			"The OAuth profile needs its recorded client identifier before it can reconnect.")
	}
	wait := newSignInWait(s.deviceClock, options.OnServerAway)
	located, err := askPatiently(ctx, wait, func() (mcpOAuthDiscoveryResult, error) {
		return s.endpointDiscovery.discover(ctx, profile.Endpoint, metadata.Scope)
	})
	if err != nil {
		return none, err
	}
	useWholeCard := wholeCardKind(metadata.CardKind)
	if err := verifyReconnectEndpoint(metadata, located, !useWholeCard); err != nil {
		return none, err
	}
	authorizationResource := ""
	if !useWholeCard {
		authorizationResource = located.ProtectedResource.Resource
	}
	registration := registrationRequest{clientName: DefaultClientName, provisionedClientID: clientID}
	timeout, seconds := timeoutSeconds(options.Timeout)
	var grant oauthGrant
	if options.Device {
		if options.DevicePresenter == nil {
			return none, authorizationError("oauth_device_authorization_unavailable", "Device authorization is unavailable in this process.")
		}
		// The Card's last refresh token proves this machine held it; the
		// server re-authorizes an existing Card by device login only with it.
		releaseCredential, err := s.credentialLock(ctx, profile.CredentialRef)
		if err != nil {
			return none, err
		}
		held, found, err := s.credentials.Get(context.WithoutCancel(ctx), profile.CredentialRef)
		releaseCredential()
		if err != nil {
			return none, err
		}
		continuity := ""
		if found {
			continuity = held.refreshToken
		}
		grant, err = s.oauth.authorizeDevice(ctx, s.deviceClock, deviceAuthorization{
			protectedResourceMetadataURL: located.ProtectedResourceMetadataURL, resource: located.ProtectedResource,
			server: located.AuthorizationServer, authorizationResource: authorizationResource, scope: metadata.Scope,
			registration: registration, requestedAccessID: profile.AccessIDValue(), continuityRefreshToken: continuity,
			presenter: options.DevicePresenter, timeoutSeconds: seconds, wait: wait,
		})
		if err != nil {
			deviceEndpoint := located.AuthorizationServer.DeviceAuthorizationEndpoint
			if deviceContinuityRefusal(err, deviceEndpoint) {
				return none, authorizationError("oauth_reconnect_card_continuity_required",
					"The server re-authorizes an existing Card by device login only "+
						"with proof that this machine held it, and this profile's stored "+
						"credential does not prove it. The Card was not re-authorized.").withCause(err)
			}
			if deviceReconnectRefusal(err, deviceEndpoint) {
				return none, authorizationError("oauth_reconnect_device_client_unauthorized",
					"The server refused this profile's recorded OAuth client for device "+
						"login: it has not deployed the Connection Hub release that gives "+
						"existing clients device login (the Card continuity check). After "+
						"it is deployed, run the same device login again; the client and "+
						"the Card stay the same.").withCause(err)
			}
			return none, err
		}
	} else {
		grant, err = s.oauth.authorizeBrowser(ctx, browserAuthorization{
			protectedResourceMetadataURL: located.ProtectedResourceMetadataURL, resource: located.ProtectedResource,
			server: located.AuthorizationServer, authorizationResource: authorizationResource, scope: metadata.Scope,
			registration: registration, callbackPort: options.CallbackPort, timeout: timeout, opener: options.BrowserOpener, wait: wait,
		})
		if err != nil {
			return none, err
		}
	}
	if grant.registration.ClientID != clientID {
		if cleanup := s.revokeGrant(ctx, grant, nil); cleanup != nil {
			return none, cleanup
		}
		return none, authorizationError("oauth_reconnect_client_mismatch",
			"The new OAuth grant used a different client identifier and was revoked.")
	}
	accessID := grantAccessID(grant)
	if accessID != profile.AccessIDValue() {
		if cleanup := s.revokeGrant(ctx, grant, nil); cleanup != nil {
			return none, cleanup
		}
		mismatch := authorizationError("oauth_reconnect_card_mismatch",
			"The new OAuth grant belongs to a different caller Card and was revoked.")
		var received any
		if accessID != "" {
			received = accessID
		}
		mismatch.Details = map[string]any{"expected_access_id": optionalString(profile.AccessID), "received_access_id": received}
		return none, mismatch
	}
	replacement, err := tokenForProfile(profile, grant.token, true)
	if err != nil {
		return none, err
	}
	grantScope := grant.token.Scope
	if grantScope == "" {
		grantScope = metadata.Scope
	}
	replacementMetadata, err := metadataFromGrant(grant, grantScope)
	if err != nil {
		if cleanup := s.revokeGrant(ctx, grant, nil); cleanup != nil {
			return none, cleanup
		}
		return none, err
	}
	committed, err := s.commitReconnectedToken(ctx, profile, replacement, replacementMetadata)
	if err != nil {
		return none, matchingGrantFailure(err, false)
	}
	probe, err := s.probe(ctx, profile.Endpoint, replacement.AccessToken())
	if err != nil {
		return none, matchingGrantFailure(err, true)
	}
	return OAuthProfileAuthorizationResult{Profile: committed, Probe: probe}, nil
}

// safeEndpoint is the endpoint without its query and fragment, as a request
// failure's details name it.
func safeEndpoint(endpoint string) string {
	parsed, err := urlsplit(endpoint)
	if err != nil {
		return endpoint
	}
	return urlunsplit(splitURL{Scheme: parsed.Scheme, Netloc: parsed.Netloc, Path: parsed.Path})
}

// deviceContinuityRefusal is _device_continuity_refusal.
func deviceContinuityRefusal(err error, endpoint string) bool {
	e, ok := AsError(err)
	if !ok || e.Details == nil || endpoint == "" {
		return false
	}
	return e.Code == "oauth_token_request_failed" && e.Details["oauth_error"] == "card_continuity_required" &&
		e.Details["url"] == safeEndpoint(endpoint)
}

// deviceReconnectRefusal is _device_reconnect_refusal.
func deviceReconnectRefusal(err error, endpoint string) bool {
	e, ok := AsError(err)
	if !ok || e.Details == nil || endpoint == "" {
		return false
	}
	status, _ := e.Details["status"].(int)
	return e.Code == "oauth_token_request_failed" && e.Details["oauth_error"] == "unauthorized_client" &&
		status == 400 && e.Details["method"] == "POST" && e.Details["url"] == safeEndpoint(endpoint)
}

func optionalEqual(left *string, right string) bool {
	if left == nil {
		return right == ""
	}
	return *left == right
}

// verifyReconnectEndpoint is _verify_reconnect_endpoint.
func verifyReconnectEndpoint(metadata ProfileOAuthMetadata, located mcpOAuthDiscoveryResult, compareResource bool) error {
	server := located.AuthorizationServer
	changed := server.Issuer != metadata.Issuer || server.TokenEndpoint != metadata.TokenEndpoint ||
		!optionalEqual(metadata.RevocationEndpoint, server.RevocationEndpoint)
	if compareResource {
		changed = changed || !optionalEqual(metadata.ProtectedResourceMetadataURL, located.ProtectedResourceMetadataURL) ||
			!optionalEqual(metadata.Resource, located.ProtectedResource.Resource)
	}
	if changed {
		return authorizationError("oauth_profile_server_changed",
			"The OAuth endpoint identity changed; the recorded profile remains unchanged.")
	}
	return nil
}

// commitReconnectedToken is _commit_reconnected_token.
func (s *OAuthProfileSessions) commitReconnectedToken(ctx context.Context, expected CallerProfile, replacement OAuthTokenSet,
	metadata ProfileOAuthMetadata) (CallerProfile, error) {
	var committed CallerProfile
	err := s.custodySection(ctx, expected.Name, func(current CallerProfile) error {
		if !sameReconnectBinding(expected, current) {
			return authorizationError("oauth_profile_changed_during_reconnect",
				"The OAuth profile changed during browser authorization; the new grant was not stored.")
		}
		// Read and replace as one step a cancellation cannot split.
		uncancelled := context.WithoutCancel(ctx)
		previous, found, err := s.credentials.Get(uncancelled, current.CredentialRef)
		if err != nil {
			return err
		}
		var previousToken *OAuthTokenSet
		if found {
			previousToken = &previous
		}
		if err := s.replaceTokenWith(uncancelled, current, previousToken, replacement, &metadata); err != nil {
			return err
		}
		committed, err = s.requireOAuthProfile(uncancelled, current.Name)
		return err
	})
	return committed, err
}

// sameReconnectBinding is _require_same_reconnect_binding's comparison.
func sameReconnectBinding(expected, current CallerProfile) bool {
	return expected.Name == current.Name && expected.Endpoint == current.Endpoint &&
		expected.CredentialRef == current.CredentialRef && sameOptional(expected.AccessID, current.AccessID) &&
		expected.AuthType == current.AuthType && reflect.DeepEqual(expected.OAuth, current.OAuth) &&
		expected.CreatedAt == current.CreatedAt
}

// matchingGrantFailure is _matching_grant_failure: the failure after a
// same-Card grant, saying the Card was kept and whether the credential was stored.
func matchingGrantFailure(err error, credentialStored bool) error {
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return err
	}
	var code, message string
	details := map[string]any{}
	if e, ok := AsError(err); ok {
		code, message = e.Code, strings.TrimRightFunc(e.Message, pyIsSpace)
		for key, value := range e.Details {
			details[key] = value
		}
	} else if credentialStored {
		code, message = "oauth_reconnect_probe_failed", "The reconnected OAuth credential could not be checked."
	} else {
		code, message = "oauth_reconnect_commit_failed", "The reconnected OAuth credential could not be stored."
	}
	guidance := " The matching caller Card was not revoked. Correct the local failure" +
		" and retry reconnect; do not replace the Card."
	if credentialStored {
		guidance = " The same-Card credential was stored, but its endpoint probe failed." +
			" The caller Card remains active; retry the governed operation and do" +
			" not replace the Card."
	}
	failure := authorizationError(code, message+guidance).withCause(err)
	details["card_preserved"] = true
	details["credential_stored"] = credentialStored
	failure.Details = details
	return failure
}
