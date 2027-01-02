# SPDX-License-Identifier: MIT
"""GitHub setup through the Connection Hub app's OAuth and reach handlers."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path
from starlette.requests import Request

from connection_hub.delegated_to_kdcube.adapters import list_adapters
from connection_hub.delegated_to_kdcube.models import (
    ConnectorApp,
    DelegatedToKdcubeConfig,
    IntegrationProvider,
    ProviderClaim,
)
from connection_hub.delegated_to_kdcube.oauth import MemoryOAuthStateStore
from connection_hub.delegated_to_kdcube.providers import github
from connection_hub.delegated_to_kdcube.refresh_lock import LocalRefreshLock
from connection_hub.delegated_to_kdcube.store import DelegatedToKdcubeStore

CLAIM = "repositories:write"
INSTALL_URL = "https://github.com/apps/example-hub/installations/new"
CALLBACK_URL = "https://hub.example.test/callback"
START = {"provider_id": "github", "connector_app_id": "example-app", "claims": [CLAIM]}


class MemoryAccountBackend:
    """The per-person storage boundary, without the host's storage services."""

    def __init__(self):
        self.props = {}
        self.secrets = {}

    async def get_user_prop(self, key, **kwargs):
        return self.props.get(key)

    async def set_user_prop(self, key, value, **kwargs):
        self.props[key] = value

    async def delete_user_prop(self, key, **kwargs):
        self.props.pop(key, None)

    async def get_secret(self, key, **kwargs):
        return self.secrets.get(key)

    async def set_user_secret(self, key, value, **kwargs):
        self.secrets[f"u:{key}"] = value

    async def delete_user_secret(self, key, **kwargs):
        self.secrets.pop(f"u:{key}", None)

    def clear_secret_cache(self, **kwargs):
        pass


class SimulatedGitHub:
    def __init__(self):
        self.installations = {}
        self.requests = []

    async def __call__(self, request):
        await asyncio.sleep(0)
        path = request.url.path
        self.requests.append(path)
        if path == "/login/oauth/access_token":
            login = parse_qs(request.content.decode())["code"][0]
            return httpx.Response(200, json={"access_token": f"example-{login}", "expires_in": 3600})

        scheme, _, value = request.headers["authorization"].partition(" ")
        assert scheme == "Bearer" and value.startswith("example-")
        login = value.removeprefix("example-")
        if path == "/user":
            return httpx.Response(200, json={"id": {"alice": 1, "bob": 2}[login], "login": login})
        if path == "/user/installations":
            installation = self.installations.get(login)
            rows = [{"id": installation, "account": {"login": login}}] if installation else []
            return httpx.Response(200, json={"total_count": len(rows), "installations": rows})
        if path == f"/user/installations/{self.installations.get(login)}/repositories":
            return httpx.Response(200, json={"total_count": 1, "repositories": [{"full_name": f"{login}/notes", "private": True}]})
        pytest.fail(f"Unexpected GitHub request path: {path}")


def adapter_snapshot():
    adapters = {adapter.adapter_id: adapter for adapter in list_adapters()}
    helpers = (github.install_url, github.list_user_installations, github.list_installation_repositories,
               github.repository_coverage)
    return adapters, helpers


@pytest.fixture
def hub(monkeypatch):
    original_adapters, original_helpers = adapter_snapshot()
    _, app = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
    provider = IntegrationProvider(
        provider_id="github", label="GitHub", adapter="github.app", adapter_config={"app_slug": "example-hub"},
        claims={CLAIM: ProviderClaim(claim_id=CLAIM)},
        connector_apps={"example-app": ConnectorApp(
            connector_app_id="example-app", provider_id="github", client_id="example-client-id",
        )},
    )
    config = DelegatedToKdcubeConfig(enabled=True, providers={"github": provider})
    states = MemoryOAuthStateStore()
    accounts = {}
    lock = LocalRefreshLock()
    remote = SimulatedGitHub()
    request = Request({"type": "http", "scheme": "https", "path": "/callback", "query_string": b"",
                       "headers": [(b"host", b"hub.example.test")]})

    def store(_entrypoint, person):
        if person not in accounts:
            accounts[person] = DelegatedToKdcubeStore(user_id=person, backend=MemoryAccountBackend())
        return accounts[person]

    async def fixture_value(*args, **kwargs):
        return "local-test-value" * 4

    def session(person):
        instance = app.ConnectionHubEntrypoint.__new__(app.ConnectionHubEntrypoint)
        instance._comm = SimpleNamespace(user_id=person)
        instance.comm_context = SimpleNamespace(user=SimpleNamespace(user_id=person))
        instance.bundle_props = {}
        instance.redis = None
        return instance

    async def start(person="alice", **options):
        response = await session(person).delegated_to_kdcube_start_oauth(data={**START, **options}, request=request)
        assert response["ok"] is True, response.get("error")
        query = parse_qs(urlsplit(response["authorize_url"]).query)
        assert "then_setup" not in query
        return query["state"][0]

    async def callback(state, person="alice", *, code="alice"):
        response = await session(person).delegated_to_kdcube_oauth_callback(request=request, code=code, state=state)
        return response.body.decode()

    client = httpx.AsyncClient
    transport = httpx.MockTransport(remote)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    monkeypatch.setattr(app, "_delegated_to_kdcube_store", store)
    monkeypatch.setattr(app, "delegated_to_kdcube_config", lambda _props: config)
    monkeypatch.setattr(app, "_delegated_to_kdcube_oauth_state_store", lambda _entry: app._AccountConnectStateStore(states))
    monkeypatch.setattr(app, "_delegated_to_kdcube_oauth_state_secret", fixture_value)
    monkeypatch.setattr(app, "_delegated_to_kdcube_client_secret", fixture_value)
    monkeypatch.setattr(app, "_delegated_to_kdcube_oauth_callback_url", lambda *args, **kwargs: CALLBACK_URL)
    monkeypatch.setattr(app, "_delegated_to_kdcube_refresh_lock", lambda _entry: lock)
    return SimpleNamespace(start=start, callback=callback, session=session, states=states, stores=accounts,
                           remote=remote, original_adapters=original_adapters, original_helpers=original_helpers)


