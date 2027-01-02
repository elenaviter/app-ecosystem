// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"
)

// LatestMCPProtocolVersion is the MCP SDK's LATEST_PROTOCOL_VERSION that the
// Python caller's discovery probe sends.
const LatestMCPProtocolVersion = "2026-07-28"

const discoveryCacheSeconds = 300 * time.Second

// textOf is models._text for a decoded JSON value.
func textOf(value any, maximum int) string { return textValue(value, maximum) }

// sequenceOfText is _sequence_of_text.
func sequenceOfText(value any) []string {
	items, ok := value.([]any)
	if !ok || len(items) > 128 {
		return nil
	}
	values := make([]string, 0, len(items))
	for _, item := range items {
		candidate := textOf(item, 4096)
		if candidate == "" {
			return nil
		}
		values = append(values, candidate)
	}
	return values
}

func containsString(values []string, wanted string) bool {
	for _, value := range values {
		if value == wanted {
			return true
		}
	}
	return false
}

// validateWebURL is authorization.models.validate_web_url.
func validateWebURL(value any, code string, allowQuery, loopbackOnly bool) (string, error) {
	invalid := func() error { return authorizationError(code, "The OAuth server published an invalid URL.") }
	raw := textOf(value, 8192)
	parsed, err := urlsplit(raw)
	if err == nil {
		err = parsed.CheckPort()
	}
	if err != nil {
		return "", invalid()
	}
	scheme := strings.ToLower(parsed.Scheme)
	hostname := parsed.Hostname()
	if (scheme != "http" && scheme != "https") || hostname == "" || parsed.HasUserinfo() ||
		parsed.Fragment != "" || (!allowQuery && parsed.Query != "") {
		return "", invalid()
	}
	if scheme == "http" && !isLoopbackHost(hostname) {
		return "", authorizationError(code, "OAuth requires HTTPS except when the server is on this device.")
	}
	if loopbackOnly && !isLoopbackHost(hostname) {
		return "", authorizationError(code, "The OAuth callback must resolve to this device.")
	}
	path := parsed.Path
	if path == "" {
		path = "/"
	}
	query := parsed.Query
	if !allowQuery {
		query = ""
	}
	return urlunsplit(splitURL{Scheme: scheme, Netloc: parsed.Netloc, Path: path, Query: query}), nil
}

// validateResourceIdentifier is validate_resource_identifier.
func validateResourceIdentifier(value any) (string, error) {
	invalid := func(message string) error { return authorizationError("oauth_resource_invalid", message) }
	raw := textOf(value, 8192)
	for _, r := range raw {
		if r < 32 || r == 127 {
			return "", invalid("The protected resource identifier is invalid.")
		}
	}
	parsed, err := urlsplit(raw)
	if err == nil {
		err = parsed.CheckPort()
	}
	if err != nil {
		return "", invalid("The protected resource identifier is invalid.")
	}
	scheme := strings.ToLower(parsed.Scheme)
	if scheme == "" || parsed.Fragment != "" {
		return "", invalid("The protected resource identifier is invalid.")
	}
	switch scheme {
	case "http", "https":
		if parsed.Hostname() == "" || parsed.HasUserinfo() {
			return "", invalid("The protected resource identifier is invalid.")
		}
	case "urn":
		if parsed.Netloc != "" || parsed.Query != "" || parsed.Path == "" || strings.Contains(parsed.Path, " ") {
			return "", invalid("The protected resource identifier is invalid.")
		}
	default:
		return "", invalid("The protected resource identifier uses an unsupported URI scheme.")
	}
	if scheme == "http" && !isLoopbackHost(parsed.Hostname()) {
		return "", invalid("The protected resource requires HTTPS unless it is on this device.")
	}
	if scheme == "urn" {
		return "urn:" + parsed.Path, nil
	}
	path := parsed.Path
	if path == "" {
		path = "/"
	}
	return urlunsplit(splitURL{Scheme: scheme, Netloc: parsed.Netloc, Path: path, Query: parsed.Query}), nil
}

