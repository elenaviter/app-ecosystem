from __future__ import annotations

import asyncio
import inspect
import json
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from no_limits import NoLimits

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import (
    load_dynamic_module_for_path,
)


DESCRIPTION = "https://hub.example.test/oauth/client-metadata"


def _entrypoint_module():
    bundle_root = Path(__file__).resolve().parents[1]
    _name, module = load_dynamic_module_for_path(bundle_root / "entrypoint.py")
    return module


def _surface_module():
    bundle_root = Path(__file__).resolve().parents[1]
    _name, module = load_dynamic_module_for_path(
        bundle_root / "surfaces" / "remote_mcp.py"
    )
    return module


class _Connector:
    def __init__(self, revision: int = 1) -> None:
        self.revision = revision
        self.connector_id = "mcp_0123456789abcdef01234567"
        self.label = "Paid search"
        self.endpoint = "https://search.example.test/mcp"
        self.address_missing = False

    def to_public_dict(self):
        return {
            "connector_id": "mcp_0123456789abcdef01234567",
            "revision": self.revision,
            "credential_present": True,
        }


class _Service:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def list(self, **kwargs):
        self.calls.append({"method": "list", **kwargs})
        return [_Connector()]

    async def create(self, **kwargs):
        self.calls.append({"method": "create", **kwargs})
        return _Connector()

    async def refresh(self, **kwargs):
        self.calls.append({"method": "refresh", **kwargs})
        return _Connector(revision=kwargs["expected_revision"] + 1)


class _OAuthService:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def start(self, **kwargs):
        self.calls.append({"method": "start", **kwargs})
        return {
            "authorize_url": "https://auth.example.test/authorize?state=opaque",
            "state_id": "state-digest",
            "expires_at": 1_788_200_900,
        }

    async def complete(self, **kwargs):
        self.calls.append({"method": "complete", **kwargs})
        return {
            "connector": _Connector(),
            "return_hint": "https://hub.example.test/settings",
        }

    def client_metadata(self, **kwargs):
        self.calls.append({"method": "client_metadata", **kwargs})
        return {
            "client_name": "KDCube Connection Hub",
            "redirect_uris": [kwargs["callback_url"]],
            "token_endpoint_auth_method": "none",
        }


@pytest.fixture()
def entrypoint(monkeypatch):
    module = _entrypoint_module()
    service = _Service()
    monkeypatch.setattr(module, "_remote_mcp_service", lambda *_args: service)
    limits = NoLimits()
    monkeypatch.setattr(module, "_outside_limits", lambda _: limits)
    oauth_service = _OAuthService()
    monkeypatch.setattr(
        module, "_remote_mcp_oauth_service", lambda *_args: oauth_service
    )
    monkeypatch.setattr(
        module,
        "_remote_mcp_oauth_callback_url",
        lambda *_args: "https://hub.example.test/oauth/callback",
    )
    monkeypatch.setattr(
        module,
        "_remote_mcp_oauth_client_metadata_url",
        lambda *_args: DESCRIPTION,
    )
    monkeypatch.setattr(
        module, "_platform_user_id", lambda *_args, **_kwargs: "user-1"
    )
    async def starter_returned(*_args):
        return None

    async def secret(_entrypoint):
        return "made-up-secret-of-this-server"

    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_state_secret", secret)
    real_starter_check = module._require_remote_mcp_starter
    monkeypatch.setattr(module, "_require_remote_mcp_starter", starter_returned)
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    return SimpleNamespace(
        module=module,
        instance=instance,
        service=service,
        oauth_service=oauth_service,
        limits=limits,
        real_starter_check=real_starter_check,
    )


NEW = {"label": "Paid search", "endpoint": "https://search.example.test/mcp"}
KNOWN = {"connector_id": "mcp_0123456789abcdef01234567", "expected_revision": 1}


async def _begun_for_real(entrypoint, monkeypatch, tmp_path):
    """A sign-in begun with the real service and the real kept state; only the outside service is made up."""
    from connection_hub.remote_mcp import RemoteMCPEndpointPolicy
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.oauth import KDCubeRemoteMCPOAuthService
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.tests.test_oauth import (
        _ConnectorService, _OAuthHttpClient, _Secrets, _public_resolver,
    )

    module = entrypoint.module
    kept = _Secrets()
    sdk = KDCubeRemoteMCPOAuthService(
        connector_service=_ConnectorService(),
        state_store=module.BundleStorageRemoteMCPOAuthStateStore(tmp_path, secret_store=kept),
        endpoint_policy=RemoteMCPEndpointPolicy(resolver=_public_resolver),
        connections={},
    )
    outside = _OAuthHttpClient()
    monkeypatch.setattr(sdk, "_http_client", lambda: outside)
    monkeypatch.setattr(module, "_remote_mcp_oauth_service", lambda *_args, **_kwargs: sdk)
    monkeypatch.setattr(module, "_storage_root_or_error", lambda _: tmp_path)
    monkeypatch.setattr(module, "_returning_person", lambda *_args: "user-1")
    monkeypatch.setattr(module, "KDCubeRemoteMCPSecretStore", lambda **_kwargs: kept)
    monkeypatch.setattr(module, "_require_remote_mcp_starter", entrypoint.real_starter_check)

    hub = module.ConnectionHubEntrypoint
    request = SimpleNamespace(headers={}, base_url="https://hub.example.test/")
    started = await hub.remote_mcp_connector_start_oauth(
        entrypoint.instance,
        data={"label": "Fixture", "endpoint": "https://mcp.example.test/mcp"},
        request=request,
    )
    assert started["ok"], started
    state = parse_qs(urlsplit(started["authorize_url"]).query)["state"][0]
    return SimpleNamespace(hub=hub, request=request, started=started, state=state, kept=kept, outside=outside, sdk=sdk)


