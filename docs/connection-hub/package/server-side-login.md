---
id: docs/connection-hub/package/server-side-login
title: "Server-side login: one platform session for every surface"
summary: "The host-neutral server-side login package: one HttpOnly cookie, a server-held identity result, sliding renewal, OIDC and Google authenticator adapters, and the protocols a host implements."
status: "active"
tags: ["connection-hub", "package", "server-side-login", "oidc", "cognito", "google", "session", "bff"]
updated_at: 2026-09-23
see_also:
  - "./delegated-authority-and-admission.md"
  - "./oauth-delegated-credential-protocol.md"
  - "https://github.com/kdcube/kdcube/blob/main/app/ai-app/docs/service/auth/server-side-login-and-platform-session-README.md"
---

# Server-Side Login

`connection_hub.server_side_login` is a host-neutral implementation of the
backend-for-frontend login pattern. The browser holds one
HttpOnly, Secure, SameSite=Lax cookie with a signed session token. The server
holds the identity result, renews nothing in the browser, and every surface
of a platform (a control plane, a widget, an application-served site) asks one
profile endpoint whether it is signed in. Sign-out in one tab signs out all,
because there is one cookie.

## Why

Three browser copies of "get an identity token into a cookie" (a chat
frontend, a website, a widget) each ran an OIDC client in JavaScript, wrote
bearer tokens into cookies any same-origin script could read, and renewed
only while one particular tab was open. Sharing a refresh token across tabs
extends a long-lived credential to every script on the origin; iframe silent
renewal depends on third-party cookies browsers are retiring. A server-held
session needs neither: the cookie is unreadable to scripts, the server slides
the session on activity, and a site needs only `/profile` and a sign-in
redirect.

## What it is

Host-neutral by construction: the subpackage imports nothing from the rest of
Connection Hub and nothing from any platform, a test pins that boundary.
Everything a host owns is injected through protocols:

| Protocol | The host supplies |
| --- | --- |
| `SessionBackend` | `login_or_register(identity, expires_at)`, `validate(token, now)`, `touch(session_id, expires_at, now)`, `logout(token)`: sessions and the platform user record behind them (KDCube: PostgreSQL authority with a generation-scoped, fenced Redis projection). |
| `LoginAttemptStore` | `put(attempt)`, `take(state)`: one-time login attempts; `take` returns an attempt at most once. |
| `UpstreamIdentity` | The host-neutral protocol name for an authenticator adapter: `begin(attempt) -> redirect url`, `complete(params, attempt) -> VerifiedIdentity`, `logout_url()`. |
| `CookiePolicy` | Names and attributes of the session cookie, the login-attempt cookie, and the return cookie that carries the destination across the identity provider's sign-out. `StandardCookiePolicy` is the default. |
| `IdTokenVerifier` | Signature, issuer, audience and expiry of an authenticator's ID token. `oidc_jwt.PyJwtVerifier` when PyJWT is installed (`pip install connection-hub[oidc]`). |

`BrowserSessionFlow` is the flow itself, four pure methods a host's router
mounts:

```text
begin_login(next)                      -> LoginRedirect: where to send the browser, the attempt cookie
complete_login(params, attempt_binding) -> LoginCompleted: the session cookie, where to redirect
validate_request(token)                -> SessionState, slid forward when due, or None
logout(token)                          -> LogoutCompleted: the cleared cookie, the authenticator logout URL
```

## The login attempt

`begin_login` stores a one-time attempt under a random `state` (with a PKCE
verifier and a nonce) and hands the browser a second random secret, the
`binding`, in a short-lived HttpOnly cookie (`__Host-kdcube-login` by
default). `complete_login` takes the attempt out of the store, so an
authorization code cannot be replayed, and requires the binding cookie to
match, so only the browser that started the sign-in can finish it. The
destination goes through `safe_next_path` when the login starts: a same-origin
absolute path or the default, never a host, a scheme, `//`, or a backslash.
The callback never chooses where the browser goes. A deployment with a
website on another origin lists that origin in `SessionPolicy.return_origins`
(exact, or `https://*.example.com`); `safe_next_target` then also accepts an
absolute URL on a listed origin, for the sign-in and for the return after
the identity provider's sign-out.

## Sliding renewal

`SessionPolicy(idle_ttl_seconds=12h, max_ttl_seconds=7d, touch_interval_seconds=60)`.
A validated request whose last extension is older than the touch interval
moves the session's expiry to the idle limit from now, never past the maximum
since sign-in. The cookie's max-age is the maximum, so the browser keeps the
cookie while the server decides. Nothing in the browser renews anything.

## Authenticator Adapters

