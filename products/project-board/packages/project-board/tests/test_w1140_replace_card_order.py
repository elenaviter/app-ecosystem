"""--replace-card never revokes the old Card before its replacement is secured (W1140).

4 Dec 2026, 12:35-12:37Z: the coordinator's --replace-card disconnected its old Card first; Connection Hub refused
the retirement (card_transactions_direct_write_refused, a Card under Card transactions) and the Card was left broken
with no replacement. Now the new Card is authorized under a staging profile first, and only then is the old Card
ended: revoked directly where Connection Hub accepts that, otherwise forgotten on this machine and left to the
board's Card transaction, which revokes it when the relay publishes the new Card.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from project_board.client import authorization
from project_board.contract.errors import DomainError

from test_worker_device_authorization import _probe


@dataclass(frozen=True)
class _Profile:
    name: str
    access_id: str
    endpoint: str = "https://runtime.example.test/mcp"
    auth_type: str = "oauth"
    credential_ref: str = ""


class _Store:
    def __init__(self, *profiles: _Profile) -> None:
        self.rows = {p.name: p for p in profiles}
        self.events: list[str] = []

    def get(self, name):
        return self.rows.get(name)

    def add(self, profile):
        if profile.name in self.rows:
            raise RuntimeError("profile_exists")
        self.rows[profile.name] = profile
        self.events.append(f"add:{profile.name}")

    def remove(self, name):
        self.events.append(f"remove:{name}")
        return self.rows.pop(name)


def _services(monkeypatch, store, *, revoke_error=None, authorize_error=None):
    import connection_hub.caller.services as caller_services

    async def authorize(*, name, **_kwargs):
        store.events.append(f"authorize:{name}")
        if authorize_error is not None:
            raise authorize_error
        profile = _Profile(name=name, access_id="aut_new", credential_ref="cred-new")
        store.add(profile)
        return SimpleNamespace(profile=profile, probe=_probe())

    async def disconnect(name, *, force=False):
        store.events.append(f"revoke:{name}")
        if revoke_error is not None:
            raise revoke_error
        store.rows.pop(name)

    def forget(name, *, force=False, server_card_revoked=False, access_id=None):
        store.events.append(f"forget_local:{name}:{access_id}")
        assert server_card_revoked and access_id == store.rows[name].access_id
        return store.rows.pop(name)

    services = SimpleNamespace(
        profiles=store,
        oauth_profile_sessions=SimpleNamespace(authorize=authorize),
        profile_service=SimpleNamespace(disconnect=AsyncMock(side_effect=disconnect), remove=forget),
    )
    monkeypatch.setattr(caller_services, "build_caller_services", lambda **_kwargs: services)
    return services


@pytest.fixture
def host(monkeypatch, tmp_path):
    from test_worker_device_authorization import _channel, _config

    monkeypatch.setattr(authorization.HostRelayConfig, "load", lambda _path: _config(tmp_path))
    monkeypatch.setattr(authorization, "_matching_channel", lambda _config, _name: _channel())


@pytest.mark.asyncio
async def test_the_replacement_is_secured_before_the_old_card_is_revoked(monkeypatch, host):
    store = _Store(_Profile("w", "aut_old", credential_ref="cred-old"))
    _services(monkeypatch, store)

    response = await authorization.authorize_worker_profile("host.json", profile_name="w", replace_card=True)

    assert store.events.index("authorize:w.replacement") < store.events.index("revoke:w")
    assert store.rows["w"].access_id == "aut_new" and store.rows["w"].credential_ref == "cred-new"
    assert "w.replacement" not in store.rows
    assert response["previous_card_end"] == authorization.OLD_CARD_REVOKED
    assert response["previous_access_id"] == "aut_old" and response["profile"]["access_id"] == "aut_new"


@pytest.mark.asyncio
async def test_a_card_under_card_transactions_is_left_to_the_board_and_never_written_directly_again(monkeypatch, host):
    store = _Store(_Profile("w", "aut_old"))
    refusal = DomainError("temporarily_unavailable", "Synthetic: the Hub refused the retirement.", status=503)
    _services(monkeypatch, store, revoke_error=refusal)

    response = await authorization.authorize_worker_profile("host.json", profile_name="w", replace_card=True)

    assert store.events[:2] == ["authorize:w.replacement", "add:w.replacement"]
    assert "forget_local:w:aut_old" in store.events
    assert store.rows["w"].access_id == "aut_new"
    assert response["previous_card_end"] == authorization.OLD_CARD_LEFT_TO_BOARD
    assert "Card transaction" in response["message"] and "aut_old" in response["message"]


@pytest.mark.asyncio
async def test_a_replacement_that_is_not_approved_leaves_the_old_card_untouched(monkeypatch, host):
    store = _Store(_Profile("w", "aut_old"))
    services = _services(monkeypatch, store,
                         authorize_error=DomainError("oauth_authorization_timeout", "Synthetic.", status=408))

    with pytest.raises(DomainError):
        await authorization.authorize_worker_profile("host.json", profile_name="w", replace_card=True)

    services.profile_service.disconnect.assert_not_awaited()
    assert store.rows == {"w": _Profile("w", "aut_old")}


@pytest.mark.asyncio
async def test_a_replacement_staged_earlier_is_never_overwritten(monkeypatch, host):
    store = _Store(_Profile("w", "aut_old"), _Profile("w.replacement", "aut_staged"))
    services = _services(monkeypatch, store)

    with pytest.raises(DomainError) as refused:
        await authorization.authorize_worker_profile("host.json", profile_name="w", replace_card=True)

    assert refused.value.code == "work_relay_replacement_already_staged"
    services.profile_service.disconnect.assert_not_awaited()
    assert set(store.rows) == {"w", "w.replacement"} and store.events == []


@pytest.mark.asyncio
async def test_already_connected_is_the_hubs_answer_after_a_live_refresh(monkeypatch, host):
    store = _Store(_Profile("w", "aut_old"))
    services = _services(monkeypatch, store)
    calls: list[str] = []

    async def refresh(name):
        calls.append(f"refresh:{name}")
        return "fresh"

    async def probe(name):
        calls.append(f"probe:{name}")
        return _probe()

    services.oauth_profile_sessions.refresh_access_token = refresh
    services.profile_service.probe_profile = probe

    response = await authorization.authorize_worker_profile("host.json", profile_name="w")

    assert calls == ["refresh:w", "probe:w"]
    assert response["authorization_action"] == "already_authorized"


@pytest.mark.asyncio
async def test_a_grant_the_hub_refuses_is_not_reported_connected(monkeypatch, host):
    store = _Store(_Profile("w", "aut_old"))
    services = _services(monkeypatch, store)

    async def refresh(_name):
        raise DomainError("temporarily_unavailable", "Synthetic: Hub down.", status=503)

    services.oauth_profile_sessions.refresh_access_token = refresh
    services.profile_service.probe_profile = AsyncMock()

    with pytest.raises(DomainError) as refused:
        await authorization.authorize_worker_profile("host.json", profile_name="w")

    assert refused.value.code == "work_relay_profile_reauthorization_required"
    assert refused.value.details["cause"] == "temporarily_unavailable"
    services.profile_service.probe_profile.assert_not_awaited()
    assert store.rows == {"w": _Profile("w", "aut_old")}
