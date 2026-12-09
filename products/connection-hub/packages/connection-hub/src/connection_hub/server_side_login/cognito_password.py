# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Sign-in with an email and password on the website's own page, against a
Cognito user pool, entirely server-side.

The browser posts the email and password to the host; the host calls Cognito's
``InitiateAuth`` (``USER_PASSWORD_AUTH``) from the server. Cognito answers with
tokens or a challenge:

- ``NEW_PASSWORD_REQUIRED``: an invited person sets a password on first sign-in;
- ``SOFTWARE_TOKEN_MFA``: a code from an authenticator app;
- ``MFA_SETUP``: the pool requires MFA and the person has none yet: the server
  asks Cognito for a TOTP secret (``AssociateSoftwareToken``), the page shows
  it, and the first code verifies it (``VerifySoftwareToken``);
- ``SMS_MFA`` / ``EMAIL_OTP``: a code sent by Cognito;
- ``SELECT_MFA_TYPE``: the person picks one of the above.

Cognito's challenge ``Session`` never reaches the browser: the host keeps it
in the one-time login attempt (``LoginAttempt.metadata["challenge"]``) and the
browser holds only the attempt's binding cookie and a fresh ``state`` per step.
When Cognito returns tokens, only the ID token is used: it is verified with the
same verifier as the redirect lane (signature, issuer, audience), and becomes
the same ``VerifiedIdentity`` (``cognito:<sub>``), so a person is the same
platform user whichever way they signed in. No Cognito token reaches the
browser; the session is the platform's own cookie.

Errors map to short reasons a page can word for a person, never revealing
whether an account exists: an unknown email and a wrong password are both
``credentials_rejected``.

The Cognito calls are injected (``CognitoIdp``) so tests run against a fake.
The default uses Cognito's public JSON API over ``httpx``; these operations
need no AWS credentials, only the app client id (and its secret, as
``SECRET_HASH``, when the client has one).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Protocol, runtime_checkable

from connection_hub.server_side_login.model import VerifiedIdentity, email_verified_claim
from connection_hub.server_side_login.protocols import IdTokenVerifier, UpstreamRejected

#: The challenges this flow answers. Any other is refused as ``challenge_unsupported``.
SUPPORTED_CHALLENGES = frozenset({
    "NEW_PASSWORD_REQUIRED",
    "SOFTWARE_TOKEN_MFA",
    "MFA_SETUP",
    "SMS_MFA",
    "EMAIL_OTP",
    "SELECT_MFA_TYPE",
})

#: Cognito error types and the reason the page words for a person.
_ERROR_REASONS = {
    "NotAuthorizedException": "credentials_rejected",
    "UserNotFoundException": "credentials_rejected",
    "PasswordResetRequiredException": "password_reset_required",
    "UserNotConfirmedException": "account_not_confirmed",
    "CodeMismatchException": "code_rejected",
    "EnableSoftwareTokenMFAException": "code_rejected",
    "ExpiredCodeException": "code_expired",
    "InvalidPasswordException": "password_policy",
    "TooManyRequestsException": "try_later",
    "TooManyFailedAttemptsException": "try_later",
    "LimitExceededException": "try_later",
    "CodeDeliveryFailureException": "code_not_sent",
    "InvalidParameterException": "request_invalid",
}

CognitoCall = Callable[[str, Mapping[str, Any]], Awaitable[Mapping[str, Any]]]

logger = logging.getLogger(__name__)


class CognitoError(Exception):
    """A Cognito API error: ``kind`` is Cognito's error type (``NotAuthorizedException``...)."""

    def __init__(self, kind: str, message: str = "") -> None:
        super().__init__(message or kind)
        self.kind = kind
        self.message = message


def rejected(exc: CognitoError) -> UpstreamRejected:
    """The person-facing reason for a Cognito error. A password policy message
    is Cognito's own policy text, safe to show; every other detail is dropped."""
    reason = _ERROR_REASONS.get(exc.kind, "sign_in_failed")
    return UpstreamRejected(reason, exc.message if reason == "password_policy" else "")


@runtime_checkable
class CognitoIdp(Protocol):
    """The unauthenticated Cognito user-pool operations the page needs."""

    async def call(self, operation: str, payload: Mapping[str, Any]) -> Mapping[str, Any]: ...


