// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"net/mail"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	maxOAuthResponseBytes     = 1024 * 1024
	maxOAuthErrorReasonChars  = 512
	maxTokenErrorDescription  = 240
	maxOAuthRetryAfterSeconds = 86_400
	requestIDHeader           = "X-Request-ID"
)

// oauthTokenErrorCodes are the registered token-endpoint error codes; only one
// of these travels with a failure.
var oauthTokenErrorCodes = map[string]bool{
	"invalid_request": true, "invalid_client": true, "invalid_grant": true, "unauthorized_client": true,
	"unsupported_grant_type": true, "invalid_scope": true, "invalid_target": true,
	"authorization_pending": true, "slow_down": true, "access_denied": true, "expired_token": true,
	"device_code_replayed": true, "device_client_mismatch": true, "device_card_mismatch": true,
	"device_card_revision_conflict": true, "card_continuity_required": true,
	"server_error": true, "temporarily_unavailable": true,
}

var tokenRunRE = regexp.MustCompile(`[A-Za-z0-9._~+/=-]{16,}`)

// newHTTPClient is the OAuth client of client_pool.py: no redirects, no proxy
// from the environment, no cookies, keep-alive connections.
func newHTTPClient(timeout time.Duration) *http.Client {
	transport := &http.Transport{
		Proxy:               nil,
		MaxIdleConns:        20,
		MaxIdleConnsPerHost: 20,
		MaxConnsPerHost:     20,
		IdleConnTimeout:     60 * time.Second,
		ForceAttemptHTTP2:   true,
	}
	return &http.Client{
		Transport: transport,
		Timeout:   timeout,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
}

func newRequestID() string {
	buffer := make([]byte, 8)
	_, _ = rand.Read(buffer)
	return hex.EncodeToString(buffer)
}

func requestLabel(failureCode string) string {
	switch failureCode {
	case "oauth_metadata_request_failed":
		return "OAuth metadata"
	case "oauth_client_registration_failed":
		return "OAuth client registration"
	case "oauth_token_request_failed":
		return "OAuth token"
	}
	return "OAuth"
}

func safeRequestURL(endpoint, failureCode string) string {
	if failureCode == "oauth_metadata_request_failed" {
		return endpoint
	}
	parsed, err := urlsplit(endpoint)
	if err != nil {
		return endpoint
	}
	return urlunsplit(splitURL{Scheme: parsed.Scheme, Netloc: parsed.Netloc, Path: parsed.Path})
}

func boundedReason(value any) string {
	text, ok := value.(string)
	if !ok {
		return ""
	}
	joined := strings.Join(strings.FieldsFunc(text, pyIsSpace), " ")
	runes := []rune(joined)
	if len(runes) > maxOAuthErrorReasonChars {
		runes = runes[:maxOAuthErrorReasonChars]
	}
	return string(runes)
}

func metadataResponseReason(body []byte, reasonPhrase string) string {
	if decoded, err := decodeJSON(body); err == nil {
		if payload, ok := decoded.(map[string]any); ok {
			for _, key := range []string{"detail", "error", "error_description", "message"} {
				if reason := boundedReason(payload[key]); reason != "" {
					return reason
				}
			}
		}
	}
	return boundedReason(reasonPhrase)
}

// tokenErrorCode is _token_error_code.
func tokenErrorCode(body []byte) string {
	decoded, err := decodeJSON(body)
	if err != nil {
		return ""
	}
	payload, ok := decoded.(map[string]any)
	if !ok {
		return ""
	}
	code, _ := payload["error"].(string)
	if oauthTokenErrorCodes[code] {
		return code
	}
	return ""
}

// tokenErrorDescription is _token_error_description: the server's description
// only when it cannot echo a submitted value.
func tokenErrorDescription(body []byte, submitted map[string]string) string {
	decoded, err := decodeJSON(body)
	if err != nil {
		return ""
	}
	payload, ok := decoded.(map[string]any)
	if !ok {
		return ""
	}
	description, ok := payload["error_description"].(string)
	if !ok || pyStrip(description) == "" || runeLen(description) > maxTokenErrorDescription || !printableASCII(description) {
		return ""
	}
	if tokenRunRE.MatchString(description) {
		return ""
	}
	unquoted, err := url.PathUnescape(description)
	if err != nil {
		unquoted = pyUnquoteLenient(description)
	}
	haystacks := []string{strings.ToLower(description), strings.ToLower(unquoted)}
	for _, value := range submitted {
		text := strings.ToLower(value)
		if len(text) < 8 {
			continue
		}
		for start := 0; start+8 <= len(text); start++ {
			window := text[start : start+8]
			for _, haystack := range haystacks {
				if strings.Contains(haystack, window) {
					return ""
				}
			}
		}
	}
	return pyStrip(description)
}

// pyUnquoteLenient is urllib.parse.unquote, which leaves an invalid escape as is.
func pyUnquoteLenient(value string) string {
	var out bytes.Buffer
	for index := 0; index < len(value); index++ {
		if value[index] == '%' && index+2 < len(value) {
			if decoded, err := hex.DecodeString(value[index+1 : index+3]); err == nil {
				out.Write(decoded)
				index += 2
				continue
			}
		}
		out.WriteByte(value[index])
	}
	return out.String()
}

// oauthRetryAfterSeconds is discovery._retry_after_seconds: the Retry-After
// header (seconds or an HTTP date), else a JSON body's retry_after number,
// clamped to [0, 86400].
func oauthRetryAfterSeconds(header string, body []byte, now time.Time) *int {
	raw := pyStrip(header)
	var seconds *float64
	if raw != "" {
		if value, err := strconv.ParseFloat(raw, 64); (err == nil || errors.Is(err, strconv.ErrRange)) && !strings.ContainsAny(strings.ToLower(raw), "xp_") {
			if math.IsNaN(value) {
				// Python: min(86400, nan) is 86400.
				value = maxOAuthRetryAfterSeconds
			}
			seconds = &value
		} else if when, err := mail.ParseDate(raw); err == nil {
			value := when.Sub(now).Seconds()
			seconds = &value
		}
	}
	if seconds == nil {
		if decoded, err := decodeJSON(body); err == nil {
			if payload, ok := decoded.(map[string]any); ok {
				if number, ok := payload["retry_after"].(json.Number); ok {
					if value, err := number.Float64(); err == nil || errors.Is(err, strconv.ErrRange) {
						seconds = &value
					}
				}
			}
		}
	}
	if seconds == nil {
		return nil
	}
	clamped := math.Max(0, math.Min(maxOAuthRetryAfterSeconds, *seconds))
	result := int(clamped)
	return &result
}

type requestFailure struct {
	failureCode, method, endpoint string
	status                        int
	serverReason, failureKind     string
	oauthError                    string
	retryAfter                    *int
	requestID                     string
}

// requestError is _request_error.
func requestError(f requestFailure) *Error {
	safe := safeRequestURL(f.endpoint, f.failureCode)
	label := requestLabel(f.failureCode)
	details := map[string]any{"method": f.method, "url": safe}
	if f.requestID != "" {
		details["request_id"] = f.requestID
	}
	if f.status != 0 {
		details["status"] = f.status
	}
	if f.retryAfter != nil {
		details["retry_after_seconds"] = *f.retryAfter
	}
	if f.serverReason != "" {
		details["server_reason"] = f.serverReason
	}
	if f.oauthError != "" {
		details["oauth_error"] = f.oauthError
	}
	if f.failureKind != "" {
		details["failure_kind"] = f.failureKind
	}
	var message string
	if f.status == 0 {
		message = fmt.Sprintf("%s %s %s could not be reached", label, f.method, safe)
		if f.failureKind != "" {
			message += " (" + f.failureKind + ")"
		}
		message += "."
	} else {
		message = fmt.Sprintf("%s %s %s returned HTTP %d", label, f.method, safe, f.status)
		if f.serverReason != "" {
			message += ": " + f.serverReason
		}
		message += "."
	}
	if f.requestID != "" {
		message = message[:len(message)-1] + " (request_id " + f.requestID + ")."
	}
	err := authorizationError(f.failureCode, message)
	err.HTTPStatus = f.status
	err.RetryAfterSeconds = f.retryAfter
	err.Details = details
	return err
}

// failureKind names a transport failure by kind, as httpx's exception class
// names it, never by its text, which may carry the URL.
func failureKind(err error) string {
	var urlErr *url.Error
	if errors.As(err, &urlErr) {
		err = urlErr.Err
	}
	var opErr *net.OpError
	dial := errors.As(err, &opErr) && opErr.Op == "dial"
	var timeout interface{ Timeout() bool }
	isTimeout := errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &timeout) && timeout.Timeout())
	switch {
	case isTimeout && dial:
		return "ConnectTimeout"
	case isTimeout:
		return "ReadTimeout"
	case dial:
		return "ConnectError"
	case errors.Is(err, io.ErrUnexpectedEOF), errors.Is(err, io.EOF):
		return "RemoteProtocolError"
	}
	return "TransportError"
}