@pytest.mark.asyncio
async def test_real_oauth_start_and_cancel_report_the_same_attempt(entrypoint, monkeypatch, tmp_path):
    real = await _begun_for_real(entrypoint, monkeypatch, tmp_path)
    hub, request, started, state = real.hub, real.request, real.started, real.state
    kept, outside = real.kept, real.outside
    outcome = await hub.remote_mcp_oauth_callback(entrypoint.instance, request=request, state=state, error="access_denied")
    expected = {"type": "remote_mcp.connector.not_connected", "reason": "cancelled", "state_id": started["state_id"]}
    assert f".postMessage({json.dumps(expected)})" in outcome.body.decode()
    repeated = await hub.remote_mcp_oauth_callback(entrypoint.instance, request=request, state=state, error="access_denied")
    assert "BroadcastChannel" not in repeated.body.decode()
    assert not kept.values and not any(call["url"].endswith("/token") for call in outside.calls)

@pytest.mark.asyncio
async def test_of_two_returns_at_once_the_late_one_says_nothing_to_the_board(entrypoint, monkeypatch, tmp_path):
    real = await _begun_for_real(entrypoint, monkeypatch, tmp_path)
    checked, both_checked, late_is_done, exchanging = [], asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def starter(*args):
        known = await entrypoint.real_starter_check(*args)
        checked.append(known)
        if len(checked) == 2:
            both_checked.set()
        await both_checked.wait()   # both are seen as the starter's before either claims the attempt
        return known

    async def exchange(**kwargs):
        exchanging.set()
        await late_is_done.wait()
        raise entrypoint.module.RemoteMCPOAuthFlowError("oauth_token_exchange_failed")

    monkeypatch.setattr(entrypoint.module, "_require_remote_mcp_starter", starter)
    monkeypatch.setattr(real.sdk, "_exchange_code", exchange)
    returns = [asyncio.create_task(real.hub.remote_mcp_oauth_callback(
        entrypoint.instance, request=real.request, state=real.state, code="fake-code",
        iss="https://mcp.example.test")) for _ in range(2)]
    done, waiting = await asyncio.wait(returns, timeout=10, return_when=asyncio.FIRST_COMPLETED)
    await asyncio.wait_for(exchanging.wait(), 10)
    assert checked == [True, True] and len(done) == len(waiting) == 1
    late = done.pop().result().body.decode()
    assert "This sign-in is over." in late and "BroadcastChannel" not in late
    late_is_done.set()
    first = (await waiting.pop()).body.decode()
    told = {"type": "remote_mcp.connector.not_connected", "reason": "failed", "state_id": real.started["state_id"]}
    assert f".postMessage({json.dumps(told)})" in first



@pytest.mark.asyncio
@pytest.mark.parametrize("operation, asked", [
    ("remote_mcp_connector_create", NEW), ("remote_mcp_connector_start_oauth", NEW), ("remote_mcp_connector_start_oauth", KNOWN),
    ("remote_mcp_connector_refresh", KNOWN), ("remote_mcp_connector_update_credential", {**KNOWN, "credential_value": "k"})])
async def test_each_way_to_an_outside_service_counts_as_a_try_and_says_when_to_come_back(entrypoint, operation, asked):
    entrypoint.limits.refusal = entrypoint.module.LimitReached("outside_service_tries_reached", "Try again in 12 minutes.", retry_after=700)
    said = await getattr(entrypoint.module.ConnectionHubEntrypoint, operation)(entrypoint.instance, data=asked)
    assert said == {"ok": False, "error": "outside_service_tries_reached", "message": "Try again in 12 minutes.", "status": 429,
                    "retry_after": 700}
    assert entrypoint.limits.tries == ["user-1"]
    assert not entrypoint.oauth_service.calls and not entrypoint.service.calls, "nobody outside was asked"


@pytest.mark.asyncio
async def test_a_new_sign_in_needs_room_and_one_that_is_there_does_not(entrypoint, monkeypatch):
    entrypoint.limits.full = entrypoint.module.LimitReached("outside_services_reached", "You have added 20 services.")
    start = entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth
    said = await start(entrypoint.instance, data=NEW)
    assert (said["error"], said["message"]) == ("outside_services_reached", "You have added 20 services.") and not entrypoint.oauth_service.calls

    async def get(**_):
        return _Connector()
    monkeypatch.setattr(entrypoint.service, "get", get, raising=False)
    said = await start(entrypoint.instance, data=KNOWN)
    assert said.get("error") != "outside_services_reached" and entrypoint.limits.looks == 1


@pytest.mark.asyncio
async def test_an_agent_that_agrees_in_its_persons_place_uses_up_no_try(entrypoint, monkeypatch):
    monkeypatch.setattr(entrypoint.module, "_protected_lifecycle_actor", lambda _: "integration:agent")
    said = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        entrypoint.instance, data={**NEW, "agreed_sign_in": {}})
    assert said["error"] == "oauth_sign_in_agreement_requires_person" and not entrypoint.limits.tries


@pytest.mark.asyncio
async def test_connector_create_is_owner_scoped_and_never_returns_secret(entrypoint):
    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_create(
        entrypoint.instance,
        data={
            "label": "Paid search",
            "endpoint": "https://mcp.example.test/mcp",
            "credential_mode": "bearer",
            "credential_value": "upstream-secret",
        },
    )

    assert response == {
        "ok": True,
        "connector": {
            "connector_id": "mcp_0123456789abcdef01234567",
            "revision": 1,
            "credential_present": True,
            "endpoint": "https://search.example.test/mcp",
            "service": "https://search.example.test/mcp",
            "address_missing": False,
        },
    }
    assert "upstream-secret" not in repr(response)
    assert entrypoint.service.calls == [
        {"method": "list", "owner_subject": "user-1"},   # no two connections to one server with one name
        {
            "method": "create",
            "owner_subject": "user-1",
            "label": "Paid search",
            "endpoint": "https://mcp.example.test/mcp",
            "credential_mode": "bearer",
            "credential_header": "",
            "credential_value": "upstream-secret",
        }
    ]


