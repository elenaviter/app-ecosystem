// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"strings"
	"time"
)

// DefaultClientName is the client name a dynamic registration sends when the
// caller names none (the Python default "Connection Hub CLI").
const DefaultClientName = "Connection Hub CLI"

var reservedAuthorizationParameters = map[string]bool{
	"client_id": true, "code_challenge": true, "code_challenge_method": true, "redirect_uri": true,
	"resource": true, "response_type": true, "scope": true, "state": true,
}

var reservedRegistrationMetadata = map[string]bool{
	"application_type": true, "client_id": true, "client_secret": true, "client_secret_expires_at": true,
	"grant_types": true, "redirect_uris": true, "registration_access_token": true,
	"registration_client_uri": true, "response_types": true, "token_endpoint_auth_method": true,
}

// oauthClientRegistration is OAuthClientRegistration. ClientMetadataURL is ""
// where Python holds None.
type oauthClientRegistration struct {
	ClientID                string
	RedirectURIs            []string
	TokenEndpointAuthMethod string
	Source                  string
	ClientMetadataURL       string
}

// oauthDisplayValue is client._oauth_display_value.
func oauthDisplayValue(value string, maximum int) (string, error) {
	candidate := pyStrip(value)
	bad := candidate == "" || runeLen(candidate) > maximum
	for _, r := range candidate {
		if r < 0x20 || r == 0x7f {
			bad = true
		}
	}
	if bad {
		return "", authorizationError("oauth_value_invalid", "An OAuth display value is invalid.")
	}
	return candidate, nil
}

// validClientMetadataURL is the MCP SDK's is_valid_client_metadata_url: HTTPS
// with a path other than "" or "/" (urlparse's path, without ";params").
func validClientMetadataURL(value string) bool {
	if value == "" {
		return false
	}
	parsed, err := urlsplit(value)
	if err != nil {
		return false
	}
	path := urlparsePath(parsed.Path)
	return parsed.Scheme == "https" && path != "" && path != "/"
}

// registrationFromMapping is OAuthClientRegistration.from_mapping.
func registrationFromMapping(value map[string]any, expectedRedirectURI string) (oauthClientRegistration, error) {
	var none oauthClientRegistration
	if value == nil {
		return none, authorizationError("oauth_client_registration_invalid", "The OAuth client registration response is invalid.")
	}
	clientID := textOf(value["client_id"], 4096)
	redirects := sequenceOfText(value["redirect_uris"])
	method := textOf(value["token_endpoint_auth_method"], 4096)
	if method == "" {
		method = "none"
	}
	expected, err := validateWebURL(expectedRedirectURI, "oauth_callback_invalid", true, true)
	if err != nil {
		return none, err
	}
	if clientID == "" || len(redirects) == 0 || method != "none" {
		return none, authorizationError("oauth_client_registration_invalid",
			"The authorization server did not register a usable public client.")
	}
	normalized := make([]string, 0, len(redirects))
	for _, item := range redirects {
		validated, err := validateWebURL(item, "oauth_client_registration_invalid", true, true)
		if err != nil {
			return none, err
		}
		normalized = append(normalized, validated)
	}
	if !containsString(normalized, expected) {
		return none, authorizationError("oauth_registered_callback_mismatch",
			"The authorization server registered a different callback URL.")
	}
	return oauthClientRegistration{ClientID: clientID, RedirectURIs: normalized, TokenEndpointAuthMethod: method, Source: "dcr"}, nil
}

// oauthClient is OAuthClient over the OAuth transport.
type oauthClient struct {
	transport *oauthTransport
	now       func() time.Time
}

type registrationRequest struct {
	redirectURI         string
	clientName          string
	clientMetadata      map[string]any
	provisionedClientID string
	clientMetadataURL   string
	deviceAuthorization bool
}

