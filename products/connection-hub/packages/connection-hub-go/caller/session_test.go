// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// fakeHub is an MCP endpoint that challenges for OAuth, with its protected
// resource metadata, authorization server metadata and token endpoint.
type fakeHub struct {
	server       *httptest.Server
	mu           sync.Mutex
	forms        []url.Values
	tokenStatus  int    // 0: 200
	tokenBody    string // used when tokenStatus is set
	retryAfter   string
	tokenDelay   time.Duration
	issued       atomic.Int64
	refreshToken string
	inflight     atomic.Int64
	maxInflight  atomic.Int64
}

func newFakeHub(t *testing.T) *fakeHub {
	hub := &fakeHub{refreshToken: "refresh-0"}
	mux := http.NewServeMux()
	hub.server = httptest.NewServer(mux)
	t.Cleanup(hub.server.Close)
	base := hub.server.URL
	mux.HandleFunc("/mcp", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("WWW-Authenticate", `Bearer resource_metadata="`+base+`/.well-known/oauth-protected-resource/mcp", scope="mcp:tools"`)
		w.WriteHeader(http.StatusUnauthorized)
	})
	mux.HandleFunc("/.well-known/oauth-protected-resource/mcp", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, map[string]any{"resource": base + "/mcp", "authorization_servers": []string{base},
			"scopes_supported": []string{"mcp:tools"}})
	})
	mux.HandleFunc("/.well-known/oauth-authorization-server", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, map[string]any{"issuer": base, "authorization_endpoint": base + "/authorize",
			"token_endpoint": base + "/oauth/token", "grant_types_supported": []string{"authorization_code", "refresh_token"},
			"response_types_supported": []string{"code"}, "code_challenge_methods_supported": []string{"S256"},
			"token_endpoint_auth_methods_supported": []string{"none"}})
	})
	mux.HandleFunc("/oauth/token", func(w http.ResponseWriter, r *http.Request) {
		_ = r.ParseForm()
		now := hub.inflight.Add(1)
		defer hub.inflight.Add(-1)
		for {
			seen := hub.maxInflight.Load()
			if now <= seen || hub.maxInflight.CompareAndSwap(seen, now) {
				break
			}
		}
		hub.mu.Lock()
		hub.forms = append(hub.forms, r.PostForm)
		status, body, retry, delay := hub.tokenStatus, hub.tokenBody, hub.retryAfter, hub.tokenDelay
		hub.mu.Unlock()
		if delay > 0 {
			time.Sleep(delay)
		}
		if status != 0 {
			if retry != "" {
				w.Header().Set("Retry-After", retry)
			}
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			_, _ = w.Write([]byte(body))
			return
		}
		n := hub.issued.Add(1)
		writeJSON(w, map[string]any{"access_token": fmt.Sprintf("access-%d", n), "refresh_token": fmt.Sprintf("refresh-%d", n),
			"token_type": "Bearer", "expires_in": 3600, "access_id": "acc_42", "card_kind": "agent"})
	})
	return hub
}

func writeJSON(w http.ResponseWriter, value any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(value)
}

func (h *fakeHub) formCount() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.forms)
}

type sessionFixture struct {
	services *CallerServices
	backend  *MemoryBackend
	hub      *fakeHub
	profile  CallerProfile
}

func strPtr(value string) *string { return &value }

func newSessionFixture(t *testing.T, expiresAt int64) *sessionFixture {
	t.Helper()
	hub := newFakeHub(t)
	backend := NewMemoryBackend()
	root := t.TempDir()
	services := BuildCallerServices(NewStatePaths(root), WithNativeBackend(backend),
		WithCredentialLockDir(filepath.Join(root, "locks")), withPlatform("linux"))
	base := hub.server.URL
	profile := CallerProfile{
		Name: "card", Endpoint: base + "/mcp", CredentialRef: "0123456789abcdef0123456789abcdef",
		AccessID: strPtr("acc_42"), AuthType: AuthTypeOAuth,
		OAuth: &ProfileOAuthMetadata{Issuer: base, TokenEndpoint: base + "/oauth/token", ClientID: "client-1",
			ClientSource: "dcr", Scope: "mcp:tools", CardKind: CardKindAgent},
		CreatedAt: "2026-12-11T10:00:00+00:00", UpdatedAt: "2026-12-11T10:00:00+00:00",
	}
	ctx := context.Background()
	if err := services.Profiles.Add(ctx, profile); err != nil {
		t.Fatal(err)
	}
	token := NewOAuthTokenSetForTest("access-0", "refresh-0", expiresAt, "mcp:tools", strPtr("acc_42"), strPtr("agent"))
	if err := services.OAuthProfileSessions.credentials.Put(ctx, profile.CredentialRef, token); err != nil {
		t.Fatal(err)
	}
	return &sessionFixture{services: services, backend: backend, hub: hub, profile: profile}
}