- `oidc.OidcCodeFlow`: the OIDC authorization-code flow with PKCE for any
  issuer. `OidcClientConfig.cognito(...)` presets a Cognito user pool: the
  hosted UI's `/logout` with `logout_uri` as the post-logout parameter.
  Discovery, the code exchange and ID-token verification are injectable;
  the defaults use `httpx` and the injected verifier. The `nonce` claim must
  equal the attempt's nonce.
  Both the generic configuration and Cognito factory accept
  `extra_authorize_params`, for example `{"prompt": "select_account"}` for
  interactive account selection. The configuration copies the supplied map;
  reserved response type, client, redirect, scope, state, nonce and PKCE fields,
  and `client_secret`, are rejected rather than overridden. Extras are checked
  again before the browser redirect and never copied into the token exchange.
  With no extras, authorization behavior is unchanged. A host selects this
  policy explicitly; it is not a default or a silent-renewal policy.
  `identity_providers` lists the issuer's federated providers a sign-in may go
  straight to, by the exact name the issuer knows (Cognito: `Google`, or an
  OIDC provider's name such as `LinkedIn`). `begin_login(next,
  identity_provider="Google")` stores the name on the attempt and the redirect
  carries `identity_provider=Google`, so the issuer sends the browser straight
  to that provider and its own page never shows. A fixed `prompt` stays on that
  redirect: with `select_account`, Cognito managed login forwards it and Google
  lets the person choose the account; without it Google may sign in the account
  the browser already has. A name not on the list is refused (`identity_provider_unknown`)
  before anything is stored, and `identity_provider` may not be fixed in the
  extras. Empty list: no direct provider sign-in.
- `google_identity.GoogleIdentityUpstream`: the Google Identity Services
  credential posted to the host's login page, verified against Google's
  issuers and the web client id, bound to the attempt by nonce. This is the
  port of the platform's reference Google login with its three hardening
  gaps closed by construction (one-time bound attempt, nonce, destination
  guard).

## A website's own sign-in page

`cognito_password.CognitoPasswordAuth` lets a website show its own sign-in
form instead of the Cognito page, with the same session at the end. Everything
happens on the server; the browser posts to the host and receives only the
platform's own cookie.

| Flow method | What the page posts | What it gets back |
|---|---|---|
| `begin_password(next)` | nothing | the attempt cookie and a `state` |
| `password_sign_in(state, email, password)` | email, password | the session, or a `PasswordStep` |
| `password_answer(state, answers)` | `new_password`, `code` or `mfa_type` | the session, or the next `PasswordStep` |

- **One attempt, many steps.** Each step takes the one-time attempt and, when a
  challenge follows, stores the same sign-in under a fresh `state` with the
  same browser binding, destination and expiry. A replayed `state` finds
  nothing; another browser's cookie is refused before the password is sent.
- **Challenges** (`PasswordStep.challenge`): `NEW_PASSWORD_REQUIRED` (an invited
  person's first sign-in; when the pool requires profile details then,
  `public.required_attributes` names them, an answer without them is refused as
  `attributes_required` naming the missing ones, and `answers.attributes` gives
  them), `SOFTWARE_TOKEN_MFA`, `SMS_MFA`, `EMAIL_OTP`,
  `SELECT_MFA_TYPE`, and `MFA_SETUP`, where the server asks Cognito for an
  authenticator secret (`public.totp_secret`, `public.totp_uri` for a QR code)
  and verifies the first code. Any other challenge is refused
  (`challenge_unsupported`). Cognito's challenge `Session` stays in the
  attempt's metadata on the server and never leaves it; it is dropped before
  the session's metadata is written.
- **The identity** comes only from the ID token, verified with the redirect
  lane's verifier (issuer, audience, `token_use: id`), as `cognito:<sub>`: a
  person is the same platform user whichever way they sign in.
- **Reasons, not details.** Errors are `PasswordRejected(reason, state=...)`. A
  wrong password and an unknown email are both `credentials_rejected`; only a
  password policy message is passed on as detail. `state` is where the page may
  try again; empty when the sign-in must start over (a challenge session that
  expired).
- **Reset:** the flow's `request_password_reset(email)` returns nothing, the same
  for an unknown email, a sent code, and a refusal only a real account can get
  (its rate limit, a failed delivery); refusals are logged. A host answers one
  "sent" for all of them; `confirm_password_reset(email, code, new_password)`. The flow's
  `identity_providers` lists the social providers a page may offer as buttons.
- A client with a secret sends `SECRET_HASH` on every call. The pool's client
  must allow `USER_PASSWORD_AUTH`. The calls use Cognito's public user-pool API
  and need no AWS credentials.

## The token

`kst1.<base64url claims>.<base64url HMAC-SHA256>` with sorted compact JSON
claims, the platform's own session token, byte for byte. A host with its own
session registry keeps minting tokens as it does; `memory.MemorySessionBackend`
shows a complete backend for tests and single-process hosts.

## What a host mounts

The host's router translates the flow into HTTP: a login route that calls
`begin_login(next)` and answers a redirect with the attempt cookie set, a
callback route that calls `complete_login` with the query parameters and the
attempt cookie and answers a redirect with the session cookie set and the
attempt cookie cleared, a logout route, and the request validation in the
gateway with the sliding touch. A host offering its own sign-in page also mounts
the password steps above as POST routes bound to the attempt cookie, checks the
request's Origin, and throttles them per address and per account: the flow
itself keeps no counters. The KDCube platform mounts them under
`/api/platform/session/*`; see the platform's session README.
