// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"sort"
	"strings"
)

// The ProfileService operations the client calls (connection_hub.caller.profiles).

// ProfileRemoval is what a removal took away: the profile, and how many MCP
// client installations still name it (only a forced Disconnect leaves any).
type ProfileRemoval struct {
	Profile               CallerProfile
	DanglingInstallations int
}

// DisconnectOptions are Disconnect's keyword arguments.
type DisconnectOptions struct {
	// Force disconnects a profile that MCP clients still name; they are
	// counted in ProfileRemoval.DanglingInstallations and left in place.
	Force bool
}

// oauthService is ProfileService._oauth_service.
func (s *CallerServices) oauthService() (*OAuthProfileSessions, error) {
	if s.OAuthProfileSessions == nil {
		return nil, profileError("oauth_profiles_unavailable",
			"OAuth-backed caller profiles are unavailable in this process.")
	}
	return s.OAuthProfileSessions, nil
}

// installationsForRemoval is ProfileService._installations_for_removal: the
// profile's installations, refused with profile_in_use unless force.
func (s *CallerServices) installationsForRemoval(ctx context.Context, profile CallerProfile, force bool) ([]ManagedInstallation, error) {
	installed, err := s.Installations.ForProfile(ctx, profile.Name)
	if err != nil {
		return nil, err
	}
	if len(installed) > 0 && !force {
		clients := make([]string, len(installed))
		for index, installation := range installed {
			clients[index] = installation.Client
		}
		sort.Strings(clients)
		return nil, profileError("profile_in_use",
			"Caller profile '"+profile.Name+"' is still installed for: "+strings.Join(clients, ", ")+
				". Remove those client entries first or use --force.")
	}
	return installed, nil
}

// ProbeProfile is profile_service.probe_profile: the profile's credential
// checked against its endpoint. An OAuth profile presents its current access
// token, refreshed first when it lapses; a static profile presents the bearer
// in the native store (credential_missing when there is none).
func (s *CallerServices) ProbeProfile(ctx context.Context, name string) (ProbeResult, error) {
	profile, err := s.Profiles.Require(ctx, name)
	if err != nil {
		return ProbeResult{}, err
	}
	if profile.AuthType == AuthTypeOAuth {
		sessions, err := s.oauthService()
		if err != nil {
			return ProbeResult{}, err
		}
		return sessions.Probe(ctx, profile.Name)
	}
	bearer, ok, err := s.Credentials.Get(ctx, profile.CredentialRef)
	if err != nil {
		return ProbeResult{}, err
	}
	if !ok {
		return ProbeResult{}, credentialError("credential_missing",
			"Caller profile '"+name+"' has no credential in the operating-system credential store.")
	}
	probe := s.probe
	if probe == nil {
		probe = ProbeRemoteTools
	}
	return probe(ctx, profile.Endpoint, bearer)
}

// Disconnect is profile_service.disconnect: revoke the profile's Card at its
// server, then remove its credential and record, as one credential-lock
// operation. The refresh token is revoked (the access token when there is
// none) at the revocation endpoint recorded at sign-in; if the record cannot
// be removed, the credential is put back. The record is read again under
// the credential lock: when it is gone or names another credential (it was
// replaced by a new sign-in under the same name meanwhile), nothing is
// revoked or removed (profile_changed). A profile that MCP clients still
// name is refused with profile_in_use unless options.Force.
func (s *CallerServices) Disconnect(ctx context.Context, name string, options DisconnectOptions) (ProfileRemoval, error) {
	profile, err := s.Profiles.Require(ctx, name)
	if err != nil {
		return ProfileRemoval{}, err
	}
	installed, err := s.installationsForRemoval(ctx, profile, options.Force)
	if err != nil {
		return ProfileRemoval{}, err
	}
	sessions, err := s.oauthService()
	if err != nil {
		return ProfileRemoval{}, err
	}
	removed, err := sessions.revokeAndRetire(ctx, profile)
	if err != nil {
		return ProfileRemoval{}, err
	}
	return ProfileRemoval{Profile: removed, DanglingInstallations: len(installed)}, nil
}

// RetireRevoked is profile_service.retire_revoked: forget an OAuth profile
// whose Card was revoked in Connection Hub and whose credential is gone from
// this machine. accessID must be the profile's exact recorded access_id. No
// network call, and it never writes or removes a credential: a credential
// still in custody is refused (oauth_profile_credential_present), and a
// record that changed meanwhile is refused (profile_changed). No force: a
// profile still installed for a client is refused.
func (s *CallerServices) RetireRevoked(ctx context.Context, name, accessID string) (ProfileRemoval, error) {
	profile, err := s.Profiles.Require(ctx, name)
	if err != nil {
		return ProfileRemoval{}, err
	}
	if profile.AuthType != AuthTypeOAuth {
		return ProfileRemoval{}, profileError("profile_not_oauth",
			"Caller profile '"+name+"' is not an OAuth profile; remove it with 'profile remove'.")
	}
	installed, err := s.installationsForRemoval(ctx, profile, false)
	if err != nil {
		return ProfileRemoval{}, err
	}
	sessions, err := s.oauthService()
	if err != nil {
		return ProfileRemoval{}, err
	}
	removed, err := sessions.retireRevokedWithoutCustody(ctx, name, accessID)
	if err != nil {
		return ProfileRemoval{}, err
	}
	return ProfileRemoval{Profile: removed, DanglingInstallations: len(installed)}, nil
}
