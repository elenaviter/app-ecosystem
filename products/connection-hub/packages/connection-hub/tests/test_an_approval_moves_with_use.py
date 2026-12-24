"""An approval moves with use: an agent in use is never asked again, and a long time off asks once.

Every renewal writes the end again, as now plus the refresh life (180 days): the key family's end
in the authority store, and the Card's end in the registry. No renewal writes a fixed end. So:

- an agent in use passes its 180th and its 400th day without a new approval;
- an agent switched off for up to 180 days comes back by itself;
- switched off for longer, it is refused, and one new approval starts it again;
- a revocation, which is what an unlink and a retirement do, ends it at the very next call.

The key store compares with the database clock, so its tests move the clock by moving every stored
instant of the family back: that is what the database sees when that much time has passed. The Card
test moves the clock the Card writer reads.
"""
from __future__ import annotations

import time

import pytest

from connection_hub.delegated_credentials import automation_access
from connection_hub.delegated_credentials.oauth.authority_schema import (
    TABLE_ACCESS_BINDINGS,
    TABLE_FAMILIES,
    TABLE_REFRESH_GENERATIONS,
)
from connection_hub.delegated_credentials.oauth.store import REFRESH_TTL_SECONDS, GrantStore
from test_managed_grants import _connections
from test_oauth_dcr_client_independence import (
    CONCRETE_RESOURCE,
    GRANTOR,
    _GrantStore,
    _Persistence,
    _service,
)
from test_oauth_postgres_authority_store import _capped_store, _drop, _family

DAY = 24 * 3600
LIFE_DAYS = 180
# The days an agent in use renews on, its 180th and 400th among them; no gap reaches the life.
DAYS_IN_USE = (1, 90, 179, 180, 300, 399, 400)


def test_the_refresh_life_is_180_days_and_the_facade_uses_it() -> None:
    assert REFRESH_TTL_SECONDS == LIFE_DAYS * DAY
    assert GrantStore(object(), tenant="t", project="p").refresh_ttl == REFRESH_TTL_SECONDS


async def _days_pass(pool, store, days: int) -> None:
    """Move every stored instant of the families back by ``days``: the clock moved forward."""
    shift = f"- ({int(days)} * interval '1 day')"
    async with pool.acquire() as connection:
        await connection.execute(
            f"""UPDATE {store.schema}.{TABLE_FAMILIES}
                SET created_at = created_at {shift}, updated_at = updated_at {shift},
                    expires_at = expires_at {shift}, cap_expires_at = cap_expires_at {shift}"""
        )
        await connection.execute(
            f"""UPDATE {store.schema}.{TABLE_REFRESH_GENERATIONS}
                SET created_at = created_at {shift}, expires_at = expires_at {shift},
                    consumed_at = consumed_at {shift}, revoked_at = revoked_at {shift}"""
        )


async def _approved(store) -> tuple[GrantStore, str]:
    """One approval, issued the way the token route issues it, with the default refresh life."""
    facade = GrantStore(object(), tenant=store.tenant, project=store.project, authority_store=store)
    token = await facade.create_refresh_token(
        client_id="client-1", sub="user-1", scopes=[], registry_access_id="aut_card",
        card_kind="automation")
    assert token
    return facade, token


@pytest.mark.asyncio
async def test_an_agent_in_use_passes_its_180th_and_400th_day_without_an_approval() -> None:
    pool, store = await _capped_store()
    try:
        facade, token = await _approved(store)
        day = 0
        for renewal_day in DAYS_IN_USE:
            await _days_pass(pool, store, renewal_day - day)
            day = renewal_day
            token = await facade.rotate_refresh_token(token)
            assert token, f"the renewal on day {day} was refused"
            family, generation = await _family(pool, store)
            # The end moved to a full life from this renewal, and nothing fixed it.
            assert family["cap"] is None, f"day {day}: a renewal wrote a fixed end"
            assert abs(family["expires_at"] - (int(time.time()) + REFRESH_TTL_SECONDS)) <= 5, day
            assert generation["expires_at"] == family["expires_at"]
        assert day == 400
    finally:
        await _drop(pool, store)


