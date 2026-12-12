// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const tokenSchema = "connection_hub_cli.oauth_token.v1"

var (
	accessIDRE       = regexp.MustCompile(`^[^\s\x00-\x1f\x7f]{1,256}$`)
	refreshAttemptRE = regexp.MustCompile(`^[A-Za-z0-9_-]{16,256}$`)
)

// OAuthTokenSet is one OAuth credential as the native store holds it. The
// tokens are unexported: they leave only as a Bearer, or as the secret JSON
// written to the native store.
type OAuthTokenSet struct {
	accessToken    string
	refreshToken   string
	TokenType      string
	ExpiresAt      int64
	Scope          string
	AccessID       *string
	CardKind       *string
	refreshAttempt string
}

// AccessToken returns the access token as an opaque Bearer.
func (t OAuthTokenSet) AccessToken() Bearer { return NewBearer(t.accessToken) }

// HasRefreshToken reports whether a refresh token is held.
func (t OAuthTokenSet) HasRefreshToken() bool { return t.refreshToken != "" }

// String never shows a token.
func (t OAuthTokenSet) String() string {
	return fmt.Sprintf("OAuthTokenSet(expires_at=%d, scope=%q)", t.ExpiresAt, t.Scope)
}

// GoString never shows a token.
func (t OAuthTokenSet) GoString() string { return t.String() }

// IsExpiring is is_expiring: true when the token lapses within leeway seconds.
func (t OAuthTokenSet) IsExpiring(now int64, leewaySeconds int64) bool {
	if t.ExpiresAt <= 0 {
		return false
	}
	if leewaySeconds < 0 {
		leewaySeconds = 0
	}
	return t.ExpiresAt <= now+leewaySeconds
}

// validRefreshAttempt is valid_refresh_attempt.
func validRefreshAttempt(value string) bool { return refreshAttemptRE.MatchString(value) }

// newRefreshAttempt is secrets.token_urlsafe(32).
func newRefreshAttempt() (string, error) {
	buffer := make([]byte, 32)
	if _, err := rand.Read(buffer); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(buffer), nil
}

// textValue is _text for a decoded JSON value.
func textValue(value any, maximum int) string {
	if value == nil || !pyTruthy(value) {
		return ""
	}
	candidate := pyStrip(pyStr(value))
	if runeLen(candidate) > maximum {
		return ""
	}
	return candidate
}

// secretTokenValue is _secret_token: printable ASCII without spaces, or "".
func secretTokenValue(value any) string {
	text, ok := value.(string)
	if !ok {
		return ""
	}
	candidate := pyStrip(text)
	if runeLen(candidate) > 65536 {
		return ""
	}
	for _, r := range candidate {
		if r < 0x21 || r > 0x7e {
			return ""
		}
	}
	return candidate
}

// scopeValue is _scope_value.
func scopeValue(value any, code, message string) (string, error) {
	var candidate string
	switch typed := value.(type) {
	case nil:
		candidate = ""
	case string:
		candidate = pyStrip(typed)
	default:
		return "", authorizationError(code, message)
	}
	if runeLen(candidate) > 8192 || !printableASCII(candidate) {
		return "", authorizationError(code, message)
	}
	return candidate, nil
}

// pyInt is int(value) for a decoded JSON value: ints, integral floats
// (truncated), and strings of an integer; anything else fails.
func pyInt(value any) (int64, bool) {
	switch typed := value.(type) {
	case json.Number:
		if parsed, err := strconv.ParseInt(string(typed), 10, 64); err == nil {
			return parsed, true
		}
		if parsed, err := typed.Float64(); err == nil && !math.IsInf(parsed, 0) && !math.IsNaN(parsed) {
			return int64(parsed), true
		}
		return 0, false
	case bool:
		if typed {
			return 1, true
		}
		return 0, true
	case string:
		parsed, err := strconv.ParseInt(strings.ReplaceAll(pyStrip(typed), "_", ""), 10, 64)
		return parsed, err == nil
	}
	return 0, false
}

func optionalText(value any, maximum int) *string {
	text := textValue(value, maximum)
	if text == "" {
		return nil
	}
	return &text
}