// authorizationServerMetadataURLs is authorization_server_metadata_urls.
func authorizationServerMetadataURLs(issuer string) ([]string, error) {
	validated, err := validateWebURL(issuer, "oauth_authorization_server_invalid", false, false)
	if err != nil {
		return nil, err
	}
	parsed, _ := urlsplit(validated)
	issuerPath := strings.TrimRight(parsed.Path, "/")
	appended := urlunsplit(splitURL{Scheme: parsed.Scheme, Netloc: parsed.Netloc,
		Path: issuerPath + "/.well-known/oauth-authorization-server"})
	standardPath := "/.well-known/oauth-authorization-server"
	if issuerPath != "" {
		standardPath += issuerPath
	}
	standard := urlunsplit(splitURL{Scheme: parsed.Scheme, Netloc: parsed.Netloc, Path: standardPath})
	if appended == standard {
		return []string{appended}, nil
	}
	return []string{appended, standard}, nil
}

// protectedResourceMetadata is ProtectedResourceMetadata.
type protectedResourceMetadata struct {
	Resource            string
	AuthorizationServer string
	ScopesSupported     []string
}

func protectedResourceFromMapping(value map[string]any, expectedResource string) (protectedResourceMetadata, error) {
	if value == nil {
		return protectedResourceMetadata{}, authorizationError("oauth_resource_metadata_invalid", "The protected resource metadata is invalid.")
	}
	resource, err := validateResourceIdentifier(value["resource"])
	if err != nil {
		return protectedResourceMetadata{}, err
	}
	expected, err := validateResourceIdentifier(expectedResource)
	if err != nil {
		return protectedResourceMetadata{}, err
	}
	if resource != expected {
		return protectedResourceMetadata{}, authorizationError("oauth_resource_mismatch",
			"The OAuth metadata belongs to a different protected resource.")
	}
	servers := sequenceOfText(value["authorization_servers"])
	if len(servers) == 0 {
		return protectedResourceMetadata{}, authorizationError("oauth_authorization_server_missing",
			"The protected resource did not publish an authorization server.")
	}
	if len(servers) != 1 {
		return protectedResourceMetadata{}, authorizationError("oauth_authorization_server_selection_required",
			"This release requires one authorization server for the selected resource.")
	}
	server, err := validateWebURL(servers[0], "oauth_authorization_server_invalid", false, false)
	if err != nil {
		return protectedResourceMetadata{}, err
	}
	return protectedResourceMetadata{Resource: resource, AuthorizationServer: strings.TrimRight(server, "/"),
		ScopesSupported: sequenceOfText(value["scopes_supported"])}, nil
}

// deviceGrantType is DEVICE_GRANT_TYPE.
const deviceGrantType = "urn:ietf:params:oauth:grant-type:device_code"

// authorizationServerMetadata is AuthorizationServerMetadata. An optional
// endpoint Python holds as None is "".
type authorizationServerMetadata struct {
	Issuer                              string
	AuthorizationEndpoint               string
	TokenEndpoint                       string
	RegistrationEndpoint                string
	RevocationEndpoint                  string
	ScopesSupported                     []string
	SupportsRefresh                     bool
	AuthorizationResponseIssuerRequired bool
	ClientIDMetadataDocumentSupported   bool
	DeviceAuthorizationEndpoint         string
	SupportsDeviceAuthorization         bool
	SupportsDeviceSuccession            bool
}

