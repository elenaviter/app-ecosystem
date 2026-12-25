// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import "context"

// ResolveProfileBearer is resolve_profile_bearer: the bearer a caller profile
// presents now. An OAuth profile's token is refreshed first when it is
// expiring; a static profile's is read from the native store. The value stays
// opaque: it leaves only through Bearer.Authorize on a request.
func (s *CallerServices) ResolveProfileBearer(ctx context.Context, profileName string) (Bearer, error) {
	profileName, err := ValidateName(profileName)
	if err != nil {
		return Bearer{}, err
	}
	profile, err := s.Profiles.Require(ctx, profileName)
	if err != nil {
		return Bearer{}, err
	}
	if profile.AuthType == AuthTypeOAuth {
		if s.OAuthProfileSessions == nil {
			return Bearer{}, credentialError("oauth_profile_session_unavailable",
				"This process cannot refresh the selected OAuth-backed caller profile.")
		}
		return s.OAuthProfileSessions.AccessToken(ctx, profile.Name)
	}
	bearer, ok, err := s.Credentials.Get(ctx, profile.CredentialRef)
	if err != nil {
		return Bearer{}, err
	}
	if !ok {
		return Bearer{}, credentialError("credential_missing",
			"Caller profile '"+profileName+"' has no credential in the operating-system credential store.")
	}
	return bearer, nil
}

// ConnectProfileTools is connect_profile_tools: resolves the profile's bearer
// and opens its MCP connection. The caller closes the returned connection.
func (s *CallerServices) ConnectProfileTools(ctx context.Context, profileName string, options ...RemoteOption) (*RemoteTools, error) {
	profileName, err := ValidateName(profileName)
	if err != nil {
		return nil, err
	}
	profile, err := s.Profiles.Require(ctx, profileName)
	if err != nil {
		return nil, err
	}
	bearer, err := s.ResolveProfileBearer(ctx, profileName)
	if err != nil {
		return nil, err
	}
	return ConnectRemoteTools(ctx, profile.Endpoint, bearer, options...)
}
