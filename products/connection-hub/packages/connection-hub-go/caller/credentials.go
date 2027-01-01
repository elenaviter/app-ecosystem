// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
	"regexp"
	"strings"
)

// Keychain services, exactly as the Python caller names them.
const (
	KeyringServiceDelegatedCaller = "tech.kdcube.connection-hub.delegated-caller"
	KeyringServiceOAuthSession    = "tech.kdcube.connection-hub.oauth-session"
	KeyringServiceOAuthProfile    = "tech.kdcube.connection-hub.oauth-profile"
)

var oauthCredentialRefRE = regexp.MustCompile(`^[0-9a-f]{32}$`)

// NormalizeBearer is normalize_bearer: strips a "Bearer " prefix and refuses an
// empty, oversized or whitespace-bearing value.
func NormalizeBearer(value string) (string, error) {
	candidate := pyStrip(value)
	if strings.ToLower(candidate) == "bearer" {
		candidate = ""
	}
	if strings.HasPrefix(strings.ToLower(candidate), "bearer ") {
		candidate = pyStrip(string([]rune(candidate)[7:]))
	}
	bad := candidate == "" || runeLen(candidate) > 16384
	for _, r := range candidate {
		if pyIsSpace(r) || r < 32 || r == 127 {
			bad = true
		}
	}
	if bad {
		return "", credentialError("invalid_credential",
			"The delegated caller credential is empty or contains invalid characters.")
	}
	return candidate, nil
}

var staticStoreCodes = map[string]string{
	"unsupported_native_secret_platform": "unsupported_credential_store",
	"insecure_native_secret_backend":     "insecure_keyring_backend",
	"unavailable_native_secret_backend":  "unavailable_keyring_backend",
	"native_secret_write_failed":         "credential_store_write_failed",
	"native_secret_read_failed":          "credential_store_read_failed",
	"native_secret_delete_failed":        "credential_store_delete_failed",
	"native_secret_cleanup_failed":       "credential_store_delete_failed",
	"native_secret_corrupt":              "credential_store_read_failed",
	"native_secret_verification_failed":  "credential_store_verification_failed",
	"native_secret_rollback_failed":      "credential_rollback_failed",
	"native_secret_too_large":            "invalid_credential",
	"native_secret_key_invalid":          "invalid_credential_ref",
	"native_secret_store_locked":         "credential_store_locked",
	"native_secret_store_missing":        "credential_store_missing",
}

func mapStaticStoreError(err error) error {
	var native *nativeSecretError
	if !errors.As(err, &native) {
		return err
	}
	code, ok := staticStoreCodes[native.code]
	if !ok {
		code = "credential_store_failed"
	}
	return credentialError(code, native.message)
}

func mapOAuthStoreError(err error, prefix string) error {
	var native *nativeSecretError
	if !errors.As(err, &native) {
		return err
	}
	if native.code == "native_secret_write_failed" && errors.Is(err, errSecretServiceNoSession) {
		return authorizationError(prefix+"_store_session_lost", "The password store lost its session while saving the credential.").
			withCause(errSecretServiceNoSession)
	}
	codes := map[string]string{
		"unsupported_native_secret_platform": "unsupported_" + prefix + "_store",
		"insecure_native_secret_backend":     "insecure_" + prefix + "_store",
		"unavailable_native_secret_backend":  "unavailable_" + prefix + "_store",
		"native_secret_write_failed":         prefix + "_store_write_failed",
		"native_secret_read_failed":          prefix + "_store_read_failed",
		"native_secret_delete_failed":        prefix + "_store_delete_failed",
		"native_secret_cleanup_failed":       prefix + "_store_delete_failed",
		"native_secret_corrupt":              prefix + "_credential_invalid",
		"native_secret_verification_failed":  prefix + "_store_probe_failed",
		"native_secret_rollback_failed":      prefix + "_store_rollback_failed",
		"native_secret_too_large":            prefix + "_credential_invalid",
		"native_secret_key_invalid":          prefix + "_credential_ref_invalid",
		"native_secret_store_locked":         prefix + "_store_locked",
		"native_secret_store_missing":        prefix + "_store_missing",
	}
	code, ok := codes[native.code]
	if !ok {
		code = prefix + "_store_failed"
	}
	return authorizationError(code, native.message)
}

// CredentialStore holds static delegated-caller bearers (NativeCredentialStore).
type CredentialStore struct {
	values *nativeValueStore
	failed error // set when the native store is unavailable (UnavailableCredentialStore)
}

// NewCredentialStore opens the static-bearer store on backend (nil: this
// platform's native store). goos "" means the running platform.
func NewCredentialStore(backend NativeBackend, goos string) *CredentialStore {
	return newCredentialStoreFor(KeyringServiceDelegatedCaller, backend, goos)
}

func newCredentialStoreFor(service string, backend NativeBackend, goos string) *CredentialStore {
	values, err := openValues(service, backend, goos)
	if err != nil {
		return &CredentialStore{failed: mapStaticStoreError(err)}
	}
	return &CredentialStore{values: values}
}

func openValues(service string, backend NativeBackend, goos string) (*nativeValueStore, error) {
	if backend == nil {
		selected, err := platformBackend()
		if err != nil {
			return nil, err
		}
		backend = selected
	}
	return newNativeValueStore(service, backend, goos)
}

