# SPDX-License-Identifier: MIT
"""A website's own sign-in page. The password, its challenges and the
reset run server-side against Cognito; social sign-in goes straight to one
listed provider. Cognito's challenge session and tokens never reach the
browser, every step is one-time and bound to the browser that started it."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from connection_hub.server_side_login.cognito_password import (
    CognitoError,
    CognitoPasswordAuth,
    CognitoPasswordConfig,
    totp_uri,
)
from connection_hub.server_side_login.cookies import StandardCookiePolicy
from connection_hub.server_side_login.flow import (
    BrowserSessionFlow,
    LoginAttemptRejected,
    LoginCompleted,
    LoginRejected,
    PasswordRejected,
    PasswordStep,
)
from connection_hub.server_side_login.memory import MemoryLoginAttemptStore, MemorySessionBackend
from connection_hub.server_side_login.oidc import OidcClientConfig, OidcCodeFlow
from connection_hub.server_side_login.protocols import UpstreamRejected

POOL = "eu-west-1_pool"
ISSUER = f"https://cognito-idp.eu-west-1.amazonaws.com/{POOL}"
DISCOVERY = {
    "issuer": ISSUER,
    "authorization_endpoint": "https://login.example.test/oauth2/authorize",
    "token_endpoint": "https://login.example.test/oauth2/token",
}


class FakeIdp:
    """Cognito's user-pool API as a script: each operation answers from a queue."""

    def __init__(self, script: dict[str, list]) -> None:
        self.script = {key: list(value) for key, value in script.items()}
        self.calls: list[tuple[str, dict]] = []

    async def call(self, operation, payload):
        self.calls.append((operation, dict(payload)))
        answers = self.script.get(operation) or []
        if not answers:
            raise AssertionError(f"unexpected Cognito call {operation}")
        answer = answers.pop(0)
        if isinstance(answer, CognitoError):
            raise answer
        return answer


class FakeVerifier:
    def __init__(self, claims=None) -> None:
        self.claims = claims or {"sub": "u-1", "token_use": "id", "email": "person@example.test", "email_verified": "true", "cognito:username": "person"}
        self.calls: list[tuple] = []

    async def verify(self, id_token, *, audience, issuer=""):
        self.calls.append((id_token, audience, issuer))
        if id_token == "bad":
            raise UpstreamRejected("token_invalid", "signature")
        return dict(self.claims)


TOKENS = {"AuthenticationResult": {"IdToken": "id-token", "AccessToken": "access", "RefreshToken": "refresh"}}


class Upstream:
    name = "cognito"

    async def begin(self, attempt):
        return "https://login.example.test/oauth2/authorize"

    async def complete(self, params, attempt):  # pragma: no cover - not used here
        raise UpstreamRejected("unused")

    def logout_url(self, *, post_logout_redirect=""):
        return ""


def _flow(script, *, secret="", verifier=None, clock=None, upstream=None):
    idp = FakeIdp(script)
    verifier = verifier or FakeVerifier()
    auth = CognitoPasswordAuth(
        CognitoPasswordConfig(region="eu-west-1", user_pool_id=POOL, client_id="cid", client_secret=secret, totp_issuer="AI PB"),
        verifier=verifier,
        idp=idp,
    )
    attempts = MemoryLoginAttemptStore()
    now = {"t": 1_800_000_000}
    flow = BrowserSessionFlow(
        backend=MemorySessionBackend(clock=lambda: float(now["t"])),
        attempts=attempts,
        upstream=upstream or Upstream(),
        cookies=StandardCookiePolicy(),
        password=auth,
        clock=lambda: float(now["t"]),
    )
    return flow, idp, verifier, attempts, now


async def _start(flow):
    step = await flow.begin_password("/sites/demo/home")
    assert isinstance(step, PasswordStep) and step.state and step.challenge == ""
    return step, step.attempt_cookie.value