func (f *sessionFixture) stored(t *testing.T) OAuthTokenSet {
	t.Helper()
	token, ok, err := f.services.OAuthProfileSessions.credentials.Get(context.Background(), f.profile.CredentialRef)
	if err != nil || !ok {
		t.Fatalf("stored token: ok=%v err=%v", ok, err)
	}
	return token
}

func TestAccessTokenCurrentNeedsNoNetwork(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+3600)
	bearer, err := f.services.ResolveProfileBearer(context.Background(), "card")
	if err != nil || bearer.Reveal() != "access-0" {
		t.Fatalf("bearer: %v", err)
	}
	if f.hub.formCount() != 0 {
		t.Fatalf("a current token was refreshed")
	}
	expiry, err := f.services.OAuthProfileSessions.AccessTokenExpiry(context.Background(), "card", bearer)
	if err != nil || expiry != f.stored(t).ExpiresAt {
		t.Fatalf("expiry %d: %v", expiry, err)
	}
	if other, _ := f.services.OAuthProfileSessions.AccessTokenExpiry(context.Background(), "card", NewBearer("other")); other != 0 {
		t.Fatalf("expiry of a different bearer: %d", other)
	}
}

func TestAccessTokenExpiringRefreshesAndCommits(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+30)
	bearer, err := f.services.ResolveProfileBearer(context.Background(), "card")
	if err != nil {
		t.Fatalf("refresh: %v", err)
	}
	if bearer.Reveal() != "access-1" {
		t.Fatalf("got a different token than the server issued")
	}
	stored := f.stored(t)
	if stored.accessToken != "access-1" || stored.refreshToken != "refresh-1" || stored.refreshAttempt != "" {
		t.Fatalf("stored token after refresh is not the replacement: %v", stored)
	}
	form := f.hub.forms[0]
	if form.Get("grant_type") != "refresh_token" || form.Get("refresh_token") != "refresh-0" ||
		form.Get("client_id") != "client-1" || form.Get("scope") != "mcp:tools" || form.Has("resource") {
		t.Fatalf("refresh form: %v", form)
	}
	if !validRefreshAttempt(form.Get("refresh_attempt")) {
		t.Fatalf("no refresh attempt id was sent")
	}
	profile, err := f.services.Profiles.Require(context.Background(), "card")
	if err != nil || profile.UpdatedAt == f.profile.UpdatedAt {
		t.Fatalf("profile record not updated: %v", err)
	}
}

func TestRefreshAccessTokenForcesRefresh(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+3600)
	bearer, err := f.services.OAuthProfileSessions.RefreshAccessToken(context.Background(), "card")
	if err != nil || bearer.Reveal() != "access-1" || f.hub.formCount() != 1 {
		t.Fatalf("forced refresh: %v", err)
	}
}