@pytest.mark.asyncio
@pytest.mark.parametrize("options, expected", [
    ({"then_setup": True}, True),
    ({"then_setup": False}, False),
    ({"then_setup": 1}, False),
    ({"then_setup": "true"}, False),
    ({}, False),
], ids=["true", "false", "integer", "string", "omitted"])
async def test_start_stores_the_setup_choice_only_for_boolean_true(hub, options, expected):
    saved = await hub.states.pop(await hub.start(**options))
    assert ("then_setup" in saved) is expected
    if expected:
        assert saved["then_setup"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("installation", [None, 42], ids=["no-installation", "already-installed"])
async def test_callback_continues_to_installation_only_when_needed(hub, installation):
    hub.remote.installations["alice"] = installation
    page = await hub.callback(await hub.start(then_setup=True))

    assert "Connection complete" in page
    assert "delegated_to_kdcube.account.connected" in page
    assert "/user/installations" in hub.remote.requests
    if installation is None:
        assert f'location.replace("{INSTALL_URL}")' in page
        assert f'href="{INSTALL_URL}"' in page
    else:
        assert "location.replace" not in page
        assert INSTALL_URL not in page


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["reused", "expired", "different-person", "missing-connector", "missing-code"])
async def test_callback_does_not_continue_for_an_unfinished_sign_in(hub, invalid):
    state = await hub.start(then_setup=True)
    if invalid == "reused":
        assert INSTALL_URL in await hub.callback(state)
    elif invalid in {"expired", "missing-connector"}:
        saved = await hub.states.pop(state)
        if invalid == "expired":
            saved["exp"] = saved["iat"] - 1
        else:
            del saved["connector_app_id"]
        await hub.states.put(state, saved, ttl_seconds=900)

    hub.remote.requests.clear()
    page = await hub.callback(state, "bob" if invalid == "different-person" else "alice",
                              code="" if invalid == "missing-code" else "alice")

    assert INSTALL_URL not in page
    assert "location.replace" not in page
    assert "delegated_to_kdcube.account.connected" not in page
    assert hub.remote.requests == []


@pytest.mark.asyncio
async def test_reach_refuses_anonymous_requests_before_looking_up_an_account(hub):
    answer = await hub.session("anonymous").delegated_to_kdcube_reach(data={"account_id": "example-account"})
    assert answer == {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user"}
    assert hub.stores == {}
    assert hub.remote.requests == []


@pytest.mark.asyncio
async def test_create_refuses_anonymous_requests_before_looking_up_an_account(hub):
    answer = await hub.session("anonymous").delegated_to_kdcube_create_repository(data={"account_id": "example-account", "name": "garden"})
    assert answer == {"ok": False, "error": "delegated_to_kdcube_requires_authenticated_user"}
    assert hub.stores == {} and hub.remote.requests == []


@pytest.mark.asyncio
async def test_concurrent_reach_calls_use_each_callers_account(hub):
    for login, installation in (("alice", 41), ("bob", 42)):
        hub.remote.installations[login] = installation
        assert "Connection complete" in await hub.callback(await hub.start(login), login, code=login)
    accounts = {}
    for login in ("alice", "bob"):
        [account] = await hub.stores[login].list_accounts()
        accounts[login] = account.account_id

    async def reach(login, account_id):
        return await hub.session(login).delegated_to_kdcube_reach(data={"account_id": account_id})

    alice, bob, other = await asyncio.gather(
        reach("alice", accounts["alice"]), reach("bob", accounts["bob"]), reach("alice", accounts["bob"]),
    )
    for result, login in ((alice, "alice"), (bob, "bob")):
        assert result["ok"] is True
        assert result["account_id"] == accounts[login]
        assert result["login"] == login
        [owner] = result["owners"]
        assert owner["owner"] == login
        assert owner["repositories"] == [{"name": f"{login}/notes", "private": True}]
    assert other["ok"] is False and other["error"] == "account_not_found"


@pytest.mark.asyncio
async def test_app_setup_preserves_the_package_adapter_registry_and_helpers(hub):
    assert "github.app" in hub.original_adapters
    assert INSTALL_URL in await hub.callback(await hub.start(then_setup=True))
    adapters, helpers = adapter_snapshot()
    assert adapters.keys() == hub.original_adapters.keys()
    assert all(adapters[name] is original for name, original in hub.original_adapters.items())
    assert all(actual is original for actual, original in zip(helpers, hub.original_helpers, strict=True))