func authorizationServerFromMapping(value map[string]any, expectedIssuer string) (authorizationServerMetadata, error) {
	var none authorizationServerMetadata
	if value == nil {
		return none, authorizationError("oauth_server_metadata_invalid", "The authorization server metadata is invalid.")
	}
	issuer, err := validateWebURL(value["issuer"], "oauth_authorization_server_invalid", false, false)
	if err != nil {
		return none, err
	}
	expected, err := validateWebURL(expectedIssuer, "oauth_authorization_server_invalid", false, false)
	if err != nil {
		return none, err
	}
	issuer, expected = strings.TrimRight(issuer, "/"), strings.TrimRight(expected, "/")
	if issuer != expected {
		return none, authorizationError("oauth_issuer_mismatch", "The OAuth metadata issuer does not match the advertised server.")
	}
	grants := sequenceOfText(value["grant_types_supported"])
	responses := sequenceOfText(value["response_types_supported"])
	methods := sequenceOfText(value["code_challenge_methods_supported"])
	tokenAuth := sequenceOfText(value["token_endpoint_auth_methods_supported"])
	if !containsString(grants, "authorization_code") || !containsString(responses, "code") {
		return none, authorizationError("oauth_authorization_code_unsupported",
			"The authorization server does not support authorization code login.")
	}
	if !containsString(methods, "S256") {
		return none, authorizationError("oauth_pkce_unsupported", "The authorization server does not support S256 PKCE.")
	}
	if !containsString(tokenAuth, "none") {
		return none, authorizationError("oauth_public_client_unsupported",
			"The authorization server does not support a public native client.")
	}
	registrationRaw := textOf(value["registration_endpoint"], 8192)
	revocationRaw := textOf(value["revocation_endpoint"], 8192)
	deviceRaw := textOf(value["device_authorization_endpoint"], 8192)
	supportsDevice := containsString(grants, deviceGrantType)
	if supportsDevice && deviceRaw == "" {
		return none, authorizationError("oauth_device_authorization_endpoint_missing",
			"The authorization server advertises device login without its endpoint.")
	}
	authorizationEndpoint, err := validateWebURL(value["authorization_endpoint"], "oauth_authorization_endpoint_invalid", true, false)
	if err != nil {
		return none, err
	}
	tokenEndpoint, err := validateWebURL(value["token_endpoint"], "oauth_token_endpoint_invalid", true, false)
	if err != nil {
		return none, err
	}
	registration := ""
	if registrationRaw != "" {
		if registration, err = validateWebURL(registrationRaw, "oauth_registration_endpoint_invalid", true, false); err != nil {
			return none, err
		}
	}
	revocation := ""
	if revocationRaw != "" {
		if revocation, err = validateWebURL(revocationRaw, "oauth_revocation_endpoint_invalid", true, false); err != nil {
			return none, err
		}
	}
	scopes := sequenceOfText(value["scopes_supported"])
	device := ""
	if deviceRaw != "" {
		if device, err = validateWebURL(deviceRaw, "oauth_device_authorization_endpoint_invalid", true, false); err != nil {
			return none, err
		}
	}
	return authorizationServerMetadata{
		Issuer:                              issuer,
		AuthorizationEndpoint:               authorizationEndpoint,
		TokenEndpoint:                       tokenEndpoint,
		RegistrationEndpoint:                registration,
		RevocationEndpoint:                  revocation,
		ScopesSupported:                     scopes,
		SupportsRefresh:                     containsString(grants, "refresh_token"),
		AuthorizationResponseIssuerRequired: pyTruthy(value["authorization_response_iss_parameter_supported"]),
		ClientIDMetadataDocumentSupported:   pyTruthy(value["client_id_metadata_document_supported"]),
		DeviceAuthorizationEndpoint:         device,
		SupportsDeviceAuthorization:         supportsDevice,
		SupportsDeviceSuccession:            pyTruthy(value["device_succession_supported"]),
	}, nil
}

func errorStatus(err error) int {
	if e, ok := AsError(err); ok {
		return e.HTTPStatus
	}
	return 0
}

type discoveryCacheEntry struct {
	expires time.Time
	server  authorizationServerMetadata
	prm     protectedResourceMetadata
}

var (
	discoveryCacheMu sync.Mutex
	discoveryCache   = map[[2]string]discoveryCacheEntry{}
)

// clearDiscoveryCache is clear_discovery_cache.
func clearDiscoveryCache() {
	discoveryCacheMu.Lock()
	defer discoveryCacheMu.Unlock()
	discoveryCache = map[[2]string]discoveryCacheEntry{}
}

// oauthDiscovery is OAuthDiscovery.
type oauthDiscovery struct{ transport *oauthTransport }

func (d *oauthDiscovery) discover(ctx context.Context, metadataURL, expectedResource string) (protectedResourceMetadata, authorizationServerMetadata, error) {
	return d.discoverResource(ctx, metadataURL, expectedResource, nil, nil)
}