// Two parts of one program hold the same token, and each wants a new one: the
// second gets the one the first was given. No token is printed.
func TestRefreshFromAHeldTokenTakesTheOneAlreadyStored(t *testing.T) {
	ctx := context.Background()
	held := func(f *sessionFixture) Bearer {
		t.Helper()
		bearer, err := f.services.OAuthProfileSessions.AccessToken(ctx, "card")
		if err != nil {
			t.Fatal(err)
		}
		return bearer
	}
	same := func(a, b Bearer) bool { return a.value == b.value }
	for name, together := range map[string]bool{"one after the other": false, "at the same moment": true} {
		t.Run(name, func(t *testing.T) {
			f := newSessionFixture(t, time.Now().Unix()+3600)
			sessions, first := f.services.OAuthProfileSessions, held(f)
			got, errs := make([]Bearer, 3), make([]error, 3)
			var wg sync.WaitGroup
			for i := range got {
				wg.Add(1)
				ask := func() {
					defer wg.Done()
					got[i], errs[i] = sessions.RefreshAccessTokenFrom(ctx, "card", first, time.Minute)
				}
				if together {
					go ask()
				} else {
					ask()
				}
			}
			wg.Wait()
			for i := range got {
				if errs[i] != nil || same(got[i], first) || !same(got[i], got[0]) {
					t.Fatalf("part %d: %v, the old token again: %t, the same new one: %t", i, errs[i], same(got[i], first), same(got[i], got[0]))
				}
			}
			if f.hub.formCount() != 1 {
				t.Fatalf("the server was asked %d times", f.hub.formCount())
			}
		})
	}
	t.Run("the stored token is the held one, or none is held", func(t *testing.T) {
		f := newSessionFixture(t, time.Now().Unix()+3600)
		sessions, first := f.services.OAuthProfileSessions, held(f)
		if _, err := sessions.RefreshAccessTokenFrom(ctx, "card", first, time.Minute); err != nil || f.hub.formCount() != 1 {
			t.Fatalf("%v, asked %d", err, f.hub.formCount())
		}
		if _, err := sessions.RefreshAccessTokenFrom(ctx, "card", Bearer{}, time.Minute); err != nil || f.hub.formCount() != 2 {
			t.Fatalf("%v, asked %d", err, f.hub.formCount())
		}
	})
	t.Run("the stored token is about to end", func(t *testing.T) {
		f := newSessionFixture(t, time.Now().Unix()+3600)
		sessions, first := f.services.OAuthProfileSessions, held(f)
		for range 2 {
			if _, err := sessions.RefreshAccessTokenFrom(ctx, "card", first, 1000*time.Hour); err != nil {
				t.Fatal(err)
			}
		}
		if f.hub.formCount() != 2 {
			t.Fatalf("asked %d times", f.hub.formCount())
		}
	})
}

func TestRefreshRefusalClearsAttemptAndCarriesStatus(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+30)
	f.hub.tokenStatus = 400
	f.hub.tokenBody = `{"error":"invalid_grant","error_description":"The refresh token was revoked."}`
	_, err := f.services.OAuthProfileSessions.AccessToken(context.Background(), "card")
	e, ok := AsError(err)
	if !ok || e.Code != "oauth_token_request_failed" || e.HTTPStatus != 400 || e.Details["oauth_error"] != "invalid_grant" {
		t.Fatalf("refusal: %#v", err)
	}
	if !strings.Contains(e.Message, "invalid_grant (The refresh token was revoked.)") {
		t.Fatalf("message: %s", e.Message)
	}
	if strings.Contains(e.Error(), "refresh-0") || strings.Contains(fmt.Sprint(e.Details), "refresh-0") {
		t.Fatalf("the error carries the refresh token")
	}
	if stored := f.stored(t); stored.refreshAttempt != "" || stored.refreshToken != "refresh-0" {
		t.Fatalf("a settled attempt stayed stored, or the token changed")
	}
}

func TestRefreshRateLimitKeepsAttemptAndRetryAfter(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+30)
	f.hub.tokenStatus = 429
	f.hub.tokenBody = `{"error":"slow_down"}`
	f.hub.retryAfter = "42"
	_, err := f.services.OAuthProfileSessions.AccessToken(context.Background(), "card")
	e, ok := AsError(err)
	if !ok || e.HTTPStatus != 429 || e.RetryAfterSeconds == nil || *e.RetryAfterSeconds != 42 {
		t.Fatalf("rate limit: %#v", err)
	}
	first := f.stored(t).refreshAttempt
	if !validRefreshAttempt(first) {
		t.Fatalf("an undecided refresh lost its attempt id")
	}
	// The retry sends the same attempt id.
	f.hub.tokenStatus = 0
	if _, err := f.services.OAuthProfileSessions.AccessToken(context.Background(), "card"); err != nil {
		t.Fatal(err)
	}
	if got := f.hub.forms[1].Get("refresh_attempt"); got != first {
		t.Fatalf("the retry used a new attempt id")
	}
}

