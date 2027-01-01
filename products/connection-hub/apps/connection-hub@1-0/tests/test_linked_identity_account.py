"""An outside identity, such as a Telegram account, stays linked when its person's account is switched off. It leads nowhere then.

Three places lead from such an identity to a person or back: a signed request, and the two lookups an application's bot
asks. Each reads the platform's own account record at that moment. Switched off or gone: refused, never let in as an
identity without a person. Not readable: refused too, and said to be so.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from connection_hub.hub.edges import ConnectionEdgeStore
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path
from kdcube_ai_app.apps.middleware import platform_auth
from kdcube_ai_app.auth import bundle

from test_identity_provider_subject import _proof, NOW, SERVICE

ANN, BEN = "cognito:ann", "cognito:ben"
CHAT = {ANN: "100", BEN: "200"}


class _Redis:
    async def set(self, *_args, **_kwargs):
        return True


class _Accounts:
    """The platform's account records; its own function reads them (sdk/identity_authority.py)."""

    def __init__(self):
        self.off, self.gone, self.down, self.asked, self.provider = set(), set(), False, 0, "bundle"

    async def get_user(self, sub):
        self.asked += 1
        if self.down:
            raise ConnectionError(f"made up, about {sub}")
        return None if sub in self.gone else SimpleNamespace(
            sub=sub, provider="cognito", metadata={}, disabled=sub in self.off, roles=[], permissions=[], updated_at=1)


@pytest.fixture
def hub(tmp_path, monkeypatch):
    _name, module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
    app = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    app.redis, app.accounts = _Redis(), _Accounts()
    monkeypatch.setattr(bundle, "get_bundle_session_authority", lambda **_kw: app.accounts)
    monkeypatch.setattr(platform_auth, "platform_authenticator_descriptor",
                        lambda _settings: {"provider": app.accounts.provider, "authority_id": "kdcube.platform"})
    store = ConnectionEdgeStore(tmp_path)
    for person, chat in CHAT.items():
        store.upsert_edge(from_provider="telegram", from_subject=chat, to_user_id=person)
    monkeypatch.setattr(module, "_edge_store", lambda _e: store)
    monkeypatch.setattr(module, "_identity_config", lambda _e: {})
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _e: ("t", "p"))
    monkeypatch.setattr(module, "_connections_config", lambda _e: {"delegated_credentials": {"admission": {
        "enabled": True, "max_clock_skew_seconds": 300, "services": {SERVICE: {
            "secret_ref": "s", "resources": ["urn:kdcube:identity:provider-subject:telegram"]}}}}})
    monkeypatch.setattr(module, "matching_authenticator_rows", lambda *_a, **_k: [{"provider": "telegram", "enabled": True}])

    async def rows(_e):
        return []

    async def secret(_e, **_kw):
        return "s" * 40

    async def signed(_e, *, request_envelope, edge_store, **_kw):
        """The signature is right; whose it is stands in the connection, as in the platform's own function."""
        chat = str(request_envelope.get("chat"))
        edge = edge_store.resolve_edge(from_provider="telegram", from_subject=chat) or {}
        person = module._edge_platform_user_id(edge)
        return {"ok": True, "authenticated": True, "provider": "telegram", "authority_id": "telegram.default",
                "actor_user_id": f"telegram_{chat}", "platform_user_id": person, "identity_authority": {"x": 1}}

    monkeypatch.setattr(module, "_cached_authenticator_rows", rows)
    monkeypatch.setattr(module, "_bundle_secret_value", secret)
    monkeypatch.setattr(module, "authenticate_request_with_authenticators", signed)
    return module, app


async def _ways(hub, person):
    """What each place answers for this person: the signed request twice, as both of its doors ask."""
    module, app = hub
    return [
        await app.request_authenticate(request={"chat": CHAT[person]}),
        await module._authenticate_request_context(app, payload={"request": {"chat": CHAT[person]}}),
        await app.identity_resolve(provider="telegram", provider_subject=CHAT[person]),
        await module._identity_provider_subject_resolve(
            app, {"platform_user_id": person, "provider": "telegram", "service_proof": _proof(module, person)}, now=NOW),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["off", "gone"])
async def test_without_an_active_account_every_place_refuses_and_nobody_else_is_touched(hub, why):
    before = {person: await _ways(hub, person) for person in CHAT}
    assert all(said["ok"] is True for ways in before.values() for said in ways)

    getattr(hub[1].accounts, why).add(ANN)
    refused = await _ways(hub, ANN)
    assert [said["error"] for said in refused] == ["linked_account_not_active"] * 2 + ["identity_not_linked"] * 2
    for said in refused:
        assert said["ok"] is False and not said.get("authenticated")
        # nothing by which an application could still take them for somebody
        assert not {"platform_user_id", "actor_user_id", "identity_authority", "principal", "connection_edge"} & set(said)
        assert ANN not in repr(said)
    assert await _ways(hub, BEN) == before[BEN]

    getattr(hub[1].accounts, why).discard(ANN)
    assert await _ways(hub, ANN) == before[ANN]


@pytest.mark.asyncio
async def test_when_the_record_cannot_be_read_nobody_is_let_through(hub, caplog):
    hub[1].accounts.down = True
    for said in await _ways(hub, BEN):
        assert said["ok"] is False and said["error"] == "identity_check_unavailable" and said["retryable"] is True
        assert not said.get("authenticated") and BEN not in repr(said)


@pytest.mark.asyncio
async def test_an_identity_nobody_linked_is_answered_as_before_and_no_record_is_read(hub):
    module, app = hub
    said = await app.request_authenticate(request={"chat": "300"})
    assert said["ok"] is True and said["platform_user_id"] == "" and said["actor_user_id"] == "telegram_300"
    assert (await app.identity_resolve(provider="telegram", provider_subject="300"))["error"] == "identity_not_linked"
    assert app.accounts.asked == 0


@pytest.mark.asyncio
async def test_a_way_of_signing_in_without_records_here_works_as_before(hub):
    hub[1].accounts.provider, hub[1].accounts.off = "cognito", {ANN}
    assert all(said["ok"] is True for said in await _ways(hub, ANN)) and hub[1].accounts.asked == 0