func (d *oauthDiscovery) discoverResource(ctx context.Context, metadataURL, expectedResource string, known *protectedResourceMetadata, wait *signInWait) (protectedResourceMetadata, authorizationServerMetadata, error) {
	validated, err := validateWebURL(metadataURL, "oauth_resource_metadata_url_invalid", true, false)
	if err != nil {
		return protectedResourceMetadata{}, authorizationServerMetadata{}, err
	}
	key := [2]string{validated, expectedResource}
	discoveryCacheMu.Lock()
	cached, ok := discoveryCache[key]
	discoveryCacheMu.Unlock()
	if ok && cached.expires.After(time.Now()) {
		return cached.prm, cached.server, nil
	}
	var resource protectedResourceMetadata
	if known != nil {
		resource = *known
	} else {
		payload, err := d.transport.getJSON(ctx, validated)
		if err != nil {
			return protectedResourceMetadata{}, authorizationServerMetadata{}, err
		}
		resource, err = protectedResourceFromMapping(payload, expectedResource)
		if err != nil {
			return protectedResourceMetadata{}, authorizationServerMetadata{}, err
		}
	}
	candidates, err := authorizationServerMetadataURLs(resource.AuthorizationServer)
	if err != nil {
		return protectedResourceMetadata{}, authorizationServerMetadata{}, err
	}
	var serverPayload map[string]any
	var away error
	for _, candidate := range candidates {
		serverPayload, err = askPatiently(ctx, wait, true, func(ctx context.Context) (map[string]any, error) {
			return d.transport.getJSON(ctx, candidate)
		})
		if err == nil {
			break
		}
		if ctx.Err() != nil {
			return protectedResourceMetadata{}, authorizationServerMetadata{}, ctx.Err()
		}
		refusal, _ := AsError(err)
		if errorStatus(err) == 429 || (refusal != nil && refusal.Code == codeServerAway) {
			return protectedResourceMetadata{}, authorizationServerMetadata{}, err
		}
		if away == nil && awayStatus(errorStatus(err)) {
			away = err
		}
		serverPayload = nil
	}
	if serverPayload == nil && away != nil {
		return protectedResourceMetadata{}, authorizationServerMetadata{}, away // a server that restarts, not one without metadata
	}
	if serverPayload == nil {
		return protectedResourceMetadata{}, authorizationServerMetadata{}, authorizationError(
			"oauth_server_metadata_unavailable", "The authorization server metadata is unavailable.")
	}
	server, err := authorizationServerFromMapping(serverPayload, resource.AuthorizationServer)
	if err != nil {
		return protectedResourceMetadata{}, authorizationServerMetadata{}, err
	}
	discoveryCacheMu.Lock()
	discoveryCache[key] = discoveryCacheEntry{expires: time.Now().Add(discoveryCacheSeconds), server: server, prm: resource}
	discoveryCacheMu.Unlock()
	return resource, server, nil
}

var wwwAuthFieldCache sync.Map

// wwwAuthField is the MCP SDK's extract_field_from_www_auth.
func wwwAuthField(header, field string) string {
	if header == "" {
		return ""
	}
	pattern, ok := wwwAuthFieldCache.Load(field)
	if !ok {
		pattern = regexp.MustCompile(regexp.QuoteMeta(field) + `=(?:"([^"]+)"|([^\s,]+))`)
		wwwAuthFieldCache.Store(field, pattern)
	}
	match := pattern.(*regexp.Regexp).FindStringSubmatch(header)
	if match == nil {
		return ""
	}
	if match[1] != "" {
		return match[1]
	}
	return match[2]
}

// urlparsePath is urllib.parse.urlparse(url).path: the urlsplit path without
// the ";params" of its last segment.
func urlparsePath(path string) string {
	slash := strings.LastIndexByte(path, '/')
	if semicolon := strings.IndexByte(path[slash+1:], ';'); semicolon >= 0 {
		return path[:slash+1+semicolon]
	}
	return path
}

// joinAbsolutePath is urljoin(base, absolutePath) for an absolute path: dot
// segments resolved, the base's path ignored.
func joinAbsolutePath(base splitURL, absolutePath string) string {
	segments := strings.Split(absolutePath, "/")
	resolved := []string{}
	for _, segment := range segments {
		switch segment {
		case "..":
			if len(resolved) > 0 {
				resolved = resolved[:len(resolved)-1]
			}
		case ".":
		default:
			resolved = append(resolved, segment)
		}
	}
	if last := segments[len(segments)-1]; last == "." || last == ".." {
		resolved = append(resolved, "")
	}
	path := strings.Join(resolved, "/")
	if path == "" {
		path = "/"
	}
	return urlunsplit(splitURL{Scheme: base.Scheme, Netloc: base.Netloc, Path: path})
}