// registrationPayload is register_native_client up to the request it would
// send: a registration that needs no request, or the DCR payload.
func registrationPayload(server authorizationServerMetadata, request registrationRequest) (*oauthClientRegistration, map[string]any, string, error) {
	callback, err := validateWebURL(request.redirectURI, "oauth_callback_invalid", true, true)
	if err != nil {
		return nil, nil, "", err
	}
	asserted := request.clientMetadata
	if len(asserted) > 0 && (request.provisionedClientID != "" || request.clientMetadataURL != "") {
		return nil, nil, "", authorizationError("oauth_client_metadata_requires_registration",
			"Client identification metadata requires dynamic client registration.")
	}
	for key := range asserted {
		if reservedRegistrationMetadata[strings.ToLower(pyStrip(key))] {
			return nil, nil, "", authorizationError("oauth_client_metadata_reserved",
				"Client identification metadata cannot replace OAuth registration fields.")
		}
	}
	if request.provisionedClientID != "" {
		clientID, err := oauthValue(request.provisionedClientID, 4096)
		if err != nil {
			return nil, nil, "", err
		}
		return &oauthClientRegistration{ClientID: clientID, RedirectURIs: []string{callback},
			TokenEndpointAuthMethod: "none", Source: "provisioned"}, nil, callback, nil
	}
	if request.clientMetadataURL != "" {
		metadataURL, err := validateWebURL(request.clientMetadataURL, "oauth_client_metadata_url_invalid", true, false)
		if err != nil {
			return nil, nil, "", err
		}
		if !validClientMetadataURL(metadataURL) {
			return nil, nil, "", authorizationError("oauth_client_metadata_url_invalid",
				"The OAuth client metadata document URL is invalid.")
		}
		if server.ClientIDMetadataDocumentSupported {
			return &oauthClientRegistration{ClientID: metadataURL, RedirectURIs: []string{callback},
				TokenEndpointAuthMethod: "none", Source: "cimd", ClientMetadataURL: metadataURL}, nil, callback, nil
		}
	}
	if server.RegistrationEndpoint == "" {
		return nil, nil, "", authorizationError("oauth_provisioned_client_required",
			"This authorization server requires a provisioned client identifier.")
	}
	clientName, err := oauthDisplayValue(request.clientName, 160)
	if err != nil {
		return nil, nil, "", err
	}
	grants := []any{"authorization_code"}
	if server.SupportsRefresh {
		grants = append(grants, "refresh_token")
	}
	if request.deviceAuthorization {
		grants = append(grants, deviceGrantType)
	}
	payload := map[string]any{
		"client_name":                clientName,
		"redirect_uris":              []any{callback},
		"application_type":           "native",
		"token_endpoint_auth_method": "none",
		"grant_types":                grants,
		"response_types":             []any{"code"},
	}
	for key, value := range asserted {
		payload[key] = value
	}
	return nil, payload, callback, nil
}

// registerNativeClient is register_native_client.
func (c *oauthClient) registerNativeClient(ctx context.Context, server authorizationServerMetadata, request registrationRequest) (oauthClientRegistration, error) {
	fixed, payload, callback, err := registrationPayload(server, request)
	if err != nil {
		return oauthClientRegistration{}, err
	}
	if fixed != nil {
		return *fixed, nil
	}
	registered, err := c.transport.postJSON(ctx, server.RegistrationEndpoint, payload)
	if err != nil {
		return oauthClientRegistration{}, err
	}
	return registrationFromMapping(registered, callback)
}

// deviceRedirectURI is the callback a device client registers; nothing listens on it.
const deviceRedirectURI = "http://127.0.0.1/callback"

// registerDeviceClient is register_device_client.
func (c *oauthClient) registerDeviceClient(ctx context.Context, server authorizationServerMetadata, request registrationRequest) (oauthClientRegistration, error) {
	request.redirectURI = deviceRedirectURI
	request.deviceAuthorization = true
	return c.registerNativeClient(ctx, server, request)
}

