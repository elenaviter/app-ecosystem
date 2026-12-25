"""An agent renews its key many times a day. Only the first renewal past a day writes a new Card version.

The keys only name the Card, and every use of either reads it live. So a Card that a renewal left as it was
still ends both keys when it ends, and still rules them when it changes.
"""
from __future__ import annotations

import asyncio
import dataclasses
import time

import pytest

from connection_hub.delegated_credentials import automation_access
from connection_hub.delegated_credentials.cards.model import CARD_STATE_REVOKED
from connection_hub.delegated_credentials.cards.service import CardConflict
from connection_hub.delegated_credentials.oauth.store import REFRESH_TTL_SECONDS, GrantStore
from test_managed_grants import _connections
from test_oauth_dcr_client_independence import CONCRETE_RESOURCE, GRANTOR, _GrantStore, _Persistence, _service
from test_oauth_postgres_authority_store import _capped_store, _drop

HOUR, DAY = 3600, 24 * 3600
START = 1_800_000_000


class _CountingPersistence(_Persistence):
    def __init__(self) -> None:
        super().__init__()
        self.writes = 0

    async def persist(self, authority, handles, **kwargs):
        await super().persist(authority, handles, **kwargs)
        self.writes += 1


@pytest.fixture
def clock(monkeypatch):
    moment = {"now": START}
    monkeypatch.setattr(automation_access.time, "time", lambda: float(moment["now"]))
    return moment


def _world(life=REFRESH_TTL_SECONDS):
    grants, cards = _GrantStore({}), _CountingPersistence()
    grants.refresh_ttl = life
    return _service(grants, cards, connections=_connections(managed=None)), cards


async def _approve(service, **changes):
    return await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic",
        scopes=["app:read"], operations=["item.read"], resource=CONCRETE_RESOURCE, **changes)


async def _renew(service, **changes):
    return await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic",
        resource=CONCRETE_RESOURCE, **changes)


@pytest.mark.asyncio
async def test_hourly_renewals_write_one_version_a_day_and_never_a_later_end(clock) -> None:
    service, cards = _world()
    card = await _approve(service)
    changes = []
    async def notify(*_args, **kwargs):
        changes.append(kwargs["action"])
    service.notify_change = notify
    writes = {}
    for hour in range(1, 73):
        clock["now"] = START + hour * HOUR
        before = cards.writes
        renewed = await _renew(service)
        writes[hour] = cards.writes - before
        stored = cards.cards[card.access_id][0]
        assert (renewed.access_id, renewed.card_revision, renewed.expires_at) == (
            card.access_id, stored.card_revision, stored.expires_at)
        full = clock["now"] + REFRESH_TTL_SECONDS
        assert full - DAY < stored.expires_at <= full, hour
    assert [hour for hour, count in writes.items() if count] == [24, 48, 72]
    assert changes == ["granted"] * 3, "a renewal that changes nothing tells nobody"


@pytest.mark.asyncio
async def test_a_card_with_a_short_life_is_still_prolonged_by_use(clock) -> None:
    service, _ = _world(life=8 * HOUR)
    await _approve(service)
    for hour in range(1, 40):
        clock["now"] = START + hour * HOUR
        renewed = await _renew(service)
        assert renewed.expires_at > clock["now"] + 6 * HOUR, hour


@pytest.mark.asyncio
async def test_a_real_change_right_after_such_a_renewal_is_written(clock) -> None:
    service, cards = _world()
    card = await _approve(service)
    clock["now"] += HOUR
    held = await _renew(service)
    assert held.card_revision == card.card_revision

    clock["now"] += HOUR
    changed = await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic",
        scopes=["app:read"], operations=["item.read"], resource=CONCRETE_RESOURCE, client_label="New name",
        replace_authority=True)
    assert changed.card_revision == card.card_revision + 1
    clock["now"] += HOUR
    after = await _renew(service)
    assert (after.card_revision, after.label) == (changed.card_revision, changed.label)
    assert cards.writes == 2