// protectedResourceDiscoveryURLs is build_protected_resource_metadata_discovery_urls.
func protectedResourceDiscoveryURLs(challengeURL, serverURL string) []string {
	urls := []string{}
	if challengeURL != "" {
		urls = append(urls, challengeURL)
	}
	parsed, err := urlsplit(serverURL)
	if err != nil {
		return urls
	}
	base := splitURL{Scheme: parsed.Scheme, Netloc: parsed.Netloc}
	path := urlparsePath(parsed.Path)
	if path != "" && path != "/" {
		urls = append(urls, joinAbsolutePath(base, "/.well-known/oauth-protected-resource"+path))
	}
	return append(urls, joinAbsolutePath(base, "/.well-known/oauth-protected-resource"))
}

// resourceURLFromServerURL is the MCP SDK's resource_url_from_server_url.
func resourceURLFromServerURL(serverURL string) string {
	parsed, err := urlsplit(serverURL)
	if err != nil {
		return serverURL
	}
	parsed.Scheme = strings.ToLower(parsed.Scheme)
	parsed.Netloc = strings.ToLower(parsed.Netloc)
	parsed.Fragment = ""
	return urlunsplit(parsed)
}

// checkResourceAllowed is the MCP SDK's check_resource_allowed.
func checkResourceAllowed(requested, configured string) bool {
	left, errLeft := urlsplit(requested)
	right, errRight := urlsplit(configured)
	if errLeft != nil || errRight != nil {
		return false
	}
	if !strings.EqualFold(left.Scheme, right.Scheme) || strings.ToLower(left.Netloc) != strings.ToLower(right.Netloc) {
		return false
	}
	requestedPath, configuredPath := urlparsePath(left.Path), urlparsePath(right.Path)
	if !strings.HasSuffix(requestedPath, "/") {
		requestedPath += "/"
	}
	if !strings.HasSuffix(configuredPath, "/") {
		configuredPath += "/"
	}
	return strings.HasPrefix(requestedPath, configuredPath)
}

func metadataAbsent(err error) bool {
	e, ok := AsError(err)
	return ok && e.Code == "oauth_metadata_request_failed" && (e.HTTPStatus == 404 || e.HTTPStatus == 410)
}

func metadataTransient(err error) bool {
	e, ok := AsError(err)
	if !ok || e.Code != "oauth_metadata_request_failed" {
		return false
	}
	return e.HTTPStatus == 0 || e.HTTPStatus == 408 || e.HTTPStatus >= 500
}

// endpointDiscovery is McpOAuthEndpointDiscovery, as far as a refresh needs it.
type endpointDiscovery struct {
	transport *oauthTransport
	oauth     *oauthDiscovery
	client    *http.Client
}

func newEndpointDiscovery(transport *oauthTransport, timeout time.Duration) *endpointDiscovery {
	if timeout < time.Second {
		timeout = time.Second
	}
	if timeout > 120*time.Second {
		timeout = 120 * time.Second
	}
	return &endpointDiscovery{transport: transport, oauth: &oauthDiscovery{transport: transport}, client: newHTTPClient(timeout)}
}

// mcpOAuthDiscoveryResult is McpOAuthDiscoveryResult.
type mcpOAuthDiscoveryResult struct {
	Endpoint                     string
	ProtectedResourceMetadataURL string
	ProtectedResource            protectedResourceMetadata
	AuthorizationServer          authorizationServerMetadata
	Scope                        string
}