async def test_a_password_sign_in_issues_the_platform_session_and_nothing_of_cognito():
    flow, idp, verifier, attempts, _ = _flow({"InitiateAuth": [TOKENS]})
    step, binding = await _start(flow)
    done = await flow.password_sign_in(step.state, "person@example.test", "correct horse", attempt_binding=binding)
    assert isinstance(done, LoginCompleted)
    assert done.identity.canonical_subject == "cognito:u-1"  # the same user as the redirect lane
    assert done.redirect_to == "/sites/demo/home"
    assert done.session_cookie.http_only and done.session_cookie.value == done.session.token
    assert "id-token" not in repr(done.session_cookie) and "access" not in done.session_cookie.value
    operation, payload = idp.calls[0]
    assert operation == "InitiateAuth" and payload["AuthFlow"] == "USER_PASSWORD_AUTH" and payload["ClientId"] == "cid"
    assert "SECRET_HASH" not in payload["AuthParameters"]
    assert verifier.calls == [("id-token", "cid", ISSUER)]
    # the attempt was one-time
    with pytest.raises(LoginAttemptRejected) as again:
        await flow.password_sign_in(step.state, "person@example.test", "correct horse", attempt_binding=binding)
    assert again.value.reason == "attempt_missing"


async def test_a_client_with_a_secret_sends_its_secret_hash():
    flow, idp, *_ = _flow({"InitiateAuth": [TOKENS]}, secret="s3cret")
    step, binding = await _start(flow)
    await flow.password_sign_in(step.state, "person@example.test", "pw", attempt_binding=binding)
    # Base64(HMAC-SHA256(client secret, user name + client id)), computed apart (openssl).
    assert idp.calls[0][1]["AuthParameters"]["SECRET_HASH"] == "umyynAoidsi6yenDH5J4fHr1OMle7Eo6jEhTzUZvorw="


async def test_a_client_with_a_secret_hashes_the_challenge_with_cognitos_user_name_and_the_reset_at_the_top_level():
    flow, idp, *_ = _flow({
        "InitiateAuth": [{"ChallengeName": "NEW_PASSWORD_REQUIRED", "Session": "s1", "ChallengeParameters": {"USER_ID_FOR_SRP": "uuid-1"}}],
        "RespondToAuthChallenge": [TOKENS],
        "ForgotPassword": [{}],
        "ConfirmForgotPassword": [{}],
    }, secret="s3cret")
    config = CognitoPasswordConfig(region="eu-west-1", user_pool_id=POOL, client_id="cid", client_secret="s3cret")
    step, binding = await _start(flow)
    step = await flow.password_sign_in(step.state, "person@example.test", "pw", attempt_binding=binding)
    await flow.password_answer(step.state, {"new_password": "a new long password"}, attempt_binding=binding)
    responses = idp.calls[1][1]["ChallengeResponses"]
    assert responses["USERNAME"] == "uuid-1" and responses["SECRET_HASH"] == config.secret_hash("uuid-1")
    await flow.request_password_reset("person@example.test")
    await flow.confirm_password_reset("person@example.test", "123456", "a new long password")
    for operation, payload in idp.calls[2:]:
        assert payload["SecretHash"] == "umyynAoidsi6yenDH5J4fHr1OMle7Eo6jEhTzUZvorw=", operation
        assert "SECRET_HASH" not in payload


async def test_a_client_without_a_secret_sends_no_hash_anywhere():
    flow, idp, *_ = _flow({"ForgotPassword": [{}], "ConfirmForgotPassword": [{}]})
    await flow.request_password_reset("person@example.test")
    await flow.confirm_password_reset("person@example.test", "123456", "a new long password")
    assert all("SecretHash" not in payload and "SECRET_HASH" not in payload for _op, payload in idp.calls)


async def test_another_browser_cannot_use_the_attempt():
    flow, idp, *_ = _flow({"InitiateAuth": [TOKENS]})
    step, _binding = await _start(flow)
    with pytest.raises(LoginAttemptRejected) as refused:
        await flow.password_sign_in(step.state, "person@example.test", "pw", attempt_binding="someone-else")
    assert refused.value.reason == "binding_mismatch"
    assert idp.calls == []  # the password never reached Cognito


