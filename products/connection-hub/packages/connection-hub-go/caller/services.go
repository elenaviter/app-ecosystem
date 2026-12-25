// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

// CallerServices is the caller layer's stores and services, built once from
// state paths (connection_hub.caller.services.CallerServices, the part the Go
// caller ports).
type CallerServices struct {
	Paths                StatePaths
	Profiles             *ProfileStore
	Installations        *InstallationStore
	Credentials          *CredentialStore
	OAuthProfileSessions *OAuthProfileSessions
	// probe checks a static profile's bearer against its endpoint
	// (ProfileService.probe); tests replace it.
	probe ProbeFunc
}

// ServicesOption configures BuildCallerServices.
type ServicesOption func(*servicesConfig)

type servicesConfig struct {
	backend            NativeBackend
	goos               string
	credentialLockDir  string
	credentialServices CredentialServiceNames
	legacyServices     *CredentialServiceNames
	legacyReport       func(LegacyCredentialEvent)
	legacyClosing      bool
}

// CredentialServiceNames overrides the native service names for the stores
// built by BuildCallerServices. Empty fields keep the corresponding defaults.
type CredentialServiceNames struct {
	DelegatedCaller string
	OAuthProfile    string
}

// WithCredentialServiceNames selects the caller's native credential namespace.
// The native store selection still applies its platform-specific suffix.
func WithCredentialServiceNames(names CredentialServiceNames) ServicesOption {
	return func(c *servicesConfig) { c.credentialServices = names }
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
// DefaultStatePaths(). The state root's native-store.json selects the native
// store (ReadNativeStoreSelection): absent keeps the platform default, the
// macOS security-tool selection moves every service name into its own
// namespace, and an unusable selection leaves the stores unavailable rather
// than falling back. When the native credential store is unavailable the
// services are still built; their credential calls return the store's error.
func BuildCallerServices(paths StatePaths, options ...ServicesOption) *CallerServices {
	config := servicesConfig{}
	for _, option := range options {
		option(&config)
	}
	if paths.Root == "" {
		paths = DefaultStatePaths()
	}
	names := config.credentialServices
	if names.DelegatedCaller == "" {
		names.DelegatedCaller = KeyringServiceDelegatedCaller
	}
	if names.OAuthProfile == "" {
		names.OAuthProfile = KeyringServiceOAuthProfile
	}
	selection, unavailable := ReadNativeStoreSelection(paths.Root, config.goos)
	backend := config.backend
	if unavailable == nil && backend == nil {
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
		credentials = newCredentialStoreFor(selection.Service(names.DelegatedCaller), backend, config.goos)
		oauthCredentials = newOAuthCredentialStore(selection.Service(names.OAuthProfile), "oauth_profile",
			backend, config.goos)
		if old := config.legacyServices; old != nil {
			if old.DelegatedCaller == "" {
				old.DelegatedCaller = KeyringServiceDelegatedCaller
			}
			if old.OAuthProfile == "" {
				old.OAuthProfile = KeyringServiceOAuthProfile
			}
			if credentials.values != nil {
				if err := credentials.values.withLegacy(selection.Service(old.DelegatedCaller), config.legacyReport, config.legacyClosing); err != nil {
					credentials = &CredentialStore{failed: mapStaticStoreError(err)}
				}
			}
			if oauthCredentials.values != nil {
				if err := oauthCredentials.values.withLegacy(selection.Service(old.OAuthProfile), config.legacyReport, config.legacyClosing); err != nil {
					oauthCredentials = &OAuthCredentialStore{prefix: "oauth_profile",
						failed: unavailableOAuthError(mapStaticStoreError(err), "oauth_profile")}
				}
			}
		}
	}
	return &CallerServices{
		Paths:                paths,
		Profiles:             profiles,
		Installations:        NewInstallationStore(paths.Installations()),
		Credentials:          credentials,
		OAuthProfileSessions: NewOAuthProfileSessions(profiles, oauthCredentials, config.credentialLockDir),
		probe:                ProbeRemoteTools,
	}
}