@pytest.mark.asyncio
async def test_refresh_forwards_revision_precondition(entrypoint):
    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_refresh(
        entrypoint.instance,
        data={
            "connector_id": "mcp_0123456789abcdef01234567",
            "expected_revision": 7,
        },
    )

    assert response["connector"]["revision"] == 8
    assert entrypoint.service.calls == [
        {
            "method": "refresh",
            "owner_subject": "user-1",
            "connector_id": "mcp_0123456789abcdef01234567",
            "expected_revision": 7,
        }
    ]


@pytest.mark.asyncio
async def test_description_is_owner_only_and_does_not_begin_oauth(entrypoint, monkeypatch):
    module = entrypoint.module
    owners = []
    provider = {
        "gets_access": "https://mcp.example.test",
        "sign_in_origins": ["https://auth.example.test", "https://mcp.example.test"],
        "sign_in_host": "auth.example.test",
        "secret_hosts": ["auth.example.test"],
    }

    async def described(owner):
        owners.append(owner)

    async def describe(endpoint):
        assert endpoint == NEW["endpoint"]
        return provider

    async def own_callback(*_args, **_kwargs):
        return "https://hub.example.test/connect/callback"

    monkeypatch.setattr(entrypoint.limits, "described", described, raising=False)
    monkeypatch.setattr(entrypoint.oauth_service, "describe", describe, raising=False)
    monkeypatch.setattr(module, "_own_app_callback_url", own_callback)
    monkeypatch.setattr(module, "_protected_lifecycle_actor", lambda _: "user-1")
    monkeypatch.setattr(module, "_browser_session", lambda _: False)
    start = module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth
    asked = {**NEW, "describe_only": True}
    assert (await start(entrypoint.instance, data=asked))["error"] == "oauth_description_requires_person"
    assert not owners
    monkeypatch.setattr(module, "_browser_session", lambda _: True)
    assert await start(entrypoint.instance, data=asked) == {
        "ok": True,
        "details": {**provider, "oauth_callback_url": "https://hub.example.test/connect/callback"},
    }
    assert owners == ["user-1"]
    assert not entrypoint.limits.tries and not entrypoint.limits.looks
    assert not entrypoint.oauth_service.calls and not entrypoint.service.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(("asked", "reason"), [
    ({"connector_id": KNOWN["connector_id"]}, "oauth_description_requires_new_address"),
    ({"endpoint": "https://search.example.test/mcp?token=fake-key"}, "oauth_description_requires_public_address"),
    ({"endpoint": "https://a1b2c3d4e5f6.example.test/mcp"}, "oauth_description_requires_public_address"),
])
async def test_description_refuses_saved_and_key_bearing_addresses_before_opening_them(
    entrypoint, monkeypatch, caplog, asked, reason,
):
    caplog.set_level("DEBUG")
    from contextlib import asynccontextmanager

    from connection_hub.remote_mcp import RemoteMCPConnectorService

    module = entrypoint.module
    store = RemoteMCPConnectorService.__new__(RemoteMCPConnectorService)
    saved = SimpleNamespace(
        connector_id=KNOWN["connector_id"], owner_subject="user-1",
        revision=KNOWN["expected_revision"], endpoint_ref="",
        endpoint="https://search.example.test/mcp?token=fake-key",
    )
    old_endpoint = saved.endpoint
    kept_secrets = {}
    seen = []

    async def current(**_kwargs):
        seen.append("record")
        return saved

    @asynccontextmanager
    async def lock(**_kwargs):
        yield

    async def commit(**_kwargs):
        kept_secrets["address"] = saved.endpoint
        saved.endpoint_ref = "moved"

    async def described(owner):
        seen.append(("description budget", owner))

    async def unexpected(*_args, **_kwargs):
        pytest.fail("A refused description cannot read the callback app or contact the service")

    monkeypatch.setattr(store, "_current", current)
    monkeypatch.setattr(store, "_critical_section", lock)
    monkeypatch.setattr(store, "_commit", commit)
    monkeypatch.setattr(module, "_remote_mcp_service", lambda _: store)
    monkeypatch.setattr(entrypoint.limits, "described", described, raising=False)
    monkeypatch.setattr(entrypoint.oauth_service, "describe", unexpected, raising=False)
    monkeypatch.setattr(module, "_own_app_callback_url", unexpected)
    monkeypatch.setattr(module, "_protected_lifecycle_actor", lambda _: "user-1")
    monkeypatch.setattr(module, "_browser_session", lambda _: True)
    response = await entrypoint.instance.remote_mcp_connector_start_oauth(
        data={**NEW, "describe_only": True, **asked},
    )

    assert response == {"ok": False, "error": reason, "status": 400}
    assert saved.endpoint == old_endpoint and saved.endpoint_ref == ""
    assert saved.revision == KNOWN["expected_revision"] and not kept_secrets
    assert not seen and not entrypoint.limits.tries and not entrypoint.oauth_service.calls
    assert "example.test" not in caplog.text and "fake-key" not in caplog.text and "a1b2c3d4e5f6" not in caplog.text


@pytest.mark.asyncio
async def test_oauth_start_is_owner_scoped_and_returns_only_authorization_coordinates(
    entrypoint,
):
    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        entrypoint.instance,
        data={
            "label": "OAuth records",
            "endpoint": "https://mcp.example.test/mcp",
            "return_hint": "https://hub.example.test/settings",
        },
        request=SimpleNamespace(),
    )

    assert response == {
        "ok": True,
        "authorize_url": "https://auth.example.test/authorize?state=opaque",
        "state_id": "state-digest",
        "expires_at": 1_788_200_900,
    }
    assert entrypoint.oauth_service.calls == [
        {
            "method": "start",
            "owner_subject": "user-1",
            "label": "OAuth records",
            "endpoint": "https://mcp.example.test/mcp",
            "callback_url": "https://hub.example.test/oauth/callback",
            "client_metadata_url": "",
            "return_hint": "https://hub.example.test/settings",
            "connector_id": "",
            "expected_revision": 0,
            "oauth_client_mode": "",
            "oauth_client": None,
        }
    ]