@pytest.mark.parametrize("kind", ["NotAuthorizedException", "UserNotFoundException"])
async def test_a_wrong_password_and_an_unknown_email_read_the_same_and_may_try_again(kind):
    flow, *_ = _flow({"InitiateAuth": [CognitoError(kind, "Incorrect username or password."), TOKENS]})
    step, binding = await _start(flow)
    with pytest.raises(PasswordRejected) as wrong:
        await flow.password_sign_in(step.state, "person@example.test", "wrong", attempt_binding=binding)
    assert wrong.value.reason == "credentials_rejected" and wrong.value.detail == ""
    assert wrong.value.state and wrong.value.state != step.state
    done = await flow.password_sign_in(wrong.value.state, "person@example.test", "right", attempt_binding=binding)
    assert isinstance(done, LoginCompleted)


async def test_an_invited_person_sets_a_new_password_and_the_challenge_session_stays_on_the_server():
    flow, idp, _v, attempts, _ = _flow({
        "InitiateAuth": [{"ChallengeName": "NEW_PASSWORD_REQUIRED", "Session": "cognito-session-1",
                          "ChallengeParameters": {"USER_ID_FOR_SRP": "uuid-user"}}],
        "RespondToAuthChallenge": [TOKENS],
    })
    step, binding = await _start(flow)
    challenge = await flow.password_sign_in(step.state, "person@example.test", "temporary", attempt_binding=binding)
    assert isinstance(challenge, PasswordStep) and challenge.challenge == "NEW_PASSWORD_REQUIRED"
    assert "cognito-session-1" not in repr(challenge)
    assert challenge.state != step.state
    # posting the email and password again while a step is pending is refused, and the step stays answerable
    with pytest.raises(PasswordRejected) as pending:
        await flow.password_sign_in(challenge.state, "person@example.test", "temporary", attempt_binding=binding)
    assert pending.value.reason == "challenge_pending" and pending.value.state
    done = await flow.password_answer(pending.value.state, {"new_password": "a new long password"}, attempt_binding=binding)
    assert isinstance(done, LoginCompleted)
    operation, payload = idp.calls[-1]
    assert operation == "RespondToAuthChallenge"
    assert payload["Session"] == "cognito-session-1"
    assert payload["ChallengeResponses"] == {"USERNAME": "uuid-user", "NEW_PASSWORD": "a new long password"}
    stored = flow._backend.sessions[done.session.session_id]["metadata"]
    assert "challenge" not in stored and "cognito-session-1" not in repr(stored)
    assert stored["method"] == "password" and stored["upstream"] == "cognito"


