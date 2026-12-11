// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

// CallerServices is the caller layer's stores and services, built once from
// state paths (connection_hub.caller.services.CallerServices, the part the Go
// caller ports).
type CallerServices struct {
	Paths                StatePaths
	Profiles             *ProfileStore
	Credentials          *CredentialStore
	OAuthProfileSessions *OAuthProfileSessions
}

// ServicesOption configures BuildCallerServices.
type ServicesOption func(*servicesConfig)

type servicesConfig struct {
	backend           NativeBackend
	goos              string
	credentialLockDir string
}

// WithNativeBackend replaces the operating system's credential store, for
// tests (NewMemoryBackend) or another store with the same addressing.
func WithNativeBackend(backend NativeBackend) ServicesOption {
	return func(c *servicesConfig) { c.backend = backend }
}

// WithCredentialLockDir replaces the per-user credential lock directory.
func WithCredentialLockDir(path string) ServicesOption {
	return func(c *servicesConfig) { c.credentialLockDir = path }
}

func withPlatform(goos string) ServicesOption {
	return func(c *servicesConfig) { c.goos = goos }
}

// BuildCallerServices is build_caller_services. A zero paths value means
// DefaultStatePaths(). When the native credential store is unavailable the
// services are still built; their credential calls return the store's error.
func BuildCallerServices(paths StatePaths, options ...ServicesOption) *CallerServices {
	config := servicesConfig{}
	for _, option := range options {
		option(&config)
	}
	if paths.Root == "" {
		paths = DefaultStatePaths()
	}
	backend := config.backend
	var unavailable error
	if backend == nil {
		selected, err := platformBackend()
		if err != nil {
			unavailable = err
		} else {
			backend = selected
		}
	}
	profiles := NewProfileStore(paths.Profiles())
	var credentials *CredentialStore
	var oauthCredentials *OAuthCredentialStore
	if unavailable != nil {
		static := mapStaticStoreError(unavailable)
		credentials = &CredentialStore{failed: static}
		oauthCredentials = &OAuthCredentialStore{prefix: "oauth_profile", failed: unavailableOAuthError(static, "oauth_profile")}
	} else {
		credentials = NewCredentialStore(backend, config.goos)
		oauthCredentials = NewOAuthProfileCredentialStore(backend, config.goos)
	}
	return &CallerServices{
		Paths:                paths,
		Profiles:             profiles,
		Credentials:          credentials,
		OAuthProfileSessions: NewOAuthProfileSessions(profiles, oauthCredentials, config.credentialLockDir),
	}
}
