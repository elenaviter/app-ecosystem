// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
	"io"
	"log"
	"math"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
)

// AuthorizationCallback is the browser's authorization response
// (authorization.callback.AuthorizationCallback). Issuer is "" when the
// response carried none.
type AuthorizationCallback struct {
	code   string
	Issuer string
}

// String never shows the code.
func (c AuthorizationCallback) String() string {
	return "AuthorizationCallback(issuer=" + strconv.Quote(c.Issuer) + ")"
}

// GoString never shows the code.
func (c AuthorizationCallback) GoString() string { return c.String() }

const callbackPath = "/callback"

// callbackState is _CallbackState: the one response the callback accepts.
type callbackState struct {
	expectedState  string
	expectedIssuer string
	issuerRequired bool
	mu             sync.Mutex
	done           chan struct{}
	set            bool
	callback       *AuthorizationCallback
	err            error
}

func newCallbackState(expectedState, expectedIssuer string, issuerRequired bool) *callbackState {
	return &callbackState{expectedState: expectedState, expectedIssuer: expectedIssuer,
		issuerRequired: issuerRequired, done: make(chan struct{})}
}

func (s *callbackState) finish() {
	s.set = true
	close(s.done)
}

// complete is _CallbackState.complete: the status and message for one
// response query. errNonASCIICompare is returned where Python's
// compare_digest raises TypeError, and the request then gets no response.
func (s *callbackState) complete(query string) (int, string, error) {
	values, err := pyParseQS(query, true, true, 16)
	if err != nil {
		return 400, "The authorization response is invalid.", nil
	}
	states := values["state"]
	if len(states) != 1 {
		return 400, "The authorization response state is invalid.", nil
	}
	same, err := compareDigest(states[0], s.expectedState)
	if err != nil {
		return 0, "", err
	}
	if !same {
		return 400, "The authorization response state is invalid.", nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.set {
		return 409, "This authorization response was already received.", nil
	}
	providerErrors, codes, issuers := values["error"], values["code"], values["iss"]
	if len(providerErrors) > 0 {
		if len(providerErrors) != 1 {
			return 400, "The authorization response is invalid.", nil
		}
		s.err = authorizationError("oauth_authorization_denied", "The authorization server did not approve this request.")
		s.finish()
		return 400, "Authorization was not approved.", nil
	}
	if len(codes) != 1 || codes[0] == "" {
		return 400, "The authorization response has no code.", nil
	}
	if len(issuers) > 1 {
		return 400, "The authorization response issuer is invalid.", nil
	}
	issuer := ""
	if len(issuers) == 1 {
		issuer = strings.TrimRight(issuers[0], "/")
	}
	if issuer != "" {
		same, err := compareDigest(issuer, s.expectedIssuer)
		if err != nil {
			return 0, "", err
		}
		if !same {
			return 400, "The authorization response issuer is invalid.", nil
		}
	}
	if s.issuerRequired && issuer == "" {
		return 400, "The authorization response has no issuer.", nil
	}
	s.callback = &AuthorizationCallback{code: codes[0], Issuer: issuer}
	s.finish()
	return 200, "Authorization response received. You may close this tab. Return to the terminal to confirm setup.", nil
}

func (s *callbackState) close() {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.set {
		return
	}
	s.err = authorizationError("oauth_callback_closed", "The OAuth callback was closed before authorization completed.")
	s.finish()
}

// ServeHTTP is the callback's request handler (CallbackHandler.do_GET).
func (s *callbackState) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		respondCallback(w, http.StatusNotImplemented, "Unsupported method ("+r.Method+")")
		return
	}
	// Python reads the request line as ISO-8859-1: one character per byte.
	target := latin1String(r.RequestURI)
	if strings.HasPrefix(target, "//") {
		// http.server reduces a path's leading slashes to one.
		target = "/" + strings.TrimLeft(target, "/")
	}
	if len(r.RequestURI) > 8192 {
		respondCallback(w, 414, "The authorization response is too large.")
		return
	}
	parsed, err := urlsplit(target)
	if err != nil || parsed.Path != callbackPath {
		// urlsplit raising ValueError ends Python's handler without a response.
		if err != nil {
			panic(http.ErrAbortHandler)
		}
		respondCallback(w, 404, "This callback address is not active.")
		return
	}
	status, message, err := s.complete(parsed.Query)
	if err != nil {
		panic(http.ErrAbortHandler)
	}
	respondCallback(w, status, message)
}

// latin1String decodes bytes as ISO-8859-1, as http.server decodes a request line.
func latin1String(raw string) string {
	runes := make([]rune, len(raw))
	for index := 0; index < len(raw); index++ {
		runes[index] = rune(raw[index])
	}
	return string(runes)
}

func discardLogger() *log.Logger { return log.New(io.Discard, "", 0) }