@pytest.mark.asyncio
async def test_oauth_start_forwards_provisioned_client_without_returning_secret(
    entrypoint,
):
    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        entrypoint.instance,
        data={
            "label": "Provider console records",
            "endpoint": "https://mcp.example.test/mcp",
            "oauth_client_mode": "provisioned",
            "oauth_client": {
                "client_id": "provider-client",
                "client_secret": "provider-secret",
                "token_endpoint_auth_method": "client_secret_basic",
            },
        },
        request=SimpleNamespace(),
    )

    assert response["ok"] is True
    assert "provider-secret" not in repr(response)
    assert entrypoint.oauth_service.calls[-1] == {
        "method": "start",
        "owner_subject": "user-1",
        "label": "Provider console records",
        "endpoint": "https://mcp.example.test/mcp",
        "callback_url": "https://hub.example.test/oauth/callback",
        "client_metadata_url": "",
        "return_hint": "",
        "connector_id": "",
        "expected_revision": 0,
        "oauth_client_mode": "provisioned",
        "oauth_client": {
            "client_id": "provider-client",
            "client_secret": "provider-secret",
            "token_endpoint_auth_method": "client_secret_basic",
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("registers", ["yes", "refuses", "nonsense", "not offered"])
@pytest.mark.parametrize("reads_descriptions", [True, False, None])
async def test_we_register_and_where_that_is_refused_our_description_goes(entrypoint, monkeypatch, reads_descriptions, registers):
    """The platform's own sign-in against services that offer one way, both or none; one press each time."""
    import httpx2
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.oauth import KDCubeRemoteMCPOAuthService

    service, registered = "https://notes.example.test", []

    def answer(request):
        path = request.url.path
        if path == "/mcp":
            return httpx2.Response(401, headers={"WWW-Authenticate":
                f'Bearer resource_metadata="{service}/.well-known/oauth-protected-resource/mcp"'})
        if path == "/.well-known/oauth-protected-resource/mcp":
            return httpx2.Response(200, json={"resource": f"{service}/mcp", "authorization_servers": [service]})
        if path == "/.well-known/oauth-authorization-server":
            return httpx2.Response(200, json={
                "issuer": service, "authorization_endpoint": f"{service}/authorize", "token_endpoint": f"{service}/token",
                **({"registration_endpoint": f"{service}/register"} if registers != "not offered" else {}),
                "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
                **({} if reads_descriptions is None else {"client_id_metadata_document_supported": reads_descriptions})})
        if path == "/register" and registers == "refuses":
            return httpx2.Response(403, json={"error": "access_denied"})
        if path == "/register" and registers == "nonsense":
            return httpx2.Response(200, text="<html>Welcome</html>")
        if path == "/register" and registers == "yes":
            registered.append(json.loads(request.content))
            return httpx2.Response(201, json={**registered[-1], "client_id": "given-by-the-service"})
        return httpx2.Response(404)

    class Allowed:
        async def validate(self, address):
            return address

    class States:
        async def purge_expired(self):
            return None

        async def create(self, *, owner_subject, transaction, ttl_seconds):
            return SimpleNamespace(state="opaque", state_digest="digest", expires_at=1)

    real = KDCubeRemoteMCPOAuthService(
        connector_service=entrypoint.service, state_store=States(), endpoint_policy=Allowed(), connections={})
    monkeypatch.setattr(real, "_http_client", lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(answer)))
    monkeypatch.setattr(entrypoint.module, "_remote_mcp_oauth_service", lambda *_args: real)

    started = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        entrypoint.instance, data={"label": "Notes", "endpoint": f"{service}/mcp"}, request=SimpleNamespace())

    if registers != "yes" and not reads_descriptions:
        assert not started["ok"] and started["error"].startswith("oauth_dynamic_client_registration_")
        return
    assert started["ok"], started
    assert [one["redirect_uris"] for one in registered] == [["https://hub.example.test/oauth/callback"]] * (registers == "yes")
    assert parse_qs(urlsplit(started["authorize_url"]).query)["client_id"] == [
        "given-by-the-service" if registers == "yes" else DESCRIPTION]