@pytest.mark.asyncio
async def test_two_renewals_at_the_same_moment_both_succeed(clock) -> None:
    service, cards = _world()
    card = await _approve(service)
    clock["now"] += HOUR
    both = await asyncio.gather(_renew(service), _renew(service))
    assert [one.card_revision for one in both] == [card.card_revision] * 2 and cards.writes == 1


@pytest.mark.asyncio
async def test_an_ended_card_is_never_renewed_by_the_short_way(clock) -> None:
    service, cards = _world()
    card = await _approve(service)
    authority, handles = cards.cards[card.access_id]
    cards.cards[card.access_id] = (dataclasses.replace(authority, state=CARD_STATE_REVOKED), handles)
    clock["now"] += HOUR
    before = cards.writes
    try:
        renewed = await _renew(service)
    except CardConflict:
        renewed = None
    assert renewed is None or cards.writes == before + 1, "an ended Card came back without a decision"


@pytest.mark.asyncio
async def test_a_card_with_a_policy_of_its_own_is_asked_every_time(clock) -> None:
    service, cards = _world()
    await _approve(service)
    asked = []

    async def gate(*_args, **_kwargs):
        asked.append(1)
        async def decide() -> None:
            return None
        return decide, None

    service._enlisted_gate = gate
    async def guarded(authority, handles, *, before_commit, **kwargs):
        await before_commit()
        await _CountingPersistence.persist(cards, authority, handles, **kwargs)
    cards.persist_guarded = guarded
    clock["now"] += HOUR
    await _renew(service)
    assert len(asked) == 1, "one renewal is one decision"
    assert cards.writes == 2


@pytest.mark.asyncio
async def test_a_card_that_keeps_the_key_itself_is_always_written(clock) -> None:
    service, cards = _world()
    await _approve(service, access_token="access-0", refresh_token="refresh-0")
    for number in (1, 2):
        clock["now"] += HOUR
        await _renew(service, access_token=f"access-{number}", refresh_token=f"refresh-{number}")
        stored = next(iter(cards.cards.values()))[1]
        assert stored.refresh_token == f"refresh-{number}", "the new key was lost"


@pytest.mark.asyncio
async def test_both_keys_of_a_renewal_without_a_version_end_with_the_card() -> None:
    """The proof the change rests on, against a real PostgreSQL: renew, no version, end the Card, both refused."""
    pool, store = await _capped_store()
    try:
        facade = GrantStore(object(), tenant=store.tenant, project=store.project, authority_store=store)
        cards = _CountingPersistence()
        service = _service(facade, cards, connections=_connections(managed=None))
        card = await _approve(service)
        key = await facade.create_refresh_token(client_id="dcr-synthetic", sub=GRANTOR, scopes=["app:read"],
            registry_access_id=card.access_id, card_kind=card.card_kind)
        assert key

        # As the token route does it: the refresh key moves on, the access key is bound, the Card is recorded.
        limits = await service.card_credential_limits(card.access_id, grantor_subject=GRANTOR)
        key = await facade.rotate_refresh_token(key, expires_at_cap=limits[0], card_incarnation=limits[1])
        assert key
        await facade.bind_access_grant("access-key", ["item.read"], 600, registry_access_id=card.access_id)
        renewed = await _renew(service, access_token="access-key", refresh_token=key)
        assert renewed.card_revision == card.card_revision and cards.writes == 1, "this renewal wrote no version"
        assert await facade.get_access_grant("access-key")

        ended = await service.revoke_access({"user_id": GRANTOR, "sub": GRANTOR}, access_id=card.access_id)
        assert ended.get("ok") is True, ended
        assert await service.card_credential_limits(card.access_id, grantor_subject=GRANTOR) is None
        assert not await facade.get_access_grant("access-key"), "the access key outlived its Card"
        assert not await facade.rotate_refresh_token(key), "the refresh key outlived its Card"
    finally:
        await _drop(pool, store)