// OAuthTokenSetFromMapping is OAuthTokenSet.from_mapping: a token endpoint's
// response, the previous refresh token kept when the response rotates none.
func OAuthTokenSetFromMapping(value map[string]any, defaultScope, previousRefreshToken string, now int64) (OAuthTokenSet, error) {
	invalid := authorizationError("oauth_token_response_invalid", "The authorization server returned an invalid token response.")
	if value == nil {
		return OAuthTokenSet{}, invalid
	}
	accessToken := secretTokenValue(value["access_token"])
	rawRefresh, hasRefresh := value["refresh_token"]
	refreshToken := secretTokenValue(rawRefresh)
	previousRefresh := secretTokenValue(previousRefreshToken)
	tokenType := textValue(value["token_type"], 4096)
	if tokenType == "" {
		tokenType = "Bearer"
	}
	scope, err := scopeValue(value["scope"], "oauth_token_response_invalid", "The authorization server returned an invalid token response.")
	if err != nil {
		return OAuthTokenSet{}, err
	}
	if scope == "" {
		scope, err = scopeValue(defaultScope, "oauth_token_response_invalid", "The authorization server returned an invalid token response.")
		if err != nil {
			return OAuthTokenSet{}, err
		}
	}
	accessID := optionalText(value["access_id"], 256)
	cardKind := optionalText(value["card_kind"], 64)
	var expiresIn int64
	if raw, ok := value["expires_in"]; ok && pyTruthy(raw) {
		parsed, ok := pyInt(raw)
		if !ok {
			return OAuthTokenSet{}, invalid
		}
		expiresIn = parsed
	}
	refreshPresent := hasRefresh && rawRefresh != nil && rawRefresh != ""
	if accessToken == "" ||
		(refreshPresent && refreshToken == "") ||
		(previousRefreshToken != "" && previousRefresh == "") ||
		strings.ToLower(tokenType) != "bearer" ||
		expiresIn < 0 ||
		(accessID != nil && !accessIDRE.MatchString(*accessID)) ||
		(cardKind != nil && !oauthCardKind(*cardKind)) {
		return OAuthTokenSet{}, invalid
	}
	if now == 0 {
		now = time.Now().Unix()
	}
	if refreshToken == "" {
		refreshToken = previousRefresh
	}
	var expiresAt int64
	if expiresIn != 0 {
		expiresAt = now + expiresIn
	}
	return OAuthTokenSet{
		accessToken: accessToken, refreshToken: refreshToken, TokenType: "Bearer",
		ExpiresAt: expiresAt, Scope: scope, AccessID: accessID, CardKind: cardKind,
	}, nil
}

// ToSecretJSON is to_secret_json: the exact text the Python caller stores.
func (t OAuthTokenSet) ToSecretJSON() (string, error) {
	invalid := authorizationError("oauth_session_credential_invalid", "The OAuth session credential is invalid.")
	scope, err := scopeValue(t.Scope, "oauth_session_credential_invalid", "The OAuth session credential is invalid.")
	if err != nil {
		return "", err
	}
	var accessID, cardKind *string
	if t.AccessID != nil {
		accessID = optionalText(*t.AccessID, 256)
	}
	if t.CardKind != nil {
		cardKind = optionalText(*t.CardKind, 64)
	}
	if secretTokenValue(t.accessToken) != t.accessToken ||
		(t.refreshToken != "" && secretTokenValue(t.refreshToken) != t.refreshToken) ||
		strings.ToLower(t.TokenType) != "bearer" ||
		t.ExpiresAt < 0 ||
		scope != t.Scope ||
		!sameOptional(accessID, t.AccessID) ||
		(accessID != nil && !accessIDRE.MatchString(*accessID)) ||
		!sameOptional(cardKind, t.CardKind) ||
		(cardKind != nil && !oauthCardKind(*cardKind)) {
		return "", invalid
	}
	payload := map[string]any{
		"schema":        tokenSchema,
		"access_token":  t.accessToken,
		"refresh_token": t.refreshToken,
		"token_type":    t.TokenType,
		"expires_at":    t.ExpiresAt,
		"scope":         t.Scope,
		"access_id":     optionalString(t.AccessID),
		"card_kind":     optionalString(t.CardKind),
	}
	if validRefreshAttempt(t.refreshAttempt) {
		payload["refresh_attempt"] = t.refreshAttempt
	}
	encoded, err := pyJSONCompact(payload)
	if err != nil {
		return "", invalid
	}
	return string(encoded), nil
}