class HttpCognitoIdp:
    """Cognito's JSON API (``AWSCognitoIdentityProviderService.<Operation>``)."""

    def __init__(self, region: str, *, timeout: float = 20.0) -> None:
        region = str(region or "").strip()
        if not region:
            raise ValueError("a Cognito region is required")
        self._url = f"https://cognito-idp.{region}.amazonaws.com/"
        self._timeout = timeout

    async def call(self, operation: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        import httpx

        headers = {
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": f"AWSCognitoIdentityProviderService.{operation}",
        }
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(self._url, json=dict(payload), headers=headers)
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code >= 400:
            kind = str((body or {}).get("__type") or "").rsplit("#", 1)[-1] or "ServiceError"
            raise CognitoError(kind, str((body or {}).get("message") or (body or {}).get("Message") or ""))
        return body if isinstance(body, Mapping) else {}


@dataclass(frozen=True)
class CognitoPasswordConfig:
    """The pool and app client. ``issuer`` is the pool's issuer URL
    (``https://cognito-idp.<region>.amazonaws.com/<pool id>``), the same the
    redirect lane verifies against. ``totp_issuer`` names the account in an
    authenticator app."""

    region: str
    user_pool_id: str
    client_id: str
    client_secret: str = ""
    provider: str = "cognito"
    totp_issuer: str = ""

    def __post_init__(self) -> None:
        for name in ("region", "user_pool_id", "client_id"):
            if not str(getattr(self, name) or "").strip():
                raise ValueError(f"cognito password config needs {name}")

    @property
    def issuer(self) -> str:
        return f"https://cognito-idp.{self.region}.amazonaws.com/{self.user_pool_id}"

    def secret_hash(self, username: str) -> str:
        digest = hmac.new(self.client_secret.encode("utf-8"), (username + self.client_id).encode("utf-8"), hashlib.sha256).digest()
        return base64.b64encode(digest).decode("ascii")


@dataclass(frozen=True)
class PasswordChallenge:
    """A step the person must answer on the page.

    ``name`` is Cognito's challenge. ``session`` and ``username`` stay on the
    server (in the login attempt). ``public`` is what the page may show:
    the MFA choices, where a code was sent, or the TOTP secret to enrol.
    """

    name: str
    session: str
    username: str
    public: Mapping[str, Any] = field(default_factory=dict)

    def stored(self) -> dict[str, Any]:
        return {"name": self.name, "session": self.session, "username": self.username, "public": dict(self.public)}

    @classmethod
    def from_stored(cls, value: Any) -> "PasswordChallenge | None":
        if not isinstance(value, Mapping) or not value.get("name") or not value.get("session"):
            return None
        return cls(name=str(value["name"]), session=str(value["session"]), username=str(value.get("username") or ""),
                   public=dict(value.get("public") or {}))


@dataclass(frozen=True)
class PasswordOutcome:
    """Either a verified identity or the next challenge, never both."""

    identity: VerifiedIdentity | None = None
    challenge: PasswordChallenge | None = None


class CognitoPasswordAuth:
    """The password, challenge and reset operations against one pool and client."""

    def __init__(self, config: CognitoPasswordConfig, *, verifier: IdTokenVerifier, idp: CognitoIdp | None = None) -> None:
        self._config = config
        self._verifier = verifier
        self._idp = idp or HttpCognitoIdp(config.region)

    @property
    def config(self) -> CognitoPasswordConfig:
        return self._config

    @property
    def name(self) -> str:
        return self._config.provider

    async def _call(self, operation: str, payload: dict[str, Any]) -> Mapping[str, Any]:
        try:
            return await self._idp.call(operation, payload)
        except CognitoError as exc:
            raise rejected(exc) from exc

    def _with_top_secret(self, params: dict[str, Any], username: str) -> dict[str, Any]:
        """ForgotPassword and ConfirmForgotPassword take the hash as a top-level SecretHash."""
        if self._config.client_secret:
            params["SecretHash"] = self._config.secret_hash(username)
        return params

    def _with_secret(self, params: dict[str, Any], username: str) -> dict[str, Any]:
        if self._config.client_secret and username:
            params["SECRET_HASH"] = self._config.secret_hash(username)
        return params

    async def sign_in(self, username: str, password: str) -> PasswordOutcome:
        username = str(username or "").strip()
        if not username or not password:
            raise UpstreamRejected("credentials_missing", "an email and a password are both needed")
        answer = await self._call("InitiateAuth", {
            "AuthFlow": "USER_PASSWORD_AUTH",
            "ClientId": self._config.client_id,
            "AuthParameters": self._with_secret({"USERNAME": username, "PASSWORD": password}, username),
        })
        return await self._outcome(answer, username)

    async def answer(self, challenge: PasswordChallenge, answers: Mapping[str, Any]) -> PasswordOutcome:
        """Answer the stored challenge with what the page posted:
        ``new_password`` for NEW_PASSWORD_REQUIRED, ``code`` for the MFA codes,
        ``mfa_type`` for SELECT_MFA_TYPE, ``code`` for MFA_SETUP's first code."""
        name = challenge.name
        if name not in SUPPORTED_CHALLENGES:
            raise UpstreamRejected("challenge_unsupported", name)
        username = challenge.username
        responses: dict[str, Any] = {"USERNAME": username}
        session = challenge.session
        if name == "NEW_PASSWORD_REQUIRED":
            new_password = str(answers.get("new_password") or "")
            if not new_password:
                raise UpstreamRejected("new_password_missing", "a new password is needed")
            responses["NEW_PASSWORD"] = new_password
            required = tuple(challenge.public.get("required_attributes") or ())
            given = answers.get("attributes") if isinstance(answers.get("attributes"), Mapping) else {}
            missing = [attr for attr in required if not str(given.get(attr) or "").strip()]
            if missing:
                # The pool asks for these at first sign-in; say which, so a page can ask.
                raise UpstreamRejected("attributes_required", ", ".join(missing))
            for attr in required:
                responses[f"userAttributes.{attr}"] = str(given[attr]).strip()
        elif name in {"SOFTWARE_TOKEN_MFA", "SMS_MFA", "EMAIL_OTP"}:
            code = _code(answers)
            responses[{"SOFTWARE_TOKEN_MFA": "SOFTWARE_TOKEN_MFA_CODE", "SMS_MFA": "SMS_MFA_CODE", "EMAIL_OTP": "EMAIL_OTP_CODE"}[name]] = code
        elif name == "SELECT_MFA_TYPE":
            choice = str(answers.get("mfa_type") or "").strip().upper()
            allowed = tuple(challenge.public.get("mfa_types") or ())
            if choice not in allowed:
                raise UpstreamRejected("mfa_type_invalid", "choose one of the offered ways")
            responses["ANSWER"] = choice
        elif name == "MFA_SETUP":
            code = _code(answers)
            verified = await self._call("VerifySoftwareToken", {"Session": session, "UserCode": code, "FriendlyDeviceName": "Authenticator"})
            if str(verified.get("Status") or "") != "SUCCESS":
                raise UpstreamRejected("code_rejected", "")
            session = str(verified.get("Session") or session)
        answer = await self._call("RespondToAuthChallenge", {
            "ChallengeName": name,
            "ClientId": self._config.client_id,
            "Session": session,
            "ChallengeResponses": self._with_secret(responses, username),
        })
        return await self._outcome(answer, username)

    async def request_reset(self, username: str) -> None:
        """Ask Cognito to send a reset code. Answers the same, nothing, whether
        or not the account exists and whether or not Cognito sent the code: a
        refusal only a real account can get (its rate limit, a failed delivery,
        an invited account's state) would otherwise tell. Refusals are logged."""
        username = str(username or "").strip()
        if not username:
            raise UpstreamRejected("email_missing", "an email is needed")
        try:
            await self._idp.call("ForgotPassword", self._with_top_secret({"ClientId": self._config.client_id, "Username": username}, username))
        except CognitoError as exc:
            # A wrong client secret reads the same way here, hence the log.
            logger.warning("password reset not sent: %s: %s", exc.kind, exc.message)

    async def confirm_reset(self, username: str, code: str, new_password: str) -> None:
        username = str(username or "").strip()
        if not username or not new_password:
            raise UpstreamRejected("request_invalid", "an email, a code and a new password are needed")
        await self._call("ConfirmForgotPassword", self._with_top_secret({
            "ClientId": self._config.client_id,
            "Username": username,
            "ConfirmationCode": _code({"code": code}),
            "Password": new_password,
        }, username))

    async def _outcome(self, answer: Mapping[str, Any], username: str) -> PasswordOutcome:
        result = answer.get("AuthenticationResult")
        if isinstance(result, Mapping) and result.get("IdToken"):
            return PasswordOutcome(identity=await self._identity(str(result["IdToken"])))
        name = str(answer.get("ChallengeName") or "")
        session = str(answer.get("Session") or "")
        if not name or not session:
            raise UpstreamRejected("sign_in_failed", "Cognito answered neither tokens nor a challenge")
        if name not in SUPPORTED_CHALLENGES:
            raise UpstreamRejected("challenge_unsupported", name)
        params = answer.get("ChallengeParameters") if isinstance(answer.get("ChallengeParameters"), Mapping) else {}
        typed = username
        # Cognito's own user name (USER_ID_FOR_SRP) answers the challenge and keys
        # the secret hash; the person sees the email they typed.
        username = str(params.get("USER_ID_FOR_SRP") or username)
        public: dict[str, Any] = {}
        if name == "NEW_PASSWORD_REQUIRED":
            required = _required_attributes(params.get("requiredAttributes"))
            if required:
                public["required_attributes"] = required
        elif name == "SELECT_MFA_TYPE":
            public["mfa_types"] = _mfa_types(params.get("MFAS_CAN_CHOOSE"))
        elif name in {"SMS_MFA", "EMAIL_OTP"}:
            public["destination"] = str(params.get("CODE_DELIVERY_DESTINATION") or "")
        elif name == "MFA_SETUP":
            associated = await self._call("AssociateSoftwareToken", {"Session": session})
            secret = str(associated.get("SecretCode") or "")
            if not secret:
                raise UpstreamRejected("sign_in_failed", "Cognito gave no authenticator secret")
            session = str(associated.get("Session") or session)
            public["totp_secret"] = secret
            public["totp_uri"] = totp_uri(secret, account=typed, issuer=self._config.totp_issuer)
        return PasswordOutcome(challenge=PasswordChallenge(name=name, session=session, username=username, public=public))

    async def _identity(self, id_token: str) -> VerifiedIdentity:
        claims = await self._verifier.verify(id_token, audience=self._config.client_id, issuer=self._config.issuer)
        if str(claims.get("token_use") or "id") != "id":
            raise UpstreamRejected("token_invalid", "not an ID token")
        subject = str(claims.get("sub") or "").strip()
        if not subject:
            raise UpstreamRejected("subject_missing", "the ID token carries no subject")
        return VerifiedIdentity(
            provider=self._config.provider,
            subject=subject,
            email=str(claims.get("email") or "").strip(),
            email_verified=email_verified_claim(claims.get("email_verified")),
            name=str(claims.get("name") or claims.get("preferred_username") or claims.get("cognito:username") or "").strip(),
            claims=dict(claims),
        )


def _code(answers: Mapping[str, Any]) -> str:
    code = "".join(str(answers.get("code") or "").split())
    if not code or len(code) > 16 or not code.isalnum():
        raise UpstreamRejected("code_missing", "a code is needed")
    return code


def _required_attributes(value: Any) -> list[str]:
    """NEW_PASSWORD_REQUIRED's requiredAttributes: a JSON list of
    ``userAttributes.<name>``, given back as the bare names."""
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except ValueError:
            return []
    if not isinstance(value, (list, tuple)):
        return []
    names = [str(item).removeprefix("userAttributes.").strip() for item in value]
    return [name for name in names if name]


def _mfa_types(value: Any) -> list[str]:
    import json

    try:
        items = json.loads(value) if isinstance(value, str) else list(value or [])
    except (TypeError, ValueError):
        items = []
    return [str(item) for item in items if str(item) in {"SOFTWARE_TOKEN_MFA", "SMS_MFA", "EMAIL_OTP"}]


def totp_uri(secret: str, *, account: str, issuer: str = "") -> str:
    """The ``otpauth://`` address an authenticator app reads from a QR code."""
    from urllib.parse import quote, urlencode

    label = f"{issuer}:{account}" if issuer else account
    params = {"secret": secret}
    if issuer:
        params["issuer"] = issuer
    return f"otpauth://totp/{quote(label)}?{urlencode(params)}"


__all__ = [
    "SUPPORTED_CHALLENGES",
    "CognitoError",
    "CognitoIdp",
    "CognitoPasswordAuth",
    "CognitoPasswordConfig",
    "HttpCognitoIdp",
    "PasswordChallenge",
    "PasswordOutcome",
    "totp_uri",
]
