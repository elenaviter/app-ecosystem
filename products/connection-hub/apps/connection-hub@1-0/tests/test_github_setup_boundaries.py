# SPDX-License-Identifier: MIT
"""The app's GitHub setup keeps each signed-in person's account and attempt separate."""

import asyncio
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from connection_hub.delegated_to_kdcube import adapters, oauth
from connection_hub.delegated_to_kdcube.models import (
    ConnectorApp,
    DelegatedToKdcubeConfig,
    IntegrationProvider,
    ProviderClaim,
)
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations
from connection_hub.delegated_to_kdcube.refresh_lock import LocalRefreshLock
from connection_hub.delegated_to_kdcube.store import DelegatedToKdcubeStore

from hub_services import hub_service
from test_account_connect_state_custody import _request, module_and_entrypoint


_CLAIM = "repositories:write"
_INSTALL_URL = "https://github.com/apps/fixture-app/installations/new"


def _package_surface():
    return (
        tuple((adapter, vars(adapter).copy()) for adapter in adapters.list_adapters()),
        type(adapters.resolve_adapter("github.app")).authorize_extra_params,
        DelegatedToKdcubeOperations.start_oauth,
        DelegatedToKdcubeOperations.complete_oauth,
    )


def test_importing_github_setup_preserves_the_package_surface():
    """The application can load its setup module without rewriting the package."""
    original = _package_surface()
    hub_service("github_setup")
    assert _package_surface() == original


class _AccountBackend:
    def __init__(self):
        self.properties = {}
        self.secrets = {}

    async def get_user_prop(self, key, *, user_id, default=None, **_):
        return self.properties.get((user_id, key), default)

    async def set_user_prop(self, key, value, *, user_id, **_):
        self.properties[user_id, key] = value

    async def set_user_secret(self, key, value, *, user_id, **_):
        self.secrets[user_id, f"u:{key}"] = value

    async def get_secret(self, key, *, user_id, **_):
        return self.secrets.get((user_id, key))

    def clear_secret_cache(self, **_):
        pass


class _GitHub:
    def __init__(self):
        self.exchanges = []
        self.consumers = []

    async def __call__(self, request):
        # Yield so concurrent requests can both enter the provider fixture.
        await asyncio.sleep(0)
        path = request.url.path
        if path == "/login/oauth/access_token":
            self.exchanges.append(path)
            return httpx.Response(200, json={"access_token": "fixture-oauth", "expires_in": 3600})

        actor = {
            "Bearer fixture-first": "first",
            "Bearer fixture-second": "second",
            "Bearer fixture-oauth": "new",
        }[request.headers["authorization"]]
        self.consumers.append(actor)
        if path == "/user":
            return httpx.Response(200, json={"id": 103, "login": actor})
        if path == "/user/installations":
            installations = [] if actor == "new" else [{
                "id": 1 if actor == "first" else 2,
                "account": {"login": actor, "type": "User"},
                "repository_selection": "selected",
            }]
            return httpx.Response(200, json={"installations": installations})
        installation_id = {"first": 1, "second": 2}.get(actor)
        if path == f"/user/installations/{installation_id}/repositories":
            return httpx.Response(200, json={"repositories": [
                {"full_name": f"{actor}/project", "private": True},
            ]})
        return httpx.Response(404)