async def test_a_totp_code_answers_the_mfa_challenge_and_a_wrong_code_may_be_retried():
    flow, idp, *_ = _flow({
        "InitiateAuth": [{"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "s1", "ChallengeParameters": {}}],
        "RespondToAuthChallenge": [CognitoError("CodeMismatchException", "Invalid code"), TOKENS],
    })
    step, binding = await _start(flow)
    mfa = await flow.password_sign_in(step.state, "person@example.test", "pw", attempt_binding=binding)
    assert mfa.challenge == "SOFTWARE_TOKEN_MFA"
    with pytest.raises(PasswordRejected) as wrong:
        await flow.password_answer(mfa.state, {"code": "000 000"}, attempt_binding=binding)
    assert wrong.value.reason == "code_rejected" and wrong.value.state
    done = await flow.password_answer(wrong.value.state, {"code": "123456"}, attempt_binding=binding)
    assert isinstance(done, LoginCompleted)
    assert idp.calls[-1][1]["ChallengeResponses"]["SOFTWARE_TOKEN_MFA_CODE"] == "123456"


async def test_an_expired_challenge_session_starts_the_sign_in_over():
    flow, *_ = _flow({
        "InitiateAuth": [{"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "s1", "ChallengeParameters": {}}],
        "RespondToAuthChallenge": [CognitoError("NotAuthorizedException", "Invalid session for the user, session is expired.")],
    })
    step, binding = await _start(flow)
    mfa = await flow.password_sign_in(step.state, "person@example.test", "pw", attempt_binding=binding)
    with pytest.raises(PasswordRejected) as expired:
        await flow.password_answer(mfa.state, {"code": "123456"}, attempt_binding=binding)
    assert expired.value.reason == "credentials_rejected" and expired.value.state == ""


async def test_enrolling_an_authenticator_shows_its_secret_then_verifies_the_first_code():
    flow, idp, *_ = _flow({
        "InitiateAuth": [{"ChallengeName": "MFA_SETUP", "Session": "s1", "ChallengeParameters": {"MFAS_CAN_SETUP": "[\"SOFTWARE_TOKEN_MFA\"]"}}],
        "AssociateSoftwareToken": [{"SecretCode": "JBSWY3DPEHPK3PXP", "Session": "s2"}],
        "VerifySoftwareToken": [{"Status": "SUCCESS", "Session": "s3"}],
        "RespondToAuthChallenge": [TOKENS],
    })
    step, binding = await _start(flow)
    setup = await flow.password_sign_in(step.state, "person@example.test", "pw", attempt_binding=binding)
    assert setup.challenge == "MFA_SETUP"
    assert setup.public["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert setup.public["totp_uri"].startswith("otpauth://totp/AI%20PB%3Aperson%40example.test?secret=JBSWY3DPEHPK3PXP")
    assert "s2" not in repr(setup)
    done = await flow.password_answer(setup.state, {"code": "654321"}, attempt_binding=binding)
    assert isinstance(done, LoginCompleted)
    assert idp.calls[2] == ("VerifySoftwareToken", {"Session": "s2", "UserCode": "654321", "FriendlyDeviceName": "Authenticator"})
    assert idp.calls[3][1]["Session"] == "s3" and idp.calls[3][1]["ChallengeName"] == "MFA_SETUP"


async def test_choosing_an_mfa_way_only_accepts_an_offered_one():
    flow, idp, *_ = _flow({
        "InitiateAuth": [{"ChallengeName": "SELECT_MFA_TYPE", "Session": "s1", "ChallengeParameters": {"MFAS_CAN_CHOOSE": "[\"SOFTWARE_TOKEN_MFA\",\"SMS_MFA\"]"}}],
        "RespondToAuthChallenge": [{"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "s2", "ChallengeParameters": {}}],
    })
    step, binding = await _start(flow)
    select = await flow.password_sign_in(step.state, "person@example.test", "pw", attempt_binding=binding)
    assert select.public == {"mfa_types": ["SOFTWARE_TOKEN_MFA", "SMS_MFA"]}
    with pytest.raises(PasswordRejected) as wrong:
        await flow.password_answer(select.state, {"mfa_type": "EMAIL_OTP"}, attempt_binding=binding)
    assert wrong.value.reason == "mfa_type_invalid"
    following = await flow.password_answer(wrong.value.state, {"mfa_type": "software_token_mfa"}, attempt_binding=binding)
    assert following.challenge == "SOFTWARE_TOKEN_MFA"


async def test_an_unsupported_challenge_is_refused_plainly():
    flow, *_ = _flow({"InitiateAuth": [{"ChallengeName": "CUSTOM_CHALLENGE", "Session": "s1"}]})
    step, binding = await _start(flow)
    with pytest.raises(PasswordRejected) as refused:
        await flow.password_sign_in(step.state, "person@example.test", "pw", attempt_binding=binding)
    assert refused.value.reason == "challenge_unsupported"


async def test_an_access_token_is_never_taken_for_an_id_token():
    flow, *_ = _flow({"InitiateAuth": [TOKENS]}, verifier=FakeVerifier({"sub": "u-1", "token_use": "access"}))
    step, binding = await _start(flow)
    with pytest.raises(PasswordRejected) as refused:
        await flow.password_sign_in(step.state, "person@example.test", "pw", attempt_binding=binding)
    assert refused.value.reason == "token_invalid"


async def test_without_a_password_flow_the_deployment_keeps_the_providers_page():
    flow = BrowserSessionFlow(backend=MemorySessionBackend(), attempts=MemoryLoginAttemptStore(), upstream=Upstream(), cookies=StandardCookiePolicy())
    assert not flow.password_enabled
    with pytest.raises(LoginRejected) as off:
        await flow.begin_password("/")
    assert off.value.reason == "password_sign_in_off"


async def test_a_redirect_attempt_cannot_be_used_as_a_password_attempt():
    flow, idp, *_ = _flow({"InitiateAuth": [TOKENS]})
    redirect = await flow.begin_login("/")
    with pytest.raises(LoginAttemptRejected):
        await flow.password_sign_in(redirect.attempt.state, "person@example.test", "pw", attempt_binding=redirect.attempt.binding)
    assert idp.calls == []


async def test_a_reset_reads_the_same_for_an_unknown_email_and_confirms_with_the_code():
    auth = CognitoPasswordAuth(
        CognitoPasswordConfig(region="eu-west-1", user_pool_id=POOL, client_id="cid"),
        verifier=FakeVerifier(),
        idp=FakeIdp({
            "ForgotPassword": [CognitoError("UserNotFoundException", "no such user"),
                               {"CodeDeliveryDetails": {"DeliveryMedium": "EMAIL", "Destination": "p***@e***"}},
                               CognitoError("LimitExceededException", "Attempt limit exceeded"),
                               CognitoError("CodeDeliveryFailureException", "could not send")],
            "ConfirmForgotPassword": [{}, CognitoError("ExpiredCodeException", "expired")],
        }),
    )
    # Unknown, sent, the account's own rate limit, a failed delivery: all the same nothing.
    answers = [await auth.request_reset(email) for email in ("nobody@example.test",) + ("person@example.test",) * 3]
    assert answers == [None, None, None, None]
    await auth.confirm_reset("person@example.test", "123 456", "a new long password")
    with pytest.raises(UpstreamRejected) as expired:
        await auth.confirm_reset("person@example.test", "123456", "a new long password")
    assert expired.value.reason == "code_expired"


async def test_a_password_policy_message_is_shown_but_no_other_cognito_detail():
    auth = CognitoPasswordAuth(
        CognitoPasswordConfig(region="eu-west-1", user_pool_id=POOL, client_id="cid"),
        verifier=FakeVerifier(),
        idp=FakeIdp({"ConfirmForgotPassword": [CognitoError("InvalidPasswordException", "Password must have symbol characters")],
                     "InitiateAuth": [CognitoError("InternalErrorException", "stack trace here")]}),
    )
    with pytest.raises(UpstreamRejected) as policy:
        await auth.confirm_reset("person@example.test", "123456", "short")
    assert policy.value.reason == "password_policy" and "symbol" in policy.value.detail
    with pytest.raises(UpstreamRejected) as other:
        await auth.sign_in("person@example.test", "pw")
    assert other.value.reason == "sign_in_failed" and other.value.detail == ""


# ---- social sign-in straight to one listed provider ---------------------------

def _oidc(identity_providers=("Google", "LinkedIn"), extra=None):
    async def discover(issuer):
        return dict(DISCOVERY)

    config = OidcClientConfig.cognito(
        issuer=ISSUER, client_id="cid", redirect_uri="https://app.example.test/api/platform/session/callback",
        hosted_ui_domain="https://login.example.test", identity_providers=identity_providers,
        extra_authorize_params=extra,
    )
    return OidcCodeFlow(config, verifier=FakeVerifier(), discover=discover)


async def test_a_listed_provider_goes_straight_to_that_provider():
    upstream = _oidc(extra={"prompt": "select_account"})
    flow = BrowserSessionFlow(backend=MemorySessionBackend(), attempts=MemoryLoginAttemptStore(), upstream=upstream, cookies=StandardCookiePolicy())
    redirect = await flow.begin_login("/", identity_provider="LinkedIn")
    query = parse_qs(urlsplit(redirect.redirect_url).query)
    assert query["identity_provider"] == ["LinkedIn"]
    assert query["prompt"] == ["select_account"], "the provider is asked to let the person choose the account"
    assert query["code_challenge_method"] == ["S256"] and query["state"] == [redirect.attempt.state]
    plain = parse_qs(urlsplit((await flow.begin_login("/")).redirect_url).query)
    assert "identity_provider" not in plain and plain["prompt"] == ["select_account"]


async def test_an_unlisted_provider_is_refused_before_anything_is_stored():
    upstream = _oidc()
    attempts = MemoryLoginAttemptStore()
    flow = BrowserSessionFlow(backend=MemorySessionBackend(), attempts=attempts, upstream=upstream, cookies=StandardCookiePolicy())
    for name in ("Facebook", "google", "Google&prompt=none"):
        with pytest.raises(LoginRejected) as refused:
            await flow.begin_login("/", identity_provider=name)
        assert refused.value.reason == "identity_provider_unknown"
    assert flow.allows_identity_provider("Google") and not flow.allows_identity_provider("")


def test_the_provider_cannot_be_fixed_in_the_extra_parameters():
    with pytest.raises(ValueError):
        OidcClientConfig.cognito(issuer=ISSUER, client_id="cid", redirect_uri="https://app.example.test/cb",
                                 extra_authorize_params={"identity_provider": "Google"})


def test_the_totp_address_names_the_issuer_and_the_account():
    assert totp_uri("ABC", account="p@example.test", issuer="AI PB") == "otpauth://totp/AI%20PB%3Ap%40example.test?secret=ABC&issuer=AI+PB"
    assert totp_uri("ABC", account="p@example.test") == "otpauth://totp/p%40example.test?secret=ABC"


async def test_the_flow_offers_the_reset_and_names_its_providers():
    flow, idp, *_ = _flow({"ForgotPassword": [CognitoError("UserNotFoundException", "")], "ConfirmForgotPassword": [CognitoError("CodeMismatchException", "")]},
                          upstream=_oidc(identity_providers=("Google",)))
    assert await flow.request_password_reset("nobody@example.test") is None
    with pytest.raises(PasswordRejected) as wrong:
        await flow.confirm_password_reset("person@example.test", "111111", "a new long password")
    assert wrong.value.reason == "code_rejected"
    assert flow.identity_providers == ("Google",)


async def test_a_first_sign_in_that_needs_profile_details_says_which():
    flow, idp, *_ = _flow({
        "InitiateAuth": [{"ChallengeName": "NEW_PASSWORD_REQUIRED", "Session": "s1",
                          "ChallengeParameters": {"requiredAttributes": '["userAttributes.name"]'}}],
        "RespondToAuthChallenge": [TOKENS],
    })
    step, binding = await _start(flow)
    step = await flow.password_sign_in(step.state, "person@example.test", "temp", attempt_binding=binding)
    assert step.public["required_attributes"] == ["name"]
    with pytest.raises(PasswordRejected) as missing:
        await flow.password_answer(step.state, {"new_password": "a new long password"}, attempt_binding=binding)
    assert missing.value.reason == "attributes_required" and missing.value.detail == "name"
    await flow.password_answer(missing.value.state, {"new_password": "a new long password", "attributes": {"name": "Ann"}},
                               attempt_binding=binding)
    responses = idp.calls[-1][1]["ChallengeResponses"]
    assert responses["userAttributes.name"] == "Ann" and responses["NEW_PASSWORD"] == "a new long password"
