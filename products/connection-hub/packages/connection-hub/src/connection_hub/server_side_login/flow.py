# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""``BrowserSessionFlow``: the four moves of server-side login,
as pure methods a host's router calls and translates into HTTP.

    begin_login(next)            -> where to redirect, the attempt cookie
    complete_login(params, ...)  -> the session cookie, where to redirect
    validate_request(token)      -> the live session, slid forward when due
    logout(token)                -> the cleared cookie, an upstream logout URL

and, for a website's own sign-in page, the password steps:

    begin_password(next)                       -> the attempt cookie and its state
    password_sign_in(state, email, password)   -> the session, or the next challenge
    password_answer(state, answers)            -> the session, or the next challenge

``begin_login(next, identity_provider=...)`` sends the browser straight to one
social provider (Google, LinkedIn) through the upstream, skipping its own page,
when the upstream allows that provider by name.

The login attempt is one-time and browser-bound: ``begin_login`` stores it
under a random ``state`` and hands the browser a separate random ``binding``
in a short-lived cookie; ``complete_login`` takes the attempt out of the store
(so a code cannot be replayed) and requires the binding cookie to match, so
only the browser that started the sign-in can finish it. The destination is
validated when the login starts, never trusted from the callback.

Sliding renewal: a validated request whose last extension is older than the
touch interval moves the session's expiry to ``policy.expiry_after``, the idle
limit from now bounded by the maximum since sign-in. The cookie's max-age is
the maximum, so the browser keeps the cookie while the server decides.
"""

from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from connection_hub.server_side_login.model import (
    CookieSpec,
    IssuedSession,
    LoginAttempt,
    SessionPolicy,
    SessionState,
    VerifiedIdentity,
)
from connection_hub.server_side_login.next_url import safe_next_target
from connection_hub.server_side_login.cognito_password import CognitoPasswordAuth, PasswordChallenge
from connection_hub.server_side_login.protocols import (
    CookiePolicy,
    LoginAttemptStore,
    SessionBackend,
    UpstreamIdentity,
    UpstreamRejected,
)


class LoginRejected(Exception):
    """A sign-in that cannot complete; ``reason`` is a short code the host
    may show or log: ``attempt_missing`` (expired, consumed, or never
    started), ``binding_mismatch`` (another browser), or the upstream's own
    reason."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


class LoginAttemptRejected(LoginRejected):
    """The attempt itself is unusable: missing, expired, or not this browser's."""


@dataclass(frozen=True)
class LoginRedirect:
    """Where to send the browser (empty when the upstream posts a credential
    to the host instead), and the attempt cookie to set."""

    redirect_url: str
    attempt_cookie: CookieSpec
    attempt: LoginAttempt


@dataclass(frozen=True)
class PasswordStep:
    """The page's next step on its own sign-in form: post to ``state`` next.

    ``challenge`` is empty for the first step (the email and password form);
    otherwise Cognito's challenge name, with ``public`` what the page may show
    (the MFA choices, where a code went, the authenticator secret to enrol).
    """

    state: str
    challenge: str = ""
    public: Mapping[str, Any] = field(default_factory=dict)
    attempt_cookie: CookieSpec | None = None


class PasswordRejected(LoginRejected):
    """A password step failed; ``state`` is where the page may try again
    (empty when the sign-in must start over)."""

    def __init__(self, reason: str, detail: str = "", *, state: str = "") -> None:
        super().__init__(reason, detail)
        self.state = state


@dataclass(frozen=True)
class LoginCompleted:
    session: IssuedSession
    identity: VerifiedIdentity
    session_cookie: CookieSpec
    clear_attempt_cookie: CookieSpec
    redirect_to: str


@dataclass(frozen=True)
class LogoutCompleted:
    ended: bool
    clear_session_cookie: CookieSpec
    upstream_logout_url: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)