func TestRefreshSurvivesCallerCancellation(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+30)
	f.hub.tokenDelay = 300 * time.Millisecond
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	_, err := f.services.OAuthProfileSessions.AccessToken(ctx, "card")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("want the caller's deadline, got %v", err)
	}
	if left := DrainPendingRefreshes(5 * time.Second); left != 0 {
		t.Fatalf("%d refreshes still running", left)
	}
	if stored := f.stored(t); stored.accessToken != "access-1" {
		t.Fatalf("the rotated token was lost when the caller went away")
	}
}

func TestConcurrentCallersRefreshOnce(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+30)
	f.hub.tokenDelay = 100 * time.Millisecond
	var wg sync.WaitGroup
	results := make([]string, 6)
	errs := make([]error, 6)
	for index := range results {
		wg.Add(1)
		go func(index int) {
			defer wg.Done()
			bearer, err := f.services.OAuthProfileSessions.AccessToken(context.Background(), "card")
			results[index], errs[index] = bearer.Reveal(), err
		}(index)
	}
	wg.Wait()
	for index := range results {
		if errs[index] != nil || results[index] != "access-1" {
			t.Fatalf("caller %d: %q %v", index, results[index], errs[index])
		}
	}
	if f.hub.formCount() != 1 {
		t.Fatalf("%d refreshes for one expiry", f.hub.formCount())
	}
}

func TestRefreshWithoutRefreshTokenNeedsLogin(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+30)
	token := NewOAuthTokenSetForTest("access-0", "", time.Now().Unix()+30, "mcp:tools", strPtr("acc_42"), strPtr("agent"))
	_ = f.services.OAuthProfileSessions.credentials.Put(context.Background(), f.profile.CredentialRef, token)
	_, err := f.services.OAuthProfileSessions.AccessToken(context.Background(), "card")
	if CodeOf(err) != "oauth_profile_login_required" {
		t.Fatalf("got %v", err)
	}
}

func TestServerChangeIsRefused(t *testing.T) {
	f := newSessionFixture(t, time.Now().Unix()+30)
	profile := f.profile
	oauth := *profile.OAuth
	oauth.TokenEndpoint = f.hub.server.URL + "/elsewhere"
	profile.OAuth = &oauth
	if err := f.services.Profiles.Update(context.Background(), profile); err != nil {
		t.Fatal(err)
	}
	_, err := f.services.OAuthProfileSessions.AccessToken(context.Background(), "card")
	if CodeOf(err) != "oauth_profile_server_changed" {
		t.Fatalf("got %v", err)
	}
}

func TestResolveStaticBearer(t *testing.T) {
	backend := NewMemoryBackend()
	services := BuildCallerServices(NewStatePaths(t.TempDir()), WithNativeBackend(backend), withPlatform("linux"))
	ctx := context.Background()
	profile := CallerProfile{Name: "static", Endpoint: "https://hub.example/mcp", CredentialRef: "00000000000000000000000000000001",
		AuthType: AuthTypeStaticBearer, CreatedAt: "2026-12-11T10:00:00+00:00", UpdatedAt: "2026-12-11T10:00:00+00:00"}
	if err := services.Profiles.Add(ctx, profile); err != nil {
		t.Fatal(err)
	}
	if _, err := services.ResolveProfileBearer(ctx, "static"); CodeOf(err) != "credential_missing" {
		t.Fatalf("missing credential: %v", err)
	}
	if err := services.Credentials.Put(ctx, profile.CredentialRef, NewBearer("Bearer s3cret")); err != nil {
		t.Fatal(err)
	}
	bearer, err := services.ResolveProfileBearer(ctx, "static")
	if err != nil || bearer.Reveal() != "s3cret" {
		t.Fatalf("static bearer: %v", err)
	}
	if _, err := services.ResolveProfileBearer(ctx, "absent"); CodeOf(err) != "profile_not_found" {
		t.Fatalf("absent profile: %v", err)
	}
	backend.State = LockLocked
	if _, err := services.ResolveProfileBearer(ctx, "static"); CodeOf(err) != "credential_store_locked" {
		t.Fatalf("locked store: %v", err)
	}
}
