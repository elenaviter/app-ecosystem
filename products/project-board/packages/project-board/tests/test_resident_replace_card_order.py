"""A resident's --replace-card approves the new Card before the old one is revoked (review of #1087; W1140 order)."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from project_board.client import authorization, relay_resident
from project_board.contract.errors import DomainError

from relay_helpers import make_host

PROJECT = "work:project:synthetic-resident"
ENDPOINT = "https://runtime.example/mcp"


@dataclass(frozen=True)
class _Profile:
    name: str
    access_id: str
    endpoint: str = ENDPOINT


class _Store:
    def __init__(self, *profiles):
        self.rows = {p.name: p for p in profiles}
        self.events: list[str] = []

    def get(self, name):
        return self.rows.get(name)

    def add(self, profile):
        assert profile.name not in self.rows
        self.rows[profile.name] = profile

    def remove(self, name):
        return self.rows.pop(name)


def _install(monkeypatch, store, *, revoke_error=None, authorize_error=None):
    import connection_hub.caller.services as caller_services

    async def authorize(*, name, **_kwargs):
        store.events.append(f"authorize:{name}")
        if authorize_error is not None:
            raise authorize_error
        profile = _Profile(name, "aut_new")
        store.add(profile)
        return SimpleNamespace(profile=profile, probe=None)

    async def disconnect(name, *, force=False):
        store.events.append(f"revoke:{name}")
        if revoke_error is not None:
            raise revoke_error
        store.rows.pop(name)

    services = SimpleNamespace(profiles=store, oauth_profile_sessions=SimpleNamespace(authorize=authorize),
                               profile_service=SimpleNamespace(disconnect=disconnect))
    monkeypatch.setattr(caller_services, "build_caller_services", lambda **_kwargs: services)


def _old_profile(host):
    config = authorization.HostRelayConfig.load(host.path)
    return relay_resident.resident_profile_name(config.host_id, config.profile_scope, PROJECT)


@pytest.mark.asyncio
async def test_the_new_resident_card_is_approved_before_the_old_one_is_revoked(monkeypatch, tmp_path):
    host, _identity, _channel = make_host(tmp_path)
    name = _old_profile(host)
    store = _Store(_Profile(name, "aut_old"))
    _install(monkeypatch, store)

    result = await authorization.authorize_resident_profile(host.path, project_ref=PROJECT, replace_card=True)

    assert store.events == [f"authorize:{name}.replacement", f"revoke:{name}"]
    assert store.rows == {name: _Profile(name, "aut_new")}
    assert result["previous_access_id"] == "aut_old" and result["access_id"] == "aut_new"
    assert [r.profile for r in relay_resident.load_residents(host.path)] == [name]


@pytest.mark.asyncio
async def test_a_refused_approval_keeps_the_old_resident_card(monkeypatch, tmp_path):
    host, _identity, _channel = make_host(tmp_path)
    name = _old_profile(host)
    store = _Store(_Profile(name, "aut_old"))
    _install(monkeypatch, store, authorize_error=DomainError("oauth_authorization_timeout", "Synthetic.", status=408))

    with pytest.raises(DomainError):
        await authorization.authorize_resident_profile(host.path, project_ref=PROJECT, replace_card=True)

    assert store.events == [f"authorize:{name}.replacement"]
    assert store.rows == {name: _Profile(name, "aut_old")}


@pytest.mark.asyncio
async def test_a_refused_revoke_keeps_both_cards_and_says_so(monkeypatch, tmp_path):
    host, _identity, _channel = make_host(tmp_path)
    name = _old_profile(host)
    store = _Store(_Profile(name, "aut_old"))
    _install(monkeypatch, store, revoke_error=DomainError("temporarily_unavailable", "Synthetic.", status=503))

    with pytest.raises(DomainError) as refused:
        await authorization.authorize_resident_profile(host.path, project_ref=PROJECT, replace_card=True)

    assert refused.value.code == "work_resident_replacement_staged_old_card_kept"
    assert store.rows[name].access_id == "aut_old" and store.rows[f"{name}.replacement"].access_id == "aut_new"