@pytest.mark.asyncio
async def test_a_service_that_refuses_to_register_is_signed_in_to_and_renewed_by_our_description(entrypoint, monkeypatch):
    """The whole way, by the platform's own code: the page, the code for a sign-in, and that sign-in renewed once."""
    import base64
    import hashlib
    import time
    import httpx2
    from connection_hub.remote_mcp.models import RemoteMCPOAuthCredential
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.host import KDCubeRemoteMCPTransport
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.oauth import KDCubeRemoteMCPOAuthService

    service, said, kept, made = "https://notes.example.test", {}, {}, []

    def answer(request):
        path = request.url.path
        if path == "/mcp":
            return httpx2.Response(401, headers={"WWW-Authenticate":
                f'Bearer resource_metadata="{service}/.well-known/oauth-protected-resource/mcp"'})
        if path == "/.well-known/oauth-protected-resource/mcp":
            return httpx2.Response(200, json={"resource": f"{service}/mcp", "authorization_servers": [service]})
        if path == "/.well-known/oauth-authorization-server":
            return httpx2.Response(200, json={
                "issuer": service, "authorization_endpoint": f"{service}/authorize", "token_endpoint": f"{service}/token",
                "registration_endpoint": f"{service}/register", "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
                "client_id_metadata_document_supported": True})
        if path == "/token":
            asked = {name: values[0] for name, values in parse_qs(request.content.decode()).items()}
            made.append(asked)
            if asked.get("client_id") != DESCRIPTION or "client_secret" in asked or "authorization" in request.headers:
                return httpx2.Response(401, json={"error": "invalid_client"})
            if asked["grant_type"] == "authorization_code":
                proof = base64.urlsafe_b64encode(hashlib.sha256(asked["code_verifier"].encode()).digest()).rstrip(b"=").decode()
                good = asked["code"] == "one-code" and asked["redirect_uri"] == said["redirect_uri"] and proof == said["code_challenge"]
            else:
                good = asked["refresh_token"] == "renew-1"
            if not good:
                return httpx2.Response(400, json={"error": "invalid_grant"})
            return httpx2.Response(200, json={"access_token": f"access-{len(made)}", "refresh_token": f"renew-{len(made)}",
                                              "token_type": "Bearer", "expires_in": 3600})
        return httpx2.Response(403 if path == "/register" else 404)

    class Allowed:
        async def validate(self, address):
            return address

    class States:
        async def purge_expired(self):
            return None

        async def create(self, *, owner_subject, transaction, ttl_seconds):
            kept["opaque"] = {**transaction, "owner_subject": owner_subject}
            return SimpleNamespace(state="opaque", state_digest="digest", expires_at=1)

        async def consume(self, *, state):
            return kept.pop(state)

    class Connectors:
        async def create(self, **asked):
            return asked

    transport = httpx2.MockTransport(answer)
    real = KDCubeRemoteMCPOAuthService(connector_service=Connectors(), state_store=States(), endpoint_policy=Allowed(), connections={})
    monkeypatch.setattr(real, "_http_client", lambda: httpx2.AsyncClient(transport=transport))
    monkeypatch.setattr(entrypoint.module, "_remote_mcp_oauth_service", lambda *_args: real)

    started = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        entrypoint.instance, data={"label": "Notes", "endpoint": f"{service}/mcp"}, request=SimpleNamespace())
    said.update({name: values[0] for name, values in parse_qs(urlsplit(started["authorize_url"]).query).items()})
    assert said["client_id"] == DESCRIPTION
    done = await real.complete(state=said["state"], code="one-code", callback_url=said["redirect_uri"], issuer=service)
    credential = RemoteMCPOAuthCredential.from_json(done["connector"]["credential_value"])
    assert (credential.access_token, credential.refresh_token, credential.client_id) == ("access-1", "renew-1", DESCRIPTION)

    client = KDCubeRemoteMCPTransport(endpoint_policy=Allowed())
    monkeypatch.setattr(client, "_http_transport", lambda: transport)
    renewed = await client._refresh_oauth(credential)
    assert (renewed.access_token, renewed.refresh_token, renewed.client_id) == ("access-2", "renew-2", DESCRIPTION)
    assert renewed.expires_at > time.time() and [one["grant_type"] for one in made] == ["authorization_code", "refresh_token"]


@pytest.mark.asyncio
@pytest.mark.parametrize("who, session, authority, passes", [
    ("user-1", "session", {"authority_id": "platform"}, True),
    ("user-1", "", {"authority_id": "platform"}, False),
    ("user-2", "session", {"authority_id": "platform"}, False),
    ("user-1", "session", {"authority_id": "platform", "grantor_user_id": "user-1"}, False),
    ("user-1", "session", {"authority_id": "platform", "delegated_card_binding": {"card": "agent"}}, False),
    ("integration:agent", "session", {"authority_id": "platform", "platform_user_id": "user-1"}, False)])
async def test_only_the_person_in_their_own_browser_agrees_to_another_sign_in_address(
        entrypoint, monkeypatch, who, session, authority, passes):
    """An agent with the person's Card would agree in their place to who gets their access."""
    agreed = {"gets_access": "https://mcp.example.test", "sign_in_origins": ["https://login.example.test"]}
    monkeypatch.setattr(entrypoint.module, "_platform_authority_ids", lambda *_args: {"platform"})
    user = SimpleNamespace(user_id=who, user_type="registered", username="ana", identity_authority=authority)
    monkeypatch.setattr(entrypoint.instance, "comm_context", SimpleNamespace(
        user=user, routing=SimpleNamespace(session_id=session)), raising=False)
    asked = {"label": "Notes", "endpoint": "https://mcp.example.test/mcp"}
    start = entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth

    answer = await start(entrypoint.instance, data={**asked, "agreed_sign_in": agreed}, request=SimpleNamespace())

    if passes:
        assert answer["ok"] and entrypoint.oauth_service.calls[-1]["agreed_sign_in"] == agreed
    else:
        assert answer == {"ok": False, "error": "oauth_sign_in_agreement_requires_person", "status": 403}
        assert entrypoint.oauth_service.calls == []
        # Without an agreement it is asked as before, and the service's own refusal stands.
        assert (await start(entrypoint.instance, data=asked, request=SimpleNamespace()))["ok"]
        assert "agreed_sign_in" not in entrypoint.oauth_service.calls[-1]


@pytest.mark.asyncio
async def test_another_refusal_is_not_tried_a_second_time(entrypoint, monkeypatch):
    tries = []

    async def refuses(**asked):
        tries.append(asked["client_metadata_url"])
        raise entrypoint.module.RemoteMCPOAuthFlowError("oauth_protected_resource_mismatch")
    monkeypatch.setattr(entrypoint.oauth_service, "start", refuses)
    said = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        entrypoint.instance, data={"label": "Notes", "endpoint": "https://notes.example/mcp"}, request=SimpleNamespace())
    assert said["error"] == "oauth_protected_resource_mismatch" and tries == [""]