func respondCallback(w http.ResponseWriter, status int, message string) {
	body := `<!doctype html><html><head><meta charset="utf-8">` +
		"<title>Connection Hub</title></head><body><p>" + pyHTMLEscape(message) + "</p></body></html>"
	header := w.Header()
	header.Set("Content-Type", "text/html; charset=utf-8")
	header.Set("Content-Length", strconv.Itoa(len(body)))
	header.Set("Cache-Control", "no-store")
	header.Set("Pragma", "no-cache")
	header.Set("X-Content-Type-Options", "nosniff")
	header.Set("Connection", "close")
	w.WriteHeader(status)
	_, _ = w.Write([]byte(body))
}

// LoopbackCallbackServer receives one browser authorization response on
// http://127.0.0.1:<port>/callback (authorization.callback.LoopbackCallbackServer).
type LoopbackCallbackServer struct {
	state    *callbackState
	listener net.Listener
	server   *http.Server
	served   chan struct{}
	once     sync.Once
}

// callbackConfigurationInvalid is the callback's configuration refusal.
func callbackConfigurationInvalid(message string) error {
	return authorizationError("oauth_callback_configuration_invalid", message)
}

// NewLoopbackCallbackServer opens the callback on 127.0.0.1:port (0: a free
// port) for a response carrying expectedState from expectedIssuer.
func NewLoopbackCallbackServer(expectedState, expectedIssuer string, issuerRequired bool, port int) (*LoopbackCallbackServer, error) {
	state := pyStrip(expectedState)
	if state == "" {
		return nil, callbackConfigurationInvalid("The OAuth callback configuration is invalid.")
	}
	issuer, err := validateCallbackIssuer(expectedIssuer)
	if err != nil {
		return nil, err
	}
	if port < 0 || port > 65535 {
		return nil, callbackConfigurationInvalid("The OAuth callback port is invalid.")
	}
	listener, err := net.Listen("tcp4", net.JoinHostPort("127.0.0.1", strconv.Itoa(port)))
	if err != nil {
		return nil, authorizationError("oauth_callback_unavailable", "Could not open a local authorization callback.").withCause(err)
	}
	callback := &LoopbackCallbackServer{
		state:    newCallbackState(state, issuer, issuerRequired),
		listener: listener,
		served:   make(chan struct{}),
	}
	callback.server = &http.Server{
		Handler:           callback.state,
		ReadHeaderTimeout: 30 * time.Second,
		ErrorLog:          discardLogger(),
	}
	callback.server.SetKeepAlivesEnabled(false)
	go func() {
		defer close(callback.served)
		_ = callback.server.Serve(listener)
	}()
	return callback, nil
}

// validateCallbackIssuer is authorization.validation.validate_web_url for the
// expected issuer (allow_query=False), its trailing slashes removed.
func validateCallbackIssuer(value string) (string, error) {
	raw := pyStrip(value)
	if raw == "" || runeLen(raw) > 8192 {
		return "", callbackConfigurationInvalid("The authorization server published an invalid URL.")
	}
	validated, err := validateWebURL(raw, "oauth_callback_configuration_invalid", false, false)
	if err != nil {
		if e, ok := AsError(err); ok {
			switch e.Message {
			case "OAuth requires HTTPS except when the server is on this device.":
				e.Message = "Authorization requires HTTPS except on this device."
			default:
				e.Message = "The authorization server published an invalid URL."
			}
		}
		return "", err
	}
	return strings.TrimRight(validated, "/"), nil
}

// RedirectURI is the callback URL the authorization server sends the browser to.
func (c *LoopbackCallbackServer) RedirectURI() string {
	port := c.listener.Addr().(*net.TCPAddr).Port
	return "http://127.0.0.1:" + strconv.Itoa(port) + callbackPath
}

// Wait is wait: the accepted response, waiting at most timeout (bounded to
// one second through 30 minutes) or until ctx ends.
func (c *LoopbackCallbackServer) Wait(ctx context.Context, timeout time.Duration) (AuthorizationCallback, error) {
	seconds := math.Max(1.0, math.Min(timeout.Seconds(), 1800.0))
	timer := time.NewTimer(time.Duration(seconds * float64(time.Second)))
	defer timer.Stop()
	select {
	case <-c.state.done:
	case <-timer.C:
		return AuthorizationCallback{}, authorizationError("oauth_callback_timeout", "Timed out waiting for browser authorization.")
	case <-ctx.Done():
		return AuthorizationCallback{}, ctx.Err()
	}
	c.state.mu.Lock()
	defer c.state.mu.Unlock()
	if c.state.err != nil {
		return AuthorizationCallback{}, c.state.err
	}
	if c.state.callback == nil {
		return AuthorizationCallback{}, authorizationError("oauth_callback_invalid", "The browser returned an invalid authorization response.")
	}
	return *c.state.callback, nil
}

// Close stops the callback; a Wait still running returns oauth_callback_closed.
func (c *LoopbackCallbackServer) Close() error {
	c.once.Do(func() {
		c.state.close()
		shutdown, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if err := c.server.Shutdown(shutdown); err != nil && !errors.Is(err, http.ErrServerClosed) {
			_ = c.server.Close()
		}
		select {
		case <-c.served:
		case <-time.After(2 * time.Second):
		}
	})
	return nil
}