@pytest.mark.asyncio
async def test_off_for_179_days_comes_back_and_181_days_off_asks_once() -> None:
    pool, store = await _capped_store()
    try:
        facade, token = await _approved(store)
        await _days_pass(pool, store, LIFE_DAYS - 1)
        token = await facade.rotate_refresh_token(token)
        assert token, "off for 179 days, the agent must come back by itself"

        await _days_pass(pool, store, LIFE_DAYS + 1)
        assert await facade.rotate_refresh_token(token) is None, "181 days off must ask"
        # The refusal changes nothing: the old key stays refused, no new key appears.
        assert await facade.rotate_refresh_token(token) is None
        _, generation = await _family(pool, store)
        assert generation["state"] == "active"

        # One new approval, and the agent runs on by itself again.
        _, fresh = await _approved(store)
        await _days_pass(pool, store, LIFE_DAYS - 1)
        assert await facade.rotate_refresh_token(fresh), "after one approval no second ask"
        assert await facade.rotate_refresh_token(token) is None
    finally:
        await _drop(pool, store)


@pytest.mark.asyncio
async def test_a_revocation_ends_it_at_the_very_next_call() -> None:
    pool, store = await _capped_store()
    try:
        facade, token = await _approved(store)
        await store.bind_access_grant(
            "access-bearer", {"registry_access_id": "aut_card", "operations": ["search"]}, ttl_seconds=600)
        await _days_pass(pool, store, 30)
        token = await facade.rotate_refresh_token(token)
        assert token

        # Mid-life, long before any end: what an unlink or a retirement calls.
        assert await store.revoke_card_credentials("aut_card") is True
        assert await facade.rotate_refresh_token(token) is None
        async with pool.acquire() as connection:
            access_state = await connection.fetchval(
                f"SELECT state FROM {store.schema}.{TABLE_ACCESS_BINDINGS}"
                " WHERE registry_access_id = 'aut_card'")
        assert access_state == "revoked"
    finally:
        await _drop(pool, store)


@pytest.mark.asyncio
async def test_the_cards_end_moves_with_every_renewal(monkeypatch) -> None:
    clock = {"now": 1_800_000_000}
    monkeypatch.setattr(automation_access.time, "time", lambda: float(clock["now"]))
    grant_store = _GrantStore({})
    grant_store.refresh_ttl = REFRESH_TTL_SECONDS
    service = _service(grant_store, _Persistence(), connections=_connections(managed=None))
    approved_at = clock["now"]
    card = await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic",
        scopes=["app:read"], operations=["item.read"], resource=CONCRETE_RESOURCE)
    assert card is not None and card.expires_at == approved_at + REFRESH_TTL_SECONDS

    for renewal_day in DAYS_IN_USE:
        clock["now"] = approved_at + renewal_day * DAY
        renewed = await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic",
            resource=CONCRETE_RESOURCE)
        assert renewed is not None and renewed.access_id == card.access_id
        assert renewed.expires_at == clock["now"] + REFRESH_TTL_SECONDS, renewal_day
        assert renewed.last_issued_at == clock["now"], renewal_day
        assert renewed.expires_at > clock["now"], f"day {renewal_day}: the Card reads as ended"


@pytest.mark.asyncio
async def test_an_end_a_person_chose_does_not_outlast_the_next_renewal(monkeypatch) -> None:
    """Why ``card_succession`` carries no end over. When this fails, a Card can have an end that lasts: carry it over."""
    clock = {"now": 1_800_000_000}
    monkeypatch.setattr(automation_access.time, "time", lambda: float(clock["now"]))
    grant_store = _GrantStore({})
    grant_store.refresh_ttl = REFRESH_TTL_SECONDS
    service = _service(grant_store, _Persistence(), connections=_connections(managed=None))
    card = await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic",
        scopes=["app:read"], operations=["item.read"], resource=CONCRETE_RESOURCE)

    async def extended(_access_id, _ttl):
        return True
    monkeypatch.setattr(grant_store, "extend_card_credentials", extended, raising=False)
    answer = await service.renew_access({"user_id": GRANTOR}, access_id=card.access_id, mode="prolong", ttl_seconds=DAY)
    assert answer.get("ok") is True, answer
    chosen = await service._load_record(card.access_id, grantor_subject=GRANTOR)
    assert chosen.expires_at == clock["now"] + DAY

    clock["now"] += DAY // 2
    renewed = await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic",
        resource=CONCRETE_RESOURCE)
    assert (renewed.access_id, renewed.expires_at) == (card.access_id, clock["now"] + REFRESH_TTL_SECONDS)