func sameOptional(left, right *string) bool {
	if left == nil || right == nil {
		return left == nil && right == nil
	}
	return *left == *right
}

// OAuthTokenSetFromSecretJSON is from_secret_json.
func OAuthTokenSetFromSecretJSON(value string) (OAuthTokenSet, error) {
	invalid := authorizationError("oauth_session_credential_invalid", "The stored OAuth session credential is invalid.")
	decoded, err := decodeJSON([]byte(value))
	if err != nil {
		return OAuthTokenSet{}, invalid
	}
	payload, ok := decoded.(map[string]any)
	if !ok || payload["schema"] != tokenSchema {
		return OAuthTokenSet{}, invalid
	}
	accessToken := secretTokenValue(payload["access_token"])
	rawRefresh, hasRefresh := payload["refresh_token"]
	refreshToken := secretTokenValue(rawRefresh)
	tokenType := textValue(payload["token_type"], 4096)
	if tokenType == "" {
		tokenType = "Bearer"
	}
	scope, err := scopeValue(payload["scope"], "oauth_session_credential_invalid", "The stored OAuth session credential is invalid.")
	if err != nil {
		return OAuthTokenSet{}, err
	}
	accessID := optionalText(payload["access_id"], 256)
	cardKind := optionalText(payload["card_kind"], 64)
	var expiresAt int64
	if raw, ok := payload["expires_at"]; ok && pyTruthy(raw) {
		parsed, ok := pyInt(raw)
		if !ok {
			return OAuthTokenSet{}, invalid
		}
		expiresAt = parsed
	}
	refreshPresent := hasRefresh && rawRefresh != nil && rawRefresh != ""
	if accessToken == "" ||
		(refreshPresent && refreshToken == "") ||
		strings.ToLower(tokenType) != "bearer" ||
		expiresAt < 0 ||
		(accessID != nil && !accessIDRE.MatchString(*accessID)) ||
		(cardKind != nil && !oauthCardKind(*cardKind)) {
		return OAuthTokenSet{}, invalid
	}
	attempt := ""
	if text, ok := payload["refresh_attempt"].(string); ok && validRefreshAttempt(text) {
		attempt = text
	}
	return OAuthTokenSet{
		accessToken: accessToken, refreshToken: refreshToken, TokenType: "Bearer",
		ExpiresAt: expiresAt, Scope: scope, AccessID: accessID, CardKind: cardKind,
		refreshAttempt: attempt,
	}, nil
}

// withRefreshAttempt returns a copy carrying attempt.
func (t OAuthTokenSet) withRefreshAttempt(attempt string) OAuthTokenSet {
	t.refreshAttempt = attempt
	return t
}

func (t OAuthTokenSet) withAccessID(accessID *string) OAuthTokenSet {
	t.AccessID = accessID
	return t
}

// equal is the dataclass equality of two token sets: every field.
func (t OAuthTokenSet) equal(other OAuthTokenSet) bool {
	return t.accessToken == other.accessToken && t.refreshToken == other.refreshToken &&
		t.TokenType == other.TokenType && t.ExpiresAt == other.ExpiresAt && t.Scope == other.Scope &&
		sameOptional(t.AccessID, other.AccessID) && sameOptional(t.CardKind, other.CardKind) &&
		t.refreshAttempt == other.refreshAttempt
}

// sameChain reports whether two token sets hold the same access and refresh tokens.
func (t OAuthTokenSet) sameChain(other OAuthTokenSet) bool {
	return t.accessToken == other.accessToken && t.refreshToken == other.refreshToken
}

// NewOAuthTokenSetForTest builds a token set; for tests of code that uses this package.
func NewOAuthTokenSetForTest(accessToken, refreshToken string, expiresAt int64, scope string, accessID, cardKind *string) OAuthTokenSet {
	return OAuthTokenSet{accessToken: accessToken, refreshToken: refreshToken, TokenType: "Bearer",
		ExpiresAt: expiresAt, Scope: scope, AccessID: accessID, CardKind: cardKind}
}