// authorizationURL is authorization_url.
func authorizationURL(server authorizationServerMetadata, client oauthClientRegistration, redirectURI, resource string,
	pkce PKCEParameters, scope string, extra [][2]string) (string, error) {
	callback, err := validateWebURL(redirectURI, "oauth_callback_invalid", true, true)
	if err != nil {
		return "", err
	}
	if !containsString(client.RedirectURIs, callback) {
		return "", authorizationError("oauth_registered_callback_mismatch", "The OAuth callback is not registered for this client.")
	}
	state, err := oauthValue(pkce.State, 8192)
	if err != nil {
		return "", err
	}
	challenge, err := oauthValue(pkce.CodeChallenge, 8192)
	if err != nil {
		return "", err
	}
	values := [][2]string{
		{"response_type", "code"}, {"client_id", client.ClientID}, {"redirect_uri", callback},
		{"state", state}, {"code_challenge", challenge}, {"code_challenge_method", "S256"},
	}
	if pyStrip(resource) != "" {
		validated, err := validateResourceIdentifier(resource)
		if err != nil {
			return "", err
		}
		values = append(values, [2]string{"resource", validated})
	}
	if normalized := pyStrip(scope); normalized != "" {
		value, err := oauthValue(normalized, 8192)
		if err != nil {
			return "", err
		}
		values = append(values, [2]string{"scope", value})
	}
	for _, pair := range extra {
		parameter, err := oauthValue(pair[0], 128)
		if err != nil {
			return "", err
		}
		if reservedAuthorizationParameters[parameter] {
			return "", authorizationError("oauth_parameter_reserved", "An OAuth extension attempted to replace a protected parameter.")
		}
		value, err := oauthValue(pair[1], 8192)
		if err != nil {
			return "", err
		}
		// A Python dict keeps the first position of a repeated key and its last value.
		replaced := false
		for index := range values {
			if values[index][0] == parameter {
				values[index][1] = value
				replaced = true
				break
			}
		}
		if !replaced {
			values = append(values, [2]string{parameter, value})
		}
	}
	return appendQuery(server.AuthorizationEndpoint, values)
}

// appendQuery is client._append_query.
func appendQuery(rawURL string, values [][2]string) (string, error) {
	parsed, err := urlsplit(rawURL)
	if err != nil {
		return "", authorizationError("oauth_authorization_endpoint_invalid", "The OAuth authorization endpoint has an invalid query.")
	}
	query, err := pyParseQSL(parsed.Query, true, false, 128)
	if err != nil {
		return "", authorizationError("oauth_authorization_endpoint_invalid", "The OAuth authorization endpoint has an invalid query.")
	}
	for _, pair := range query {
		if reservedAuthorizationParameters[pair[0]] {
			return "", authorizationError("oauth_authorization_endpoint_parameter_conflict",
				"The OAuth authorization endpoint contains a protected request parameter.")
		}
	}
	query = append(query, values...)
	return urlunsplit(splitURL{Scheme: parsed.Scheme, Netloc: parsed.Netloc, Path: parsed.Path, Query: pyURLEncode(query)}), nil
}

// exchangeCodeForm is the form exchange_code posts.
func exchangeCodeForm(client oauthClientRegistration, redirectURI, resource, code, codeVerifier string) (map[string]string, error) {
	validCode, err := oauthValue(code, 8192)
	if err != nil {
		return nil, err
	}
	callback, err := validateWebURL(redirectURI, "oauth_callback_invalid", true, true)
	if err != nil {
		return nil, err
	}
	verifier, err := oauthValue(codeVerifier, 8192)
	if err != nil {
		return nil, err
	}
	form := map[string]string{"grant_type": "authorization_code", "code": validCode, "redirect_uri": callback,
		"client_id": client.ClientID, "code_verifier": verifier}
	if pyStrip(resource) != "" {
		validated, err := validateResourceIdentifier(resource)
		if err != nil {
			return nil, err
		}
		form["resource"] = validated
	}
	return form, nil
}

// exchangeCode is exchange_code.
func (c *oauthClient) exchangeCode(ctx context.Context, server authorizationServerMetadata, client oauthClientRegistration,
	redirectURI, resource, code, codeVerifier, scope string) (OAuthTokenSet, error) {
	form, err := exchangeCodeForm(client, redirectURI, resource, code, codeVerifier)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	response, err := c.transport.postForm(ctx, server.TokenEndpoint, form)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	return OAuthTokenSetFromMapping(response, scope, "", c.now().Unix())
}

type deviceAuthorizationRequest struct {
	resource               string
	scope                  string
	requestedAccessID      string
	continuityRefreshToken string
	succession             *successionProof
}

// successionProof proves the Card a caller runs with and names the Card it
// takes over from.
type successionProof struct {
	accessID, predecessorAccessID, clientID, refreshToken string
}