func (d *endpointDiscovery) discover(ctx context.Context, endpoint, defaultScope string, wait *signInWait) (mcpOAuthDiscoveryResult, error) {
	var none mcpOAuthDiscoveryResult
	target, err := validateWebURL(endpoint, "oauth_mcp_endpoint_invalid", true, false)
	if err != nil {
		return none, err
	}
	challenge, err := askPatiently(ctx, wait, true, func(ctx context.Context) (string, error) { return d.probe(ctx, target) })
	if err != nil {
		return none, err
	}
	challengeMetadata := wwwAuthField(challenge, "resource_metadata")
	challengeScope := pyStrip(wwwAuthField(challenge, "scope"))
	var unanswered error
	for _, candidate := range protectedResourceDiscoveryURLs(challengeMetadata, target) {
		payload, err := askPatiently(ctx, wait, true, func(ctx context.Context) (map[string]any, error) {
			return d.transport.getJSON(ctx, candidate)
		})
		if err != nil {
			if ctx.Err() != nil {
				return none, ctx.Err()
			}
			if metadataAbsent(err) {
				continue
			}
			if metadataTransient(err) {
				if unanswered == nil {
					unanswered = err
				}
				continue
			}
			return none, err
		}
		published, err := validateResourceIdentifier(payload["resource"])
		if err != nil {
			return none, err
		}
		if !checkResourceAllowed(resourceURLFromServerURL(target), published) {
			return none, authorizationError("oauth_resource_mismatch", "The OAuth metadata belongs to a different protected resource.")
		}
		resource, err := protectedResourceFromMapping(payload, published)
		if err != nil {
			return none, err
		}
		metadataURL, err := validateWebURL(candidate, "oauth_resource_metadata_url_invalid", true, false)
		if err != nil {
			return none, err
		}
		var known *protectedResourceMetadata
		if wait != nil {
			known = &resource
		}
		discovered, server, err := d.oauth.discoverResource(ctx, metadataURL, resource.Resource, known, wait)
		if err != nil {
			return none, err
		}
		// The challenge's scope first, then the caller's declared needs, then
		// everything the resource advertises.
		scope := challengeScope
		if scope == "" {
			scope = pyStrip(defaultScope)
		}
		if scope == "" {
			scope = strings.Join(resource.ScopesSupported, " ")
		}
		return mcpOAuthDiscoveryResult{Endpoint: target, ProtectedResourceMetadataURL: metadataURL,
			ProtectedResource: discovered, AuthorizationServer: server, Scope: scope}, nil
	}
	if unanswered != nil {
		return none, unanswered
	}
	return none, authorizationError("oauth_resource_metadata_unavailable", "The MCP protected-resource metadata is unavailable.")
}

func (d *endpointDiscovery) probe(ctx context.Context, target string) (string, error) {
	requestID := newRequestID()
	body, _ := json.Marshal(map[string]any{
		"jsonrpc": "2.0", "id": "connection-hub-oauth-discovery", "method": "initialize",
		"params": map[string]any{
			"protocolVersion": LatestMCPProtocolVersion, "capabilities": map[string]any{},
			"clientInfo": map[string]any{"name": "connection-hub-cli", "version": "1"},
		},
	})
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, target, bytes.NewReader(body))
	if err != nil {
		return "", authorizationError("oauth_mcp_endpoint_invalid", "The OAuth server published an invalid URL.")
	}
	request.Header.Set("Accept", "application/json, text/event-stream")
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("MCP-Protocol-Version", LatestMCPProtocolVersion)
	request.Header.Set(requestIDHeader, requestID)
	response, err := d.client.Do(request)
	var payload []byte
	if err == nil {
		defer response.Body.Close()
		if response.ContentLength > maxOAuthResponseBytes {
			return "", authorizationError("oauth_response_too_large", "The MCP endpoint response is too large.")
		}
		payload, err = io.ReadAll(io.LimitReader(response.Body, maxOAuthResponseBytes+1))
		if err == nil && len(payload) > maxOAuthResponseBytes {
			return "", authorizationError("oauth_response_too_large", "The MCP endpoint response is too large.")
		}
	}
	if err != nil {
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		kind := failureKind(err)
		unreachable := authorizationError("oauth_mcp_endpoint_unreachable",
			"The MCP endpoint could not be reached for OAuth discovery ("+kind+", request_id "+requestID+").")
		unreachable.Details = map[string]any{"phase": "mcp_probe", "method": "POST",
			"url": safeRequestURL(target, ""), "failure_kind": kind, "request_id": requestID}
		return "", unreachable
	}
	if awayStatus(response.StatusCode) {
		return "", serverAwayError(response.StatusCode, oauthRetryAfterSeconds(response.Header.Get("Retry-After"), payload, time.Now()),
			map[string]any{"phase": "mcp_probe", "method": "POST", "url": safeRequestURL(target, ""), "request_id": requestID}, false)
	}
	if response.StatusCode != 401 {
		return "", authorizationError("oauth_challenge_not_advertised", "The MCP endpoint did not advertise OAuth authorization.")
	}
	return response.Header.Get("WWW-Authenticate"), nil
}
