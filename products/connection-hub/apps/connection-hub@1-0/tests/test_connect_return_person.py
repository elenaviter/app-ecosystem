"""Every return of a connect accepts only the person who started it, before any code is exchanged."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

from connection_hub.delegated_to_kdcube import operations as operations_module
from connection_hub.delegated_to_kdcube.models import ConnectorApp, DelegatedToKdcubeConfig, IntegrationProvider
from connection_hub.delegated_to_kdcube.oauth import MemoryOAuthStateStore, create_oauth_state
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations
from connection_hub.remote_mcp.oauth_state import BundleStorageRemoteMCPOAuthStateStore

SECRET = "s" * 32
SIGNED_OUT = "nobody is signed in here in this browser"
OTHER_PERSON = "somebody else started this connection"
SERVICES = ("google", "slack", "linkedin", "github")
REFUSED = [
    pytest.param("user-2", "registered", OTHER_PERSON, id="another person"),
    pytest.param("anonymous", "anonymous", SIGNED_OUT, id="nobody"),
    pytest.param("guest-7f", "anonymous", SIGNED_OUT, id="a guest with a session"),
    pytest.param("user-1", "anonymous", SIGNED_OUT, id="a guest naming the starter"),
]


class _Secrets:
    kept: dict[str, str] = {}

    def __init__(self, **_kwargs):
        pass

    async def set(self, *, owner_subject, secret_ref, value):
        self.kept[secret_ref] = value

    async def get(self, *, owner_subject, secret_ref):
        return self.kept.get(secret_ref)

    async def delete(self, *, owner_subject, secret_ref):
        self.kept.pop(secret_ref, None)


class _Reached(Exception):
    """The exchange at the provider was reached."""


@pytest.fixture
def hub(monkeypatch, tmp_path):
    _name, module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
    entry = module.ConnectionHubEntrypoint
    states = MemoryOAuthStateStore()
    exchanged: list[str] = []
    _Secrets.kept = {}

    class _Adapter:
        def __init__(self, provider_id):
            self.provider_id = provider_id

        def bind(self, **_kwargs):
            return self

        async def exchange_code(self, **_kwargs):
            exchanged.append(self.provider_id)
            raise _Reached

    async def secret(*_args, **_kwargs):
        return SECRET

    def operations(_entrypoint, user_id):
        config = DelegatedToKdcubeConfig(enabled=True, providers={name: IntegrationProvider(
            provider_id=name, label=name, adapter=name,
            connector_apps={"app": ConnectorApp(connector_app_id="app", provider_id=name, client_id="id")},
        ) for name in SERVICES})
        return DelegatedToKdcubeOperations(config=config, store=SimpleNamespace(user_id=user_id))

    class _RemoteService:
        async def complete(self, *, state, **_kwargs):
            await BundleStorageRemoteMCPOAuthStateStore(tmp_path, secret_store=_Secrets()).consume(state=state)
            exchanged.append("remote")
            raise _Reached

    async def older(*_args, **_kwargs):
        exchanged.append("older")
        return "completed"

    monkeypatch.setattr(operations_module, "resolve_adapter", _Adapter)
    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_state_store", lambda *_a: states)
    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_state_secret", secret)
    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", operations)
    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_callback_url", lambda *_a, **_k: "https://hub.example.test/back")
    monkeypatch.setattr(module, "_remote_mcp_oauth_callback_url", lambda *_a: "https://hub.example.test/back")
    monkeypatch.setattr(module, "_remote_mcp_oauth_service", lambda *_a: _RemoteService())
    monkeypatch.setattr(module, "_storage_root_or_error", lambda *_a: tmp_path)
    monkeypatch.setattr(module, "KDCubeRemoteMCPSecretStore", _Secrets)
    monkeypatch.setattr(module.connections_settings, "callback", older)
    request = SimpleNamespace(headers={"host": "hub.example.test", "x-forwarded-proto": "https"})

    async def come_back(operation, state, user_id, user_type="registered", query=None):
        request.query_params = query or {}
        instance = entry.__new__(entry)
        user = SimpleNamespace(user_id=user_id, user_type=user_type, identity_authority=None)
        # The entrypoint reads both from the session the platform verified.
        monkeypatch.setattr(entry, "comm", user, raising=False)
        monkeypatch.setattr(entry, "comm_context", SimpleNamespace(user=user), raising=False)
        # A name in the address must never count.
        answer = await getattr(entry, operation)(instance, request=request, code="code", state=state, user_id="user-1")
        return answer if isinstance(answer, str) else answer.body.decode("utf-8")

    async def start(way):
        if way == "remote":
            handle = await BundleStorageRemoteMCPOAuthStateStore(tmp_path, secret_store=_Secrets()).create(
                owner_subject="user-1", transaction={"a": 1})
            return "remote_mcp_oauth_callback", handle.state
        if way == "older":
            from kdcube_ai_app.apps.chat.sdk.integrations.connections.store import ConnectionStore
            made = await ConnectionStore(tmp_path, user_id="user-1").create_oauth_state_async(
                provider="google", secret=SECRET, source="settings")
            return "connection_oauth_callback", made["state"]
        made = await create_oauth_state(states, secret=SECRET, user_id="user-1", provider_id=way,
                                        connector_app_id="app", claims=())
        return "delegated_to_kdcube_oauth_callback", made["state"]

    return SimpleNamespace(start=start, come_back=come_back, exchanged=exchanged)


@pytest.mark.asyncio
@pytest.mark.parametrize("way", [*SERVICES, "remote", "older"])
@pytest.mark.parametrize("user_id,user_type,why", REFUSED)
async def test_nobody_but_the_starter_finishes_a_connect(hub, way, user_id, user_type, why):
    operation, state = await hub.start(way)
    page = await hub.come_back(operation, state, user_id, user_type)
    assert why in page and "Nothing was connected" in page and "connect_return_" not in page
    assert hub.exchanged == []


@pytest.mark.asyncio
@pytest.mark.parametrize("way", [*SERVICES, "remote", "older"])
async def test_the_starter_reaches_the_exchange(hub, way):
    operation, state = await hub.start(way)
    await hub.come_back(operation, state, "user-1")
    assert hub.exchanged == [way]


@pytest.mark.asyncio
@pytest.mark.parametrize("way", [*SERVICES, "remote"])
async def test_a_refused_or_finished_link_is_used_up(hub, way):
    operation, state = await hub.start(way)
    await hub.come_back(operation, state, "user-2")
    await hub.come_back(operation, state, "user-1")
    assert hub.exchanged == []
    operation, state = await hub.start(way)
    await hub.come_back(operation, state, "user-1")
    await hub.come_back(operation, state, "user-1")
    assert hub.exchanged == [way]


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["google", "remote"])
async def test_two_connects_at_once_stay_apart(hub, way):
    operation, first = await hub.start(way)
    _, second = await hub.start(way)
    assert OTHER_PERSON in await hub.come_back(operation, first, "user-2")
    await hub.come_back(operation, second, "user-1")
    assert hub.exchanged == [way]


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["google", "remote", "older"])
async def test_a_sign_in_carried_by_the_address_counts_as_nobody(hub, way):
    operation, state = await hub.start(way)
    page = await hub.come_back(operation, state, "user-1", query={"bearer_token": "token"})
    assert SIGNED_OUT in page
    assert hub.exchanged == []