// oauthTransport is HttpxOAuthTransport.
type oauthTransport struct {
	client *http.Client
}

func newOAuthTransport(timeout time.Duration) *oauthTransport {
	if timeout < time.Second {
		timeout = time.Second
	}
	if timeout > 120*time.Second {
		timeout = 120 * time.Second
	}
	return &oauthTransport{client: newHTTPClient(timeout)}
}

func (t *oauthTransport) getJSON(ctx context.Context, rawURL string) (map[string]any, error) {
	return t.requestJSON(ctx, http.MethodGet, rawURL, requestBody{}, map[int]bool{200: true}, "oauth_metadata_request_failed")
}

func (t *oauthTransport) postForm(ctx context.Context, rawURL string, form map[string]string) (map[string]any, error) {
	return t.requestJSON(ctx, http.MethodPost, rawURL, requestBody{form: form}, map[int]bool{200: true, 201: true}, "oauth_token_request_failed")
}

// postJSON is HttpxOAuthTransport.post_json: a client registration.
func (t *oauthTransport) postJSON(ctx context.Context, rawURL string, payload map[string]any) (map[string]any, error) {
	encoded, err := json.Marshal(payload)
	if err != nil {
		return nil, authorizationError("oauth_value_invalid", "An OAuth request value is invalid.")
	}
	return t.requestJSON(ctx, http.MethodPost, rawURL, requestBody{json: encoded}, map[int]bool{200: true, 201: true}, "oauth_client_registration_failed")
}