def test_our_description_passes_the_check_we_do_on_those_of_others(monkeypatch):
    from connection_hub.delegated_credentials.oauth.client_metadata import validate_client_metadata_document
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.oauth import KDCubeRemoteMCPOAuthService

    module = _entrypoint_module()
    monkeypatch.setattr(module, "_connections_config", lambda _: {})
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _: ("tenant", "project"))
    monkeypatch.setattr(module, "_request_origin", lambda _: "https://hub.example.test")
    monkeypatch.setattr(module, "_remote_mcp_oauth_service", lambda _: KDCubeRemoteMCPOAuthService(
        connector_service=None, state_store=None, endpoint_policy=None, connections={}))
    answer = asyncio.run(module.ConnectionHubEntrypoint.remote_mcp_oauth_client_metadata(SimpleNamespace(), request=None))
    address, said = module._remote_mcp_oauth_client_metadata_url(None, None), json.loads(answer.body)
    assert answer.status_code == 200 and answer.headers["content-type"] == "application/json"
    known = validate_client_metadata_document(address, said)
    assert known.client_id == address and said["redirect_uris"] == [module._remote_mcp_oauth_callback_url(None, None)]


@pytest.mark.asyncio
async def test_oauth_client_metadata_publishes_the_registered_callback(entrypoint):
    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_oauth_client_metadata(
        entrypoint.instance,
        request=SimpleNamespace(),
    )

    assert json.loads(response.body)["redirect_uris"] == [
        "https://hub.example.test/oauth/callback"
    ]
    assert entrypoint.oauth_service.calls == [
        {
            "method": "client_metadata",
            "callback_url": "https://hub.example.test/oauth/callback",
        }
    ]


@pytest.mark.asyncio
async def test_oauth_reconnect_rejects_invalid_revision_before_start(entrypoint):
    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        entrypoint.instance,
        data={
            "connector_id": "mcp_0123456789abcdef01234567",
            "expected_revision": "not-a-number",
        },
        request=SimpleNamespace(),
    )

    assert response == {
        "ok": False,
        "error": "expected_revision_invalid",
        "status": 400,
    }
    assert entrypoint.oauth_service.calls == []


@pytest.mark.asyncio
async def test_oauth_callback_completes_and_broadcasts_connector_refresh(
    entrypoint,
):
    request = SimpleNamespace(
        headers={"host": "hub.example.test", "x-forwarded-proto": "https"}
    )

    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_oauth_callback(
        entrypoint.instance,
        request=request,
        code="provider-code",
        state="opaque-state",
        iss="https://auth.example.test",
    )

    body = response.body.decode("utf-8")
    assert "Connection complete" in body
    assert "remote_mcp.connector.connected" in body
    assert "mcp_0123456789abcdef01234567" in body
    assert entrypoint.oauth_service.calls == [
        {
            "method": "complete",
            "state": "opaque-state",
            "code": "provider-code",
            "callback_url": "https://hub.example.test/oauth/callback",
            "issuer": "https://auth.example.test",
            "provider_error": "",
        }
    ]


def test_callback_return_link_requires_exact_origin(entrypoint):
    assert entrypoint.module._same_origin_return_link(
        origin="https://hub.example.test",
        candidate="https://hub.example.test.evil.test/settings",
    ) == "https://hub.example.test"
    assert entrypoint.module._same_origin_return_link(
        origin="https://hub.example.test",
        candidate="https://hub.example.test/settings",
    ) == "https://hub.example.test/settings"
    assert entrypoint.module._same_origin_return_link(
        origin="https://hub.example.test",
        candidate="https://hub.example.test:not-a-port/settings",
    ) == "https://hub.example.test"


@pytest.mark.asyncio
async def test_raw_oauth_bundle_is_rejected_by_ordinary_create(entrypoint):
    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_create(
        entrypoint.instance,
        data={
            "label": "OAuth records",
            "endpoint": "https://mcp.example.test/mcp",
            "credential_mode": "oauth",
            "credential_value": "must-not-be-accepted",
        },
    )

    assert response == {
        "ok": False,
        "error": "remote_mcp_oauth_requires_browser_flow",
        "status": 400,
    }
    assert entrypoint.service.calls == []


@pytest.mark.asyncio
async def test_connector_operations_require_an_authenticated_owner(
    entrypoint, monkeypatch
):
    monkeypatch.setattr(
        entrypoint.module, "_platform_user_id", lambda *_args, **_kwargs: ""
    )

    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connectors_list(
        entrypoint.instance
    )

    assert response == {
        "ok": False,
        "error": "remote_mcp_requires_authenticated_user",
    }
    assert entrypoint.service.calls == []


@pytest.mark.asyncio
async def test_connector_list_advertises_read_only_sign_in_description(entrypoint, monkeypatch):
    module = entrypoint.module

    async def empty(*_args):
        return {}

    async def connectors(**_kwargs):
        return []

    async def platform(*_args):
        return [], []

    monkeypatch.setattr(entrypoint.service, "list", connectors)
    monkeypatch.setattr(module, "_sign_ins_refused", empty)
    monkeypatch.setattr(module, "_names_of_services", empty)
    monkeypatch.setattr(module, "_service_naming", empty)
    monkeypatch.setattr(module, "_new_app_return", empty)
    monkeypatch.setattr(module, "shown_or_none", platform)
    monkeypatch.setattr(module, "_lent_apps", lambda _: None)
    response = await entrypoint.instance.remote_mcp_connectors_list()

    assert response["ok"] is True
    assert response["describes_sign_in"] is True
    assert response["items"] == []


def test_proxy_tool_does_not_return_upstream_exception_details():
    module = _surface_module()
    secret = "upstream-secret-that-must-not-reach-the-caller"
    failure = RuntimeError(
        f"request failed with Authorization: Bearer {secret}"
    )

    result = module._public_upstream_failure(failure)

    assert result == {
        "ok": False,
        "error": "remote_mcp_call_failed",
        "reason": "remote_mcp_call_failed",
        "failure_type": "RuntimeError",
        "retryable": True,
    }
    assert secret not in repr(result)


