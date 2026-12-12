// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"regexp"
	"strings"
	"time"
)

// Card kinds a caller profile may hold (connection_hub.delegated_credentials.cards.identity).
const (
	CardKindAgent      = "agent"
	CardKindAutomation = "automation"
	CardKindConnector  = "connector"
)

// Profile authorization types.
const (
	AuthTypeStaticBearer = "static_bearer"
	AuthTypeOAuth        = "oauth"
)

const profileRecordVersion = 3

var (
	nameRE          = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`)
	credentialRefRE = regexp.MustCompile(`^[0-9a-f]{32}$`)
)

func oauthCardKind(kind string) bool {
	return kind == CardKindAgent || kind == CardKindAutomation || kind == CardKindConnector
}

func wholeCardKind(kind string) bool { return kind == CardKindAgent || kind == CardKindAutomation }

func oauthClientSource(source string) bool {
	return source == "cimd" || source == "dcr" || source == "provisioned"
}

// ProfileOAuthMetadata is the OAuth half of an OAuth-backed caller profile.
// Optional fields are nil when the Python record holds None.
type ProfileOAuthMetadata struct {
	ProtectedResourceMetadataURL *string
	Resource                     *string
	Issuer                       string
	TokenEndpoint                string
	RevocationEndpoint           *string
	ClientID                     string
	ClientSource                 string
	ClientMetadataURL            *string
	Scope                        string
	CardKind                     string
}

// CallerProfile is one local caller profile (connection_hub.caller.models.CallerProfile).
type CallerProfile struct {
	Name          string
	Endpoint      string
	CredentialRef string
	AccessID      *string
	AuthType      string
	OAuth         *ProfileOAuthMetadata
	CreatedAt     string
	UpdatedAt     string
}

// IsOAuth reports whether the profile's credential is an OAuth token set.
func (p CallerProfile) IsOAuth() bool { return p.AuthType == AuthTypeOAuth }

// AccessIDValue returns the access id, or "".
func (p CallerProfile) AccessIDValue() string {
	if p.AccessID == nil {
		return ""
	}
	return *p.AccessID
}

// ValidateName is validate_name.
func ValidateName(value string) (string, error) { return validateNamed(value, "profile name") }

// validateNamed is validate_name(value, field=field): the message names the field.
func validateNamed(value, field string) (string, error) {
	candidate := pyStrip(value)
	if !nameRE.MatchString(candidate) || strings.Contains(candidate, "\n") {
		return "", profileError("invalid_name",
			field+" must start with a letter or digit and contain at most 64 letters, digits, '.', '_', or '-'.")
	}
	return candidate, nil
}

// ValidateEndpoint is validate_endpoint.
func ValidateEndpoint(value string) (string, error) {
	endpoint := pyStrip(value)
	parsed, err := urlsplit(endpoint)
	if err == nil {
		err = parsed.CheckPort()
	}
	if err != nil {
		return "", profileError("invalid_endpoint", "The MCP endpoint URL is invalid.")
	}
	if (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Hostname() == "" {
		return "", profileError("invalid_endpoint", "The MCP endpoint must be an absolute HTTP or HTTPS URL.")
	}
	if parsed.HasUserinfo() {
		return "", profileError("endpoint_contains_credentials",
			"The MCP endpoint must not contain user information or credentials.")
	}
	if parsed.Query != "" || parsed.Fragment != "" {
		return "", profileError("endpoint_contains_query",
			"The MCP endpoint must not contain a query string or fragment.")
	}
	if parsed.Scheme == "http" && !isLoopbackHost(parsed.Hostname()) {
		return "", profileError("insecure_endpoint",
			"Plain HTTP is accepted only for a loopback Connection Hub endpoint.")
	}
	return endpoint, nil
}

// ValidateAccessID is validate_access_id for a present value.
func ValidateAccessID(value string) (string, error) {
	candidate := pyStrip(value)
	bad := candidate == "" || runeLen(candidate) > 256
	for _, r := range candidate {
		if pyIsSpace(r) || r < 32 {
			bad = true
		}
	}
	if bad {
		return "", profileError("invalid_access_id",
			"The access_id must be a non-empty value without whitespace or control characters.")
	}
	return candidate, nil
}

func invalidOAuthRecord(field string) *Error {
	return profileError("invalid_oauth_profile_record", "The OAuth profile "+field+" is invalid.")
}

func profileOAuthText(value string, field string, maximum int) (string, error) {
	candidate := pyStrip(value)
	bad := candidate == "" || runeLen(candidate) > maximum
	for _, r := range candidate {
		if r < 32 || r == 127 {
			bad = true
		}
	}
	if bad {
		return "", invalidOAuthRecord(field)
	}
	return candidate, nil
}

func profileOAuthURL(value *string, field string) error {
	if value == nil {
		return invalidOAuthRecord(field)
	}
	candidate, err := profileOAuthText(*value, field, 8192)
	if err != nil {
		return err
	}
	parsed, err := urlsplit(candidate)
	if err == nil {
		err = parsed.CheckPort()
	}
	if err != nil {
		return invalidOAuthRecord(field)
	}
	if (parsed.Scheme != "http" && parsed.Scheme != "https") ||
		parsed.Hostname() == "" ||
		parsed.HasUserinfo() ||
		parsed.Fragment != "" ||
		(parsed.Scheme == "http" && !isLoopbackHost(parsed.Hostname())) {
		return invalidOAuthRecord(field)
	}
	return nil
}

// Verify is ProfileOAuthMetadata.verify.
func (m ProfileOAuthMetadata) Verify() error {
	kind := pyStrip(m.CardKind)
	if !oauthCardKind(kind) {
		return profileError("invalid_oauth_profile_record", "The OAuth profile card kind is invalid.")
	}
	if wholeCardKind(kind) {
		if m.ProtectedResourceMetadataURL != nil || m.Resource != nil {
			return profileError("invalid_oauth_profile_record", "A whole-Card OAuth profile cannot store an entry resource.")
		}
	} else {
		if err := profileOAuthURL(m.ProtectedResourceMetadataURL, "protected-resource metadata URL"); err != nil {
			return err
		}
		resource := ""
		if m.Resource != nil {
			resource = *m.Resource
		}
		if _, err := profileOAuthText(resource, "resource", 8192); err != nil {
			return err
		}
	}
	issuer, endpoint := m.Issuer, m.TokenEndpoint
	if err := profileOAuthURL(&issuer, "issuer"); err != nil {
		return err
	}
	if err := profileOAuthURL(&endpoint, "token endpoint"); err != nil {
		return err
	}
	if m.RevocationEndpoint != nil {
		if err := profileOAuthURL(m.RevocationEndpoint, "revocation endpoint"); err != nil {
			return err
		}
	}
	if _, err := profileOAuthText(m.ClientID, "client identifier", 4096); err != nil {
		return err
	}
	if !oauthClientSource(m.ClientSource) {
		return profileError("invalid_oauth_profile_record", "The OAuth profile client registration source is invalid.")
	}
	if m.ClientMetadataURL != nil {
		if err := profileOAuthURL(m.ClientMetadataURL, "client metadata URL"); err != nil {
			return err
		}
	}
	if runeLen(m.Scope) > 8192 || !printableASCII(m.Scope) {
		return profileError("invalid_oauth_profile_record", "The OAuth profile scope is invalid.")
	}
	return nil
}

func printableASCII(value string) bool {
	for _, r := range value {
		if r < 0x20 || r > 0x7e {
			return false
		}
	}
	return true
}

func optionalString(value *string) any {
	if value == nil {
		return nil
	}
	return *value
}

// toDict is ProfileOAuthMetadata.to_dict.
func (m ProfileOAuthMetadata) toDict() (map[string]any, error) {
	if err := m.Verify(); err != nil {
		return nil, err
	}
	value := map[string]any{
		"issuer":              m.Issuer,
		"token_endpoint":      m.TokenEndpoint,
		"revocation_endpoint": optionalString(m.RevocationEndpoint),
		"client_id":           m.ClientID,
		"client_source":       m.ClientSource,
		"client_metadata_url": optionalString(m.ClientMetadataURL),
		"scope":               m.Scope,
		"card_kind":           m.CardKind,
	}
	if m.ProtectedResourceMetadataURL != nil {
		value["protected_resource_metadata_url"] = *m.ProtectedResourceMetadataURL
	}
	if m.Resource != nil {
		value["resource"] = *m.Resource
	}
	return value, nil
}

// optionalTruthy is `str(value[key]) if value.get(key) else None`.
func optionalTruthy(value map[string]any, key string) *string {
	raw, ok := value[key]
	if !ok || !pyTruthy(raw) {
		return nil
	}
	text := pyStr(raw)
	return &text
}

func requiredText(value map[string]any, key string) (string, bool) {
	raw, ok := value[key]
	if !ok {
		return "", false
	}
	return pyStr(raw), true
}

// oauthMetadataFromDict is ProfileOAuthMetadata.from_dict.
func oauthMetadataFromDict(value map[string]any) (*ProfileOAuthMetadata, error) {
	invalid := profileError("invalid_oauth_profile_record", "The stored OAuth profile metadata is invalid.")
	issuer, ok1 := requiredText(value, "issuer")
	tokenEndpoint, ok2 := requiredText(value, "token_endpoint")
	clientID, ok3 := requiredText(value, "client_id")
	clientSource, ok4 := requiredText(value, "client_source")
	cardKind, ok5 := requiredText(value, "card_kind")
	if !(ok1 && ok2 && ok3 && ok4 && ok5) {
		return nil, invalid
	}
	scope := ""
	if raw, ok := value["scope"]; ok && pyTruthy(raw) {
		scope = pyStr(raw)
	}
	record := &ProfileOAuthMetadata{
		ProtectedResourceMetadataURL: optionalTruthy(value, "protected_resource_metadata_url"),
		Resource:                     optionalTruthy(value, "resource"),
		Issuer:                       issuer,
		TokenEndpoint:                tokenEndpoint,
		RevocationEndpoint:           optionalTruthy(value, "revocation_endpoint"),
		ClientID:                     clientID,
		ClientSource:                 clientSource,
		ClientMetadataURL:            optionalTruthy(value, "client_metadata_url"),
		Scope:                        scope,
		CardKind:                     cardKind,
	}
	if err := record.Verify(); err != nil {
		return nil, invalid.withCause(err)
	}
	return record, nil
}

// profileFromDict is CallerProfile.from_dict.
func profileFromDict(value map[string]any) (CallerProfile, error) {
	invalid := func() *Error { return profileError("invalid_profile_record", "A stored caller profile is invalid.") }
	// The Python evaluation order: name, endpoint, credential_ref, access_id,
	// auth_type, oauth, created_at, updated_at; the first failure decides.
	rawName, ok := requiredText(value, "name")
	if !ok {
		return CallerProfile{}, invalid()
	}
	name, err := ValidateName(rawName)
	if err != nil {
		return CallerProfile{}, err
	}
	rawEndpoint, ok := requiredText(value, "endpoint")
	if !ok {
		return CallerProfile{}, invalid()
	}
	endpoint, err := ValidateEndpoint(rawEndpoint)
	if err != nil {
		return CallerProfile{}, err
	}
	credentialRef, ok := requiredText(value, "credential_ref")
	if !ok {
		return CallerProfile{}, invalid()
	}
	var accessID *string
	if raw, ok := value["access_id"]; ok && raw != nil {
		validated, err := ValidateAccessID(pyStr(raw))
		if err != nil {
			return CallerProfile{}, err
		}
		accessID = &validated
	}
	authType := AuthTypeStaticBearer
	if raw, ok := value["auth_type"]; ok && pyTruthy(raw) {
		authType = pyStr(raw)
	}
	var oauth *ProfileOAuthMetadata
	if raw, ok := value["oauth"].(map[string]any); ok {
		oauth, err = oauthMetadataFromDict(raw)
		if err != nil {
			return CallerProfile{}, err
		}
	}
	createdAt, ok4 := requiredText(value, "created_at")
	updatedAt, ok5 := requiredText(value, "updated_at")
	if !(ok4 && ok5) {
		return CallerProfile{}, invalid()
	}
	profile := CallerProfile{
		Name: name, Endpoint: endpoint, CredentialRef: credentialRef, AccessID: accessID,
		AuthType: authType, OAuth: oauth, CreatedAt: createdAt, UpdatedAt: updatedAt,
	}
	if !credentialRefRE.MatchString(profile.CredentialRef) || strings.HasSuffix(profile.CredentialRef, "\n") {
		return CallerProfile{}, profileError("invalid_profile_record",
			"A stored caller profile has an invalid credential reference.")
	}
	if (profile.AuthType != AuthTypeStaticBearer && profile.AuthType != AuthTypeOAuth) ||
		(profile.AuthType == AuthTypeOAuth && (profile.OAuth == nil || profile.AccessID == nil)) ||
		(profile.AuthType == AuthTypeStaticBearer && profile.OAuth != nil) {
		return CallerProfile{}, profileError("invalid_profile_record",
			"A stored caller profile has an invalid authorization type.")
	}
	return profile, nil
}

// toDict is CallerProfile.to_dict.
func (p CallerProfile) toDict() (map[string]any, error) {
	var oauth any
	if p.OAuth != nil {
		value, err := p.OAuth.toDict()
		if err != nil {
			return nil, err
		}
		oauth = value
	}
	return map[string]any{
		"name":           p.Name,
		"endpoint":       p.Endpoint,
		"credential_ref": p.CredentialRef,
		"access_id":      optionalString(p.AccessID),
		"auth_type":      p.AuthType,
		"oauth":          oauth,
		"record_version": profileRecordVersion,
		"created_at":     p.CreatedAt,
		"updated_at":     p.UpdatedAt,
	}, nil
}

// equal compares two profiles field by field, as the frozen dataclass does.
func (p CallerProfile) equal(other CallerProfile) bool {
	left, errLeft := p.toDict()
	right, errRight := other.toDict()
	if errLeft != nil || errRight != nil {
		return false
	}
	a, _ := pyJSONCompact(left)
	b, _ := pyJSONCompact(right)
	return string(a) == string(b)
}

// utcNow is utc_now(): ISO 8601 seconds with "+00:00".
func utcNow() string {
	return time.Now().UTC().Truncate(time.Second).Format("2006-01-02T15:04:05") + "+00:00"
}

// withOAuthReplaced is CallerProfile.with_oauth_replaced.
func (p CallerProfile) withOAuthReplaced(oauth ProfileOAuthMetadata, now string) (CallerProfile, error) {
	if p.AuthType != AuthTypeOAuth {
		return CallerProfile{}, profileError("profile_not_oauth", "Caller profile '"+p.Name+"' is not OAuth-backed.")
	}
	if err := oauth.Verify(); err != nil {
		return CallerProfile{}, err
	}
	if now == "" {
		now = utcNow()
	}
	replaced := p
	replaced.OAuth = &oauth
	replaced.UpdatedAt = now
	return replaced, nil
}