// deviceAuthorizationForm is the form request_device_authorization posts.
func deviceAuthorizationForm(server authorizationServerMetadata, client oauthClientRegistration, request deviceAuthorizationRequest) (map[string]string, error) {
	if !server.SupportsDeviceAuthorization || server.DeviceAuthorizationEndpoint == "" {
		return nil, authorizationError("oauth_device_authorization_unsupported", "The authorization server does not support device login.")
	}
	form := map[string]string{"client_id": client.ClientID}
	if pyStrip(request.resource) != "" {
		validated, err := validateResourceIdentifier(request.resource)
		if err != nil {
			return nil, err
		}
		form["resource"] = validated
	}
	if normalized := pyStrip(request.scope); normalized != "" {
		value, err := oauthValue(normalized, 8192)
		if err != nil {
			return nil, err
		}
		form["scope"] = value
	}
	if pyStrip(request.requestedAccessID) != "" {
		value, err := oauthValue(request.requestedAccessID, 256)
		if err != nil {
			return nil, err
		}
		form["access_id"] = value
	}
	if request.continuityRefreshToken != "" {
		form["continuity_refresh_token"] = request.continuityRefreshToken
	}
	if proof := request.succession; proof != nil {
		form["proof_access_id"], form["succeeds_access_id"] = proof.accessID, proof.predecessorAccessID
		form["proof_client_id"], form["proof_refresh_token"] = proof.clientID, proof.refreshToken
	}
	return form, nil
}

// requestDeviceAuthorization is request_device_authorization.
func (c *oauthClient) requestDeviceAuthorization(ctx context.Context, server authorizationServerMetadata, client oauthClientRegistration,
	request deviceAuthorizationRequest) (DeviceAuthorizationPrompt, error) {
	form, err := deviceAuthorizationForm(server, client, request)
	if err != nil {
		return DeviceAuthorizationPrompt{}, err
	}
	response, err := c.transport.postForm(ctx, server.DeviceAuthorizationEndpoint, form)
	if err != nil {
		return DeviceAuthorizationPrompt{}, err
	}
	return deviceAuthorizationPromptFromMapping(response)
}

// deviceCodeForm is the form exchange_device_code posts.
func deviceCodeForm(client oauthClientRegistration, deviceCode string) (map[string]string, error) {
	code, err := oauthValue(deviceCode, 65536)
	if err != nil {
		return nil, err
	}
	return map[string]string{"grant_type": deviceGrantType, "device_code": code, "client_id": client.ClientID}, nil
}

// exchangeDeviceCode is exchange_device_code.
func (c *oauthClient) exchangeDeviceCode(ctx context.Context, server authorizationServerMetadata, client oauthClientRegistration,
	deviceCode, scope string) (OAuthTokenSet, error) {
	form, err := deviceCodeForm(client, deviceCode)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	response, err := c.transport.postForm(ctx, server.TokenEndpoint, form)
	if err != nil {
		return OAuthTokenSet{}, err
	}
	return OAuthTokenSetFromMapping(response, scope, "", c.now().Unix())
}

// revocationForm is the form revoke posts.
func revocationForm(server authorizationServerMetadata, client oauthClientRegistration, token, tokenTypeHint string) (map[string]string, error) {
	if server.RevocationEndpoint == "" {
		return nil, authorizationError("oauth_revocation_unsupported", "The authorization server does not publish token revocation.")
	}
	if tokenTypeHint != "access_token" && tokenTypeHint != "refresh_token" {
		return nil, authorizationError("oauth_revocation_hint_invalid", "The OAuth revocation token type is invalid.")
	}
	value, err := oauthValue(token, 65536)
	if err != nil {
		return nil, err
	}
	return map[string]string{"token": value, "token_type_hint": tokenTypeHint, "client_id": client.ClientID}, nil
}

// revoke is OAuthClient.revoke.
func (c *oauthClient) revoke(ctx context.Context, server authorizationServerMetadata, client oauthClientRegistration, token, tokenTypeHint string) error {
	form, err := revocationForm(server, client, token, tokenTypeHint)
	if err != nil {
		return err
	}
	_, err = c.transport.postForm(ctx, server.RevocationEndpoint, form)
	return err
}

// clientUsesFullCardCatalog is client_uses_full_card_catalog: the client's
// metadata (or its nested "client_metadata") declares
// kdcube_credential_use=multi_resource.
func clientUsesFullCardCatalog(value map[string]any) bool {
	metadata := value
	if nested, ok := value["client_metadata"].(map[string]any); ok {
		metadata = nested
	}
	raw := metadata["kdcube_credential_use"]
	if !pyTruthy(raw) {
		return false
	}
	return strings.ToLower(pyStrip(pyStr(raw))) == "multi_resource"
}