// requestBody is one request's form or JSON body; neither for a GET.
type requestBody struct {
	form map[string]string
	json []byte
}

func encodeForm(form map[string]string) string {
	keys := make([]string, 0, len(form))
	for key := range form {
		keys = append(keys, key)
	}
	// httpx keeps the mapping's order; the server reads the form by name, so a
	// stable order is enough here.
	sort.Strings(keys)
	values := url.Values{}
	parts := make([]string, 0, len(keys))
	for _, key := range keys {
		values.Set(key, form[key])
		parts = append(parts, url.QueryEscape(key)+"="+url.QueryEscape(form[key]))
	}
	return strings.Join(parts, "&")
}

func (t *oauthTransport) requestJSON(ctx context.Context, method, rawURL string, outgoing requestBody, expected map[int]bool, failureCode string) (map[string]any, error) {
	endpoint, err := validateWebURL(rawURL, "oauth_endpoint_invalid", true, false)
	if err != nil {
		return nil, err
	}
	requestID := newRequestID()
	form := outgoing.form
	var body io.Reader
	if form != nil {
		body = strings.NewReader(encodeForm(form))
	} else if outgoing.json != nil {
		body = bytes.NewReader(outgoing.json)
	}
	request, err := http.NewRequestWithContext(ctx, method, endpoint, body)
	if err != nil {
		return nil, requestError(requestFailure{failureCode: failureCode, method: method, endpoint: endpoint,
			failureKind: "InvalidURL", requestID: requestID})
	}
	request.Header.Set("Accept", "application/json")
	request.Header.Set(requestIDHeader, requestID)
	if form != nil {
		request.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	} else if outgoing.json != nil {
		request.Header.Set("Content-Type", "application/json")
	}
	response, err := t.client.Do(request)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, requestError(requestFailure{failureCode: failureCode, method: method, endpoint: endpoint,
			failureKind: failureKind(err), requestID: requestID})
	}
	defer response.Body.Close()
	if response.ContentLength > maxOAuthResponseBytes {
		return nil, authorizationError("oauth_response_too_large", "The OAuth server response is too large.")
	}
	payload, err := io.ReadAll(io.LimitReader(response.Body, maxOAuthResponseBytes+1))
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, requestError(requestFailure{failureCode: failureCode, method: method, endpoint: endpoint,
			failureKind: failureKind(err), requestID: requestID})
	}
	if len(payload) > maxOAuthResponseBytes {
		return nil, authorizationError("oauth_response_too_large", "The OAuth server response is too large.")
	}
	if !expected[response.StatusCode] {
		failure := requestFailure{failureCode: failureCode, method: method, endpoint: endpoint,
			status: response.StatusCode, requestID: requestID,
			retryAfter: oauthRetryAfterSeconds(response.Header.Get("Retry-After"), payload, time.Now())}
		switch failureCode {
		case "oauth_metadata_request_failed":
			failure.serverReason = metadataResponseReason(payload, reasonPhrase(response))
		case "oauth_token_request_failed":
			failure.oauthError = tokenErrorCode(payload)
			failure.serverReason = failure.oauthError
			if description := tokenErrorDescription(payload, form); failure.oauthError != "" && description != "" {
				failure.serverReason = failure.oauthError + " (" + description + ")"
			}
		}
		return nil, requestError(failure)
	}
	decoded, err := decodeJSON(payload)
	if err != nil {
		return nil, authorizationError("oauth_response_invalid", "The OAuth server returned an invalid JSON response.")
	}
	mapping, ok := decoded.(map[string]any)
	if !ok {
		return nil, authorizationError("oauth_response_invalid", "The OAuth server returned an invalid JSON response.")
	}
	return mapping, nil
}

func reasonPhrase(response *http.Response) string {
	status := response.Status
	if index := strings.IndexByte(status, ' '); index >= 0 {
		return status[index+1:]
	}
	return http.StatusText(response.StatusCode)
}