@pytest.mark.asyncio
async def test_oauth_start_without_a_connector_id_ignores_a_submitted_revision(
    entrypoint,
):
    """No connector named means nothing to mutate, so no revision precondition.

    The owner UI sends both fields from one optional connector object, so a new
    connector arrives as an empty id with revision 0.
    """
    for submitted in (0, 7, "", None):
        response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
            entrypoint.instance,
            data={
                "label": "OAuth records",
                "endpoint": "https://mcp.example.test/mcp",
                "connector_id": "",
                "expected_revision": submitted,
            },
            request=SimpleNamespace(),
        )

        assert response["ok"] is True, submitted
        assert entrypoint.oauth_service.calls[-1]["expected_revision"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("explained", [True, False])
async def test_oauth_start_passes_on_what_a_person_can_act_on(
    entrypoint, monkeypatch, explained
):
    refused = entrypoint.module.RemoteMCPOAuthFlowError(
        "oauth_client_secret_host_unconfirmed"
    )
    if explained:
        refused.message = "The client secret would be sent to auth.example.test."
        refused.details = {"secret_hosts": ["auth.example.test"]}

    async def start(**_kwargs):
        raise refused

    monkeypatch.setattr(entrypoint.oauth_service, "start", start, raising=False)
    response = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        entrypoint.instance,
        data={"label": "Records", "endpoint": "https://mcp.example.test/mcp"},
        request=SimpleNamespace(),
    )

    expected = {
        "ok": False,
        "error": "oauth_client_secret_host_unconfirmed",
        "status": 400,
    }
    if explained:
        expected["message"] = "The client secret would be sent to auth.example.test."
        expected["details"] = {"secret_hosts": ["auth.example.test"]}
    assert response == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("explained", [True, False])
async def test_a_sign_in_that_failed_says_its_sentence_and_never_the_code(entrypoint, monkeypatch, explained):
    failed = entrypoint.module.RemoteMCPOAuthFlowError("oauth_token_exchange_failed")
    if explained:
        failed.message = "The service <b>refused</b> the sign-in."

    async def complete(**_kwargs):
        raise failed

    async def the_same_person(*_args):
        return None
    monkeypatch.setattr(entrypoint.oauth_service, "complete", complete, raising=False)
    monkeypatch.setattr(entrypoint.module, "_require_remote_mcp_starter", the_same_person)
    page = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_oauth_callback(
        entrypoint.instance, request=SimpleNamespace(headers={}, base_url="https://hub.example.test/"), code="c", state="s")
    words = page.body.decode()
    assert "Connection failed" in words
    assert ("The service &lt;b&gt;refused&lt;/b&gt; the sign-in." in words) is explained
    assert ("It could not be connected. Try again." in words) is not explained
    assert "oauth_token_exchange_failed" not in words


@pytest.mark.asyncio
async def test_the_log_says_why_a_sign_in_did_not_begin_or_end_and_nothing_secret(entrypoint, monkeypatch, caplog):
    async def refuses(**_kwargs):
        raise entrypoint.module.RemoteMCPOAuthFlowError("oauth_dynamic_client_registration_failed")
    monkeypatch.setattr(entrypoint.oauth_service, "start", refuses)
    monkeypatch.setattr(entrypoint.oauth_service, "complete", refuses, raising=False)
    caplog.set_level("WARNING")
    hub = entrypoint.module.ConnectionHubEntrypoint
    for endpoint in ("https://notes.example/mcp/kept-path?key=kept-key", "https://[broken", "",
                     "https://kept-9f8e7d6c5b4a39281706f5e4d3c2b1a0.notes.example/mcp"):
        said = await hub.remote_mcp_connector_start_oauth(
            entrypoint.instance, data={"label": "Notes", "endpoint": endpoint}, request=SimpleNamespace())
        assert said == {"ok": False, "error": "oauth_dynamic_client_registration_failed", "status": 400}
    for error in ("invalid_scope", "made\nup"):
        await hub.remote_mcp_oauth_callback(
            entrypoint.instance, request=SimpleNamespace(headers={}, base_url="https://hub.example.test/"),
            state="kept-state", code="kept-code", error=error)
    assert "sign-in not begun code=oauth_dynamic_client_registration_failed host='notes.example'" in caplog.text
    assert "server_reason=invalid_scope" in caplog.text and "server_reason=other" in caplog.text
    assert "kept-" not in caplog.text and "made" not in caplog.text


def _reasons(module):
    """Every code the sign-in itself, its kept state and the record can refuse with, read from where they are raised."""
    places = {inspect.getmodule(kind) for kind in (
        module.RemoteMCPOAuthFlowError, module.RemoteMCPOAuthStateError, module.RemoteMCPConnectorConflict,
        module.RemoteMCPRecordError, module.RemoteMCPEndpointDenied)}
    return {code for place in places for code in re.findall(r'(?:Error|Conflict|Denied)\(\s*"([a-z]+(?:_[a-z]+)+)"', inspect.getsource(place))}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "provider_error", "reason"),
    [
        ("oauth_provider_denied", "access_denied", "cancelled"),
        ("oauth_state_expired", "", "ended"),
        ("oauth_provider_denied", "untrusted-input", "failed"),
        ("oauth_token_exchange_failed", "", "failed"),
        ("oauth_connected_service_refused", "", "refused"),
    ],
)
async def test_failed_oauth_return_only_broadcasts_a_reason_for_its_verified_attempt(
    entrypoint, monkeypatch, failure, provider_error, reason,
):
    module = entrypoint.module
    state = "fake-active-state"

    async def complete(**_kwargs):
        raise module.RemoteMCPOAuthFlowError(failure)

    monkeypatch.setattr(entrypoint.oauth_service, "complete", complete)
    for known in (True, False):
        async def starter(*_args):
            return known

        monkeypatch.setattr(module, "_require_remote_mcp_starter", starter)
        page = await module.ConnectionHubEntrypoint.remote_mcp_oauth_callback(
            entrypoint.instance,
            request=SimpleNamespace(headers={}, base_url="https://hub.example.test/"),
            state=state,
            code="fake-code",
            error=provider_error,
        )
        content = page.body.decode()
        if known:
            expected = {
                "type": "remote_mcp.connector.not_connected",
                "reason": reason,
                "state_id": module.state_digest(state),
            }
            assert f".postMessage({json.dumps(expected)})" in content
            assert "window.close()" not in content
        else:
            assert "BroadcastChannel" not in content
        assert state not in content and "fake-code" not in content and "untrusted-input" not in content