@pytest.fixture
def github_application(monkeypatch, module_and_entrypoint):
    module, entrypoint, _ = module_and_entrypoint
    backend = _AccountBackend()
    provider = IntegrationProvider(
        provider_id="github",
        label="GitHub",
        adapter="github.app",
        adapter_config={"app_slug": "fixture-app"},
        claims={_CLAIM: ProviderClaim(claim_id=_CLAIM)},
        connector_apps={"app": ConnectorApp(
            connector_app_id="app", provider_id="github", client_id="fixture-client",
        )},
    )
    config = DelegatedToKdcubeConfig(enabled=True, providers={"github": provider})

    def store(_entrypoint, person):
        return DelegatedToKdcubeStore(user_id=person, backend=backend)

    def operations(app, person):
        return DelegatedToKdcubeOperations(config=config, store=store(app, person))

    async def client_secret(*_, **__):
        return "fixture-client-secret"

    github = _GitHub()
    client = httpx.AsyncClient

    def local_client(*args, **kwargs):
        return client(*args, **{**kwargs, "transport": httpx.MockTransport(github)})

    monkeypatch.setattr(httpx, "AsyncClient", local_client)
    monkeypatch.setattr(module, "_platform_user_id", lambda _, user_id=None: user_id)
    monkeypatch.setattr(module, "_returning_person", lambda _, request: request.state.person)
    monkeypatch.setattr(module, "delegated_to_kdcube_config", lambda _: config)
    monkeypatch.setattr(module, "_delegated_to_kdcube_store", store)
    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", operations)
    monkeypatch.setattr(module, "_delegated_to_kdcube_client_secret", client_secret)
    monkeypatch.setattr(module, "_delegated_to_kdcube_refresh_lock", lambda _: LocalRefreshLock())
    monkeypatch.setattr(
        module, "_delegated_to_kdcube_oauth_callback_url",
        lambda *_args, **_kwargs: "https://runtime.example.test/callback",
    )
    original = _package_surface()
    yield module, entrypoint, operations, github
    assert _package_surface() == original


@pytest.mark.asyncio
async def test_concurrent_reach_reads_each_signed_in_persons_account(github_application):
    module, entrypoint, operations, github = github_application

    async def connect(person):
        connected = await operations(entrypoint, person).connect_credential({
            "provider_id": "github",
            "connector_app_id": "app",
            "external_subject": person,
            "display_name": person,
            "claims": [_CLAIM],
            "credential": {
                "oauth": True, "access_token": f"fixture-{person}",
                "expires_at": int(time.time()) + 3600,
            },
        })
        return connected["account"]["account_id"]

    first, second = await asyncio.gather(connect("first"), connect("second"))

    async def reach(person, account_id):
        return await module.ConnectionHubEntrypoint.delegated_to_kdcube_reach(
            entrypoint, user_id=person, data={"account_id": account_id},
        )

    a, b = await asyncio.gather(reach("first", first), reach("second", second))
    for result, person, account_id in ((a, "first", first), (b, "second", second)):
        assert result["ok"] is True
        assert result["account_id"] == account_id
        assert [owner["owner"] for owner in result["owners"]] == [person]
        assert result["owners"][0]["repositories"] == [{"name": f"{person}/project", "private": True}]

    provider_calls = list(github.consumers)
    denied = await asyncio.gather(reach("first", second), reach("second", first))
    assert all(
        (result["ok"], result["error"], result["status"]) == (False, "account_not_found", 404)
        for result in denied
    )
    assert github.consumers == provider_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["already used", "expired", "different signed-in person"])
async def test_a_refused_oauth_attempt_cannot_continue_to_install(github_application, monkeypatch, reason):
    module, entrypoint, _, github = github_application
    started = await module.ConnectionHubEntrypoint.delegated_to_kdcube_start_oauth(
        entrypoint,
        user_id="first",
        request=_request(),
        data={"provider_id": "github", "connector_app_id": "app", "claims": [_CLAIM], "then_setup": True},
    )
    assert started["ok"] is True
    state, = parse_qs(urlsplit(started["authorize_url"]).query)["state"]

    async def return_from_provider(person):
        request = _request()
        request.state.person = person
        response = await module.ConnectionHubEntrypoint.delegated_to_kdcube_oauth_callback(
            entrypoint, request=request, state=state, code="fixture-code",
        )
        return response.headers.get("location", "") + response.body.decode("utf-8")

    if reason == "already used":
        assert _INSTALL_URL in await return_from_provider("first")
    elif reason == "expired":
        now = time.time()
        monkeypatch.setattr(oauth.time, "time", lambda: now + 3600)

    previous_exchanges = len(github.exchanges)
    assert _INSTALL_URL not in await return_from_provider("second" if reason == "different signed-in person" else "first")
    assert len(github.exchanges) == previous_exchanges