// Put stores bearer under credentialRef, normalized.
func (s *CredentialStore) Put(ctx context.Context, credentialRef string, bearer Bearer) error {
	if s.failed != nil {
		return s.failed
	}
	candidate, err := NormalizeBearer(bearer.value)
	if err != nil {
		return err
	}
	return mapStaticStoreError(s.values.Replace(ctx, credentialRef, candidate))
}

// Get returns the bearer under credentialRef, or ok=false.
func (s *CredentialStore) Get(ctx context.Context, credentialRef string) (Bearer, bool, error) {
	if s.failed != nil {
		return Bearer{}, false, s.failed
	}
	value, ok, err := s.values.Get(ctx, credentialRef)
	if err != nil {
		return Bearer{}, false, mapStaticStoreError(err)
	}
	if !ok {
		return Bearer{}, false, nil
	}
	normalized, err := NormalizeBearer(value)
	if err != nil {
		return Bearer{}, false, err
	}
	return NewBearer(normalized), true, nil
}

// Remove deletes the bearer under credentialRef; false when there was none.
func (s *CredentialStore) Remove(ctx context.Context, credentialRef string) (bool, error) {
	if s.failed != nil {
		return false, s.failed
	}
	ok, err := s.values.Remove(ctx, credentialRef)
	return ok, mapStaticStoreError(err)
}

// BackendName names the store in use, or why it is unavailable.
func (s *CredentialStore) BackendName() string {
	if s.failed != nil {
		return "unavailable"
	}
	return s.values.backend.Name()
}

// OAuthCredentialStore holds OAuth token sets (NativeOAuthSessionCredentialStore
// and NativeOAuthProfileCredentialStore).
type OAuthCredentialStore struct {
	values *nativeValueStore
	prefix string
	failed error
}

// NewOAuthProfileCredentialStore opens the store of OAuth-backed caller profiles.
func NewOAuthProfileCredentialStore(backend NativeBackend, goos string) *OAuthCredentialStore {
	return newOAuthCredentialStore(KeyringServiceOAuthProfile, "oauth_profile", backend, goos)
}

func newOAuthCredentialStore(service, prefix string, backend NativeBackend, goos string) *OAuthCredentialStore {
	values, err := openValues(service, backend, goos)
	if err != nil {
		// UnavailableOAuthCredentialStore maps the static store's code first.
		static := mapStaticStoreError(err)
		return &OAuthCredentialStore{prefix: prefix, failed: unavailableOAuthError(static, prefix)}
	}
	return &OAuthCredentialStore{values: values, prefix: prefix}
}

func unavailableOAuthError(err error, prefix string) error {
	e, ok := AsError(err)
	if !ok {
		return err
	}
	codes := map[string]string{
		"unsupported_credential_store": "unsupported_" + prefix + "_store",
		"insecure_keyring_backend":     "insecure_" + prefix + "_store",
		"unavailable_keyring_backend":  "unavailable_" + prefix + "_store",
		"credential_store_locked":      prefix + "_store_locked",
		"credential_store_missing":     prefix + "_store_missing",
	}
	code, found := codes[e.Code]
	if !found {
		code = prefix + "_store_failed"
	}
	return authorizationError(code, e.Message)
}

func validateOAuthCredentialRef(value string) error {
	if !oauthCredentialRefRE.MatchString(pyStrip(value)) {
		return authorizationError("oauth_session_credential_ref_invalid", "The OAuth session credential reference is invalid.")
	}
	return nil
}

// Put stores token under credentialRef.
func (s *OAuthCredentialStore) Put(ctx context.Context, credentialRef string, token OAuthTokenSet) error {
	if s.failed != nil {
		return s.failed
	}
	if err := validateOAuthCredentialRef(credentialRef); err != nil {
		return err
	}
	value, err := token.ToSecretJSON()
	if err != nil {
		return err
	}
	return mapOAuthStoreError(s.values.Replace(ctx, credentialRef, value), s.prefix)
}

// Get returns the token set under credentialRef, or ok=false.
func (s *OAuthCredentialStore) Get(ctx context.Context, credentialRef string) (OAuthTokenSet, bool, error) {
	if s.failed != nil {
		return OAuthTokenSet{}, false, s.failed
	}
	if err := validateOAuthCredentialRef(credentialRef); err != nil {
		return OAuthTokenSet{}, false, err
	}
	value, ok, err := s.values.Get(ctx, credentialRef)
	if err != nil {
		return OAuthTokenSet{}, false, mapOAuthStoreError(err, s.prefix)
	}
	if !ok {
		return OAuthTokenSet{}, false, nil
	}
	token, err := OAuthTokenSetFromSecretJSON(value)
	if err != nil {
		return OAuthTokenSet{}, false, authorizationError(s.prefix+"_credential_invalid", "The stored OAuth credential is invalid.")
	}
	return token, true, nil
}

// Remove deletes the token set under credentialRef.
func (s *OAuthCredentialStore) Remove(ctx context.Context, credentialRef string) (bool, error) {
	if s.failed != nil {
		return false, s.failed
	}
	if err := validateOAuthCredentialRef(credentialRef); err != nil {
		return false, err
	}
	ok, err := s.values.Remove(ctx, credentialRef)
	return ok, mapOAuthStoreError(err, s.prefix)
}