@pytest.mark.asyncio
async def test_the_page_after_a_sign_in_never_shows_a_code(entrypoint, monkeypatch):
    async def the_same_person(*_args):
        return None
    monkeypatch.setattr(entrypoint.module, "_require_remote_mcp_starter", the_same_person)

    async def page(failure, state="s", error=""):
        async def complete(**_kwargs):
            raise failure
        monkeypatch.setattr(entrypoint.oauth_service, "complete", complete, raising=False)
        answer = await entrypoint.module.ConnectionHubEntrypoint.remote_mcp_oauth_callback(
            entrypoint.instance, request=SimpleNamespace(headers={}, base_url="https://hub.example.test/"),
            state=state, error=error)
        return answer.body.decode()
    flow, over = entrypoint.module.RemoteMCPOAuthFlowError, entrypoint.module.RemoteMCPOAuthStateError
    reasons = _reasons(entrypoint.module)
    assert {"oauth_provider_denied", "oauth_state_missing_or_used", "oauth_token_exchange_failed"} <= reasons and len(reasons) > 30
    for code in sorted(reasons):
        for error in ("", "access_denied", "server_error"):
            words = await page(flow(code), error=error)
            assert code not in words and "server_error" not in words and "access_denied" not in words, code
    denied = await page(flow("oauth_provider_denied"), error="access_denied")
    assert "Not connected" in denied and "You chose not to allow it. Nothing was connected." in denied
    for code in ("oauth_state_missing_or_used", "oauth_state_expired"):
        late = await page(over(code), error="access_denied")
        assert "Not connected" in late and "This sign-in is over. Start it again where you began." in late
    for other in (await page(flow("oauth_provider_denied"), error="server_error"), await page(RuntimeError("db.example")),
                  await page(None, state="")):
        assert "Connection failed" in other and "It could not be connected. Try again." in other and "db.example" not in other


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["https://search.example.test/s/a1b2c3d4e5f6a7b8c9d0/mcp", "https://search.example.test/mcp?key=made-up"])
async def test_a_key_in_an_address_is_sent_to_no_page_and_the_next_sign_in_still_goes_there(entrypoint, monkeypatch, address):
    hub, kept = entrypoint.module.ConnectionHubEntrypoint, _Connector()
    kept.endpoint, kept.to_public_dict = address, lambda: {"connector_id": kept.connector_id, "endpoint": address}

    async def get(**_asked):
        return kept

    async def refresh(**_asked):
        return kept
    entrypoint.service.get, entrypoint.service.refresh = get, refresh
    begin = entrypoint.oauth_service.start

    async def start(**asked):
        return {**await begin(**asked), "endpoint": asked["endpoint"]}
    monkeypatch.setattr(entrypoint.oauth_service, "start", start, raising=False)

    told = await hub.remote_mcp_connector_refresh(entrypoint.instance, data={"connector_id": kept.connector_id, "expected_revision": 1})

    assert "a1b2" not in repr(told) and "made-up" not in repr(told)
    assert told["connector"]["endpoint"] == "https://search.example.test"
    assert told["connector"]["service"].startswith("https://search.example.test/hidden/")
    for said in (told["connector"]["endpoint"], told["connector"]["service"], ""):
        started = await hub.remote_mcp_connector_start_oauth(entrypoint.instance, request=SimpleNamespace(), data={
            "connector_id": kept.connector_id, "expected_revision": 1, "label": "Paid search", "endpoint": said})
        assert started["ok"] and entrypoint.oauth_service.calls[-1]["endpoint"] == address
        assert started["endpoint"] == "https://search.example.test" and "a1b2" not in repr(started) and "made-up" not in repr(started)
    await hub.remote_mcp_connector_start_oauth(entrypoint.instance, request=SimpleNamespace(), data={
        "connector_id": kept.connector_id, "expected_revision": 1, "label": "Paid search", "endpoint": "https://other.example.test/mcp"})
    assert entrypoint.oauth_service.calls[-1]["endpoint"] == "https://other.example.test/mcp", "never sent on to the address kept here"
    # the store for secrets has no answer: nobody signs in at the host alone
    kept.endpoint, kept.address_missing, begun = "https://search.example.test", True, len(entrypoint.oauth_service.calls)
    away = await hub.remote_mcp_connector_start_oauth(entrypoint.instance, request=SimpleNamespace(), data={
        "connector_id": kept.connector_id, "expected_revision": 1, "label": "Paid search", "endpoint": ""})
    assert away["error"] == "connector_address_unavailable" and len(entrypoint.oauth_service.calls) == begun


def test_an_error_that_tells_an_address_leaves_only_its_kind_in_the_log(entrypoint, caplog):
    def fails():
        raise RuntimeError("503 for url https://search.example.test/s/a1b2c3d4e5f6a7b8c9d0/mcp")
    try:
        fails()
    except RuntimeError as exc:
        answer = entrypoint.module._remote_mcp_failure(exc)
    assert "RuntimeError at test_remote_mcp_entrypoint.py:" in caplog.text
    assert "a1b2" not in caplog.text + repr(answer) and "Traceback" not in caplog.text