class BrowserSessionFlow:
    def __init__(
        self,
        *,
        backend: SessionBackend,
        attempts: LoginAttemptStore,
        upstream: UpstreamIdentity,
        cookies: CookiePolicy,
        policy: SessionPolicy | None = None,
        clock: Callable[[], float] = time.time,
        token_factory: Callable[[int], str] = secrets.token_urlsafe,
        password: CognitoPasswordAuth | None = None,
    ) -> None:
        self._backend = backend
        self._password = password
        self._attempts = attempts
        self._upstream = upstream
        self._cookies = cookies
        self._policy = policy or SessionPolicy()
        self._clock = clock
        self._token = token_factory

    @property
    def policy(self) -> SessionPolicy:
        return self._policy

    @property
    def upstream(self) -> UpstreamIdentity:
        return self._upstream

    @property
    def cookies(self) -> CookiePolicy:
        return self._cookies

    def _now(self) -> int:
        return int(self._clock())

    def allows_identity_provider(self, name: str) -> bool:
        """Whether ``begin_login(identity_provider=name)`` may send the browser
        straight to that provider: the upstream lists it by name."""
        check = getattr(self._upstream, "allows_identity_provider", None)
        return bool(name) and callable(check) and bool(check(name))

    @property
    def password_enabled(self) -> bool:
        return self._password is not None

    async def begin_login(
        self,
        next_raw: str | None = None,
        *,
        metadata: Mapping[str, Any] | None = None,
        identity_provider: str = "",
    ) -> LoginRedirect:
        extra = dict(metadata or {})
        provider = str(identity_provider or "").strip()
        if provider:
            # Only a provider the deployment lists; never a value passed through from the browser as is.
            if not self.allows_identity_provider(provider):
                raise LoginRejected("identity_provider_unknown", "this sign-in provider is not offered here")
            extra["identity_provider"] = provider
        now = self._now()
        attempt = LoginAttempt(
            state=self._token(32),
            binding=self._token(32),
            nonce=self._token(32),
            code_verifier=self._token(64),
            next_path=safe_next_target(next_raw, allowed_origins=self._policy.return_origins),
            created_at=now,
            expires_at=now + self._policy.attempt_ttl_seconds,
            upstream=self._upstream.name,
            metadata=extra,
        )
        await self._attempts.put(attempt)
        redirect_url = await self._upstream.begin(attempt)
        return LoginRedirect(
            redirect_url=redirect_url,
            attempt_cookie=self._cookies.attempt_cookie(attempt.binding, max_age=self._policy.attempt_ttl_seconds),
            attempt=attempt,
        )

    async def complete_login(
        self,
        params: Mapping[str, Any],
        *,
        attempt_binding: str | None,
        metadata: Mapping[str, Any] | None = None,
    ) -> LoginCompleted:
        state = str(params.get("state") or "").strip()
        if not state:
            raise LoginAttemptRejected("attempt_missing", "the callback names no login attempt")
        attempt = await self._attempts.take(state)
        if attempt is None:
            raise LoginAttemptRejected("attempt_missing", "the login attempt is unknown, expired, or already used")
        presented = str(attempt_binding or "")
        if not presented or not hmac.compare_digest(presented.encode("utf-8"), attempt.binding.encode("utf-8")):
            raise LoginAttemptRejected("binding_mismatch", "the sign-in was started by another browser")
        try:
            identity = await self._upstream.complete(params, attempt)
        except UpstreamRejected as exc:
            raise LoginRejected(exc.reason, exc.detail) from exc
        now = self._now()
        expires_at = self._policy.expiry_after(now=now, issued_at=now)
        session = await self._backend.login_or_register(
            identity,
            expires_at=expires_at,
            metadata={"upstream": self._upstream.name, **dict(attempt.metadata), **dict(metadata or {})},
        )
        return LoginCompleted(
            session=session,
            identity=identity,
            session_cookie=self._cookies.session_cookie(session.token, max_age=self._policy.max_ttl_seconds),
            clear_attempt_cookie=self._cookies.clear_attempt_cookie(),
            redirect_to=attempt.next_path,
        )

    # ---- the website's own sign-in page -------------------------------------

    def _password_auth(self) -> CognitoPasswordAuth:
        if self._password is None:
            raise LoginRejected("password_sign_in_off", "this deployment signs in on the provider's page")
        return self._password

    async def begin_password(self, next_raw: str | None = None, *, metadata: Mapping[str, Any] | None = None) -> PasswordStep:
        """Start a sign-in on the website's own form: the same one-time,
        browser-bound attempt as ``begin_login``, with no redirect."""
        self._password_auth()
        now = self._now()
        attempt = LoginAttempt(
            state=self._token(32),
            binding=self._token(32),
            nonce=self._token(32),
            code_verifier=self._token(64),
            next_path=safe_next_target(next_raw, allowed_origins=self._policy.return_origins),
            created_at=now,
            expires_at=now + self._policy.attempt_ttl_seconds,
            upstream=self._password_auth().name,
            metadata={**dict(metadata or {}), "method": "password"},
        )
        await self._attempts.put(attempt)
        return PasswordStep(
            state=attempt.state,
            attempt_cookie=self._cookies.attempt_cookie(attempt.binding, max_age=self._policy.attempt_ttl_seconds),
        )

    async def _take_password_attempt(self, state: str, attempt_binding: str | None) -> LoginAttempt:
        state = str(state or "").strip()
        attempt = await self._attempts.take(state) if state else None
        if attempt is None or (attempt.metadata or {}).get("method") != "password":
            raise LoginAttemptRejected("attempt_missing", "the sign-in has expired; start again")
        presented = str(attempt_binding or "")
        if not presented or not hmac.compare_digest(presented.encode("utf-8"), attempt.binding.encode("utf-8")):
            raise LoginAttemptRejected("binding_mismatch", "the sign-in was started by another browser")
        return attempt

    async def _next_attempt(self, attempt: LoginAttempt, challenge: PasswordChallenge | None) -> LoginAttempt:
        """The same sign-in under a fresh one-time state: same browser binding,
        same destination and expiry, the challenge (if any) kept server-side."""
        metadata = {key: value for key, value in dict(attempt.metadata or {}).items() if key != "challenge"}
        if challenge is not None:
            metadata["challenge"] = challenge.stored()
        following = LoginAttempt(
            state=self._token(32),
            binding=attempt.binding,
            nonce=attempt.nonce,
            code_verifier=attempt.code_verifier,
            next_path=attempt.next_path,
            created_at=attempt.created_at,
            expires_at=attempt.expires_at,
            upstream=attempt.upstream,
            metadata=metadata,
        )
        if following.expires_at > self._now():
            await self._attempts.put(following)
        return following

    async def _password_outcome(self, attempt: LoginAttempt, step, metadata: Mapping[str, Any] | None) -> PasswordStep | LoginCompleted:
        try:
            outcome = await step()
        except UpstreamRejected as exc:
            pending = PasswordChallenge.from_stored((attempt.metadata or {}).get("challenge"))
            # A wrong password or code may be tried again under a fresh state. During a challenge,
            # credentials_rejected means Cognito's challenge session is gone: the sign-in starts over.
            again = ""
            if not (pending is not None and exc.reason == "credentials_rejected") and attempt.expires_at > self._now():
                again = (await self._next_attempt(attempt, pending)).state
            raise PasswordRejected(exc.reason, exc.detail, state=again) from exc
        if outcome.challenge is not None:
            following = await self._next_attempt(attempt, outcome.challenge)
            return PasswordStep(state=following.state, challenge=outcome.challenge.name, public=dict(outcome.challenge.public))
        identity = outcome.identity
        assert identity is not None
        now = self._now()
        expires_at = self._policy.expiry_after(now=now, issued_at=now)
        carried = {key: value for key, value in dict(attempt.metadata or {}).items() if key not in {"challenge", "method"}}
        session = await self._backend.login_or_register(
            identity,
            expires_at=expires_at,
            metadata={"upstream": attempt.upstream, "method": "password", **carried, **dict(metadata or {})},
        )
        return LoginCompleted(
            session=session,
            identity=identity,
            session_cookie=self._cookies.session_cookie(session.token, max_age=self._policy.max_ttl_seconds),
            clear_attempt_cookie=self._cookies.clear_attempt_cookie(),
            redirect_to=attempt.next_path,
        )

    async def password_sign_in(
        self,
        state: str,
        username: str,
        password: str,
        *,
        attempt_binding: str | None,
        metadata: Mapping[str, Any] | None = None,
    ) -> PasswordStep | LoginCompleted:
        """The email and password from the page: a session, or the next challenge."""
        auth = self._password_auth()
        attempt = await self._take_password_attempt(state, attempt_binding)
        if (attempt.metadata or {}).get("challenge"):
            pending = await self._next_attempt(attempt, PasswordChallenge.from_stored(attempt.metadata["challenge"]))
            raise PasswordRejected("challenge_pending", "answer the current step first", state=pending.state)
        return await self._password_outcome(attempt, lambda: auth.sign_in(username, password), metadata)

    async def password_answer(
        self,
        state: str,
        answers: Mapping[str, Any],
        *,
        attempt_binding: str | None,
        metadata: Mapping[str, Any] | None = None,
    ) -> PasswordStep | LoginCompleted:
        """The page's answer to the pending challenge: a session, or the next challenge."""
        auth = self._password_auth()
        attempt = await self._take_password_attempt(state, attempt_binding)
        challenge = PasswordChallenge.from_stored((attempt.metadata or {}).get("challenge"))
        if challenge is None:
            raise LoginAttemptRejected("challenge_missing", "there is no step to answer; start again")
        return await self._password_outcome(attempt, lambda: auth.answer(challenge, answers), metadata)

    async def request_password_reset(self, username: str) -> Mapping[str, Any]:
        """Send a reset code; answers the same whether or not the account exists."""
        try:
            return await self._password_auth().request_reset(username)
        except UpstreamRejected as exc:
            raise PasswordRejected(exc.reason, exc.detail) from exc

    async def confirm_password_reset(self, username: str, code: str, new_password: str) -> None:
        try:
            await self._password_auth().confirm_reset(username, code, new_password)
        except UpstreamRejected as exc:
            raise PasswordRejected(exc.reason, exc.detail) from exc

    @property
    def identity_providers(self) -> tuple[str, ...]:
        """The social providers a sign-in may go straight to (the upstream's list)."""
        config = getattr(self._upstream, "config", None)
        return tuple(getattr(config, "identity_providers", ()) or ())

    async def validate_request(self, token: str | None, *, now: int | None = None) -> SessionState | None:
        """The live session for a cookie token, extended when due. ``None``
        for no token, a bad token, or a session that is gone."""
        if not token:
            return None
        moment = int(now if now is not None else self._now())
        state = await self._backend.validate(token, now=moment)
        if state is None:
            return None
        if moment - state.last_seen_at < self._policy.touch_interval_seconds:
            return state
        target = self._policy.expiry_after(now=moment, issued_at=state.issued_at)
        if target <= state.expires_at:
            return state
        return await self._backend.touch(state.session_id, expires_at=target, now=moment)

    async def logout(self, token: str | None, *, post_logout_redirect: str = "") -> LogoutCompleted:
        ended = bool(token) and await self._backend.logout(str(token))
        return LogoutCompleted(
            ended=ended,
            clear_session_cookie=self._cookies.clear_session_cookie(),
            # The upstream's post-logout target is a registered absolute URL the
            # host configures, not a browser-supplied path; it passes as given.
            upstream_logout_url=self._upstream.logout_url(post_logout_redirect=str(post_logout_redirect or "")),
        )


__all__ = [
    "BrowserSessionFlow",
    "LoginAttemptRejected",
    "LoginCompleted",
    "LoginRedirect",
    "LoginRejected",
    "LogoutCompleted",
    "PasswordRejected",
    "PasswordStep",
]
