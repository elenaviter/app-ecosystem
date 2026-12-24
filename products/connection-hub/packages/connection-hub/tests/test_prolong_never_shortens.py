"""Prolong without a chosen lifetime never shortens an access; with one, the access ends then, whatever renews it.

Through the real coordinator, the real effect and a real PostgreSQL, for a Card that a project binds and one that none does.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import replace

import pytest

from connection_hub.delegated_credentials.automation_access import (
    ACCESS_SOURCE_OAUTH, DELEGATED_SESSION_MAX_TTL_SECONDS, record_from_card,
)
from connection_hub.delegated_credentials.cards import transaction_store as tx
from connection_hub.delegated_credentials.cards.card_participant import PARTICIPANT
from connection_hub.delegated_credentials.cards.effect_targets import CredentialLifetimeTarget
from connection_hub.delegated_credentials.cards.model import ControlCardBinding
from connection_hub.delegated_credentials.cards.participant_effects import ParticipantEffectApplier
from connection_hub.delegated_credentials.oauth.authority_schema import TABLE_ACCESS_BINDINGS, TABLE_FAMILIES
from connection_hub.delegated_credentials.oauth.store import REFRESH_TTL_SECONDS, GrantStoreUnavailable
from test_an_approval_moves_with_use import DAY, _approved, _days_pass
from test_caller_writer_gate import Policy, _registry
from test_card_coordinated_writes import _host, _visible
from test_card_service import SUBJECT_HASH
from test_managed_grants import _connections
from test_oauth_dcr_client_independence import CONCRETE_RESOURCE, GRANTOR, _GrantStore, _Persistence, _service
from test_oauth_postgres_authority_store import _capped_store, _drop, _family


class _World:
    """One connected app: its Card in the Card store, its credentials in PostgreSQL."""

    async def open(self, tmp_path, *, bound):
        self.pool, self.keys = await _capped_store()
        self.grants, self.token = await _approved(self.keys)
        self.host, self.cards, decisions, before, _ = await _host(tmp_path)
        begin = decisions.begin

        async def begin_another(draft, *, transaction_id=None, **kwargs):  # the stand-in gives each one the same id
            return await begin(draft, transaction_id=transaction_id or uuid.uuid4().hex * 2, **kwargs)
        decisions.begin = begin_another
        self.hub = self.host._card_coordinator[0].participants[PARTICIPANT]
        self.card = replace(
            before, card_revision=before.card_revision + 1, source=ACCESS_SOURCE_OAUTH,
            expires_at=int(time.time()) + REFRESH_TTL_SECONDS,
            control_card=ControlCardBinding(control_id="control-person", issuer_ref="work:project:one",
                                            issuer_kind="project", control_revision=2) if bound else None)
        await self.hub._service.commit(self.card, subject_hash=SUBJECT_HASH, expected_revision=before.card_revision,
                                       now=before.created_at)
        async with self.pool.acquire() as connection:
            await connection.execute(
                f"UPDATE {self.keys.schema}.{TABLE_FAMILIES} SET registry_access_id = $1", self.card.access_id)
        await self.keys.bind_access_grant("access", {"registry_access_id": self.card.access_id}, ttl_seconds=3600)
        self.host._store, self.host._caller_writers = self.grants, _registry(Policy(ttl=10**8))
        self.host._issuer_actor_subject, self.host._issuer_actor_subject_bound = "", False

        async def quiet(*_args, **_kwargs):
            return None

        async def receipt(transaction_id):
            return await tx.read_receipt(self.cards, transaction_id)
        self.host.notify_change = quiet
        self.hub._service.bind_effect_applier(ParticipantEffectApplier(
            read_receipt=receipt, targets={"credential_lifetime": CredentialLifetimeTarget(self.grants)}))
        return self

    async def prolong(self, ttl_seconds=None):
        held = await _visible(self.cards, self.card)
        return await self.host._prolong_access(
            {"sub": held.grantor_subject}, record=record_from_card(held), ttl_seconds=ttl_seconds)

    async def ends(self):
        family, generation = await _family(self.pool, self.keys, self.card.access_id)
        assert generation["expires_at"] == family["expires_at"]
        return family["expires_at"], family["cap"]

    async def access_ends(self):
        async with self.pool.acquire() as connection:
            return await connection.fetchval(
                f"SELECT extract(epoch FROM expires_at)::bigint FROM {self.keys.schema}.{TABLE_ACCESS_BINDINGS}")


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False])
async def test_without_a_chosen_lifetime_the_access_goes_on_with_use(tmp_path, bound):
    world = await _World().open(tmp_path, bound=bound)
    try:
        await _days_pass(world.pool, world.keys, 30)
        short = await world.access_ends()
        result = await world.prolong()
        assert result["ok"] is True, result
        usual = int(time.time()) + REFRESH_TTL_SECONDS
        card = (await _visible(world.cards, world.card)).expires_at
        assert card >= world.card.expires_at and abs(card - usual) <= 5
        assert await world.ends() == (card, None), "the credential ends with the Card, and nothing fixes that end"
        assert await world.access_ends() == short, "an access token stays short"

        for _ in range(3):
            await _days_pass(world.pool, world.keys, 100)
            world.token = await world.grants.rotate_refresh_token(world.token)
            assert world.token, "an app in use was cut off"
    finally:
        await _drop(world.pool, world.keys)


@pytest.mark.asyncio
async def test_a_chosen_lifetime_ends_the_access_and_the_next_press_frees_it(tmp_path):
    world = await _World().open(tmp_path, bound=False)
    try:
        assert (await world.prolong(2 * DAY))["ok"] is True
        card = (await _visible(world.cards, world.card)).expires_at
        assert abs(card - int(time.time()) - 2 * DAY) <= 5 and await world.ends() == (card, card)
        world.token = await world.grants.rotate_refresh_token(world.token)
        assert await world.ends() == (card, card), "a renewal doesn't move it"

        assert (await world.prolong())["ok"] is True
        end, fixed = await world.ends()
        assert fixed is None and abs(end - int(time.time()) - REFRESH_TTL_SECONDS) <= 5

        assert (await world.prolong(400 * DAY))["ok"] is True
        end, fixed = await world.ends()
        assert end == fixed and abs(end - int(time.time()) - DELEGATED_SESSION_MAX_TTL_SECONDS) <= 5
        await _days_pass(world.pool, world.keys, 8)
        assert await world.grants.rotate_refresh_token(world.token) is None, "and it does end then"
    finally:
        await _drop(world.pool, world.keys)


@pytest.mark.asyncio
async def test_without_the_coordinator_a_chosen_end_is_refused_not_promised(tmp_path):
    world = await _World().open(tmp_path, bound=False)
    try:
        world.host._card_coordinator, before = None, await world.ends()
        result = await world.prolong(2 * DAY)
        assert (result["ok"], result["error"]) == (False, "delegated_access_chosen_end_unsupported")
        assert "connections.card_transactions.enabled" in result["message"]
        assert await world.ends() == before and await _visible(world.cards, world.card) == world.card
        await _days_pass(world.pool, world.keys, 3)
        world.token = await world.grants.rotate_refresh_token(world.token)
        assert world.token and (await world.ends())[1] is None, "the app goes on as before"
    finally:
        await _drop(world.pool, world.keys)


@pytest.mark.asyncio
async def test_a_project_bound_card_gets_no_earlier_end(tmp_path):
    world = await _World().open(tmp_path, bound=True)
    try:
        before = await world.ends()
        result = await world.prolong(2 * DAY)
        assert (result["ok"], result["error"]) == (False, "caller_writer_prolong_shape_invalid")
        assert await world.ends() == before and await _visible(world.cards, world.card) == world.card
    finally:
        await _drop(world.pool, world.keys)


@pytest.mark.asyncio
async def test_after_a_renewal_the_card_shows_the_end_its_credential_has():
    grants, cards = _GrantStore({}), _Persistence()
    grants.refresh_ttl, ends, reads = REFRESH_TTL_SECONDS, {}, []

    async def fixed_end(access_id):
        reads.append(access_id)
        return ends.get(access_id)
    grants.card_credentials_fixed_end = fixed_end
    service = _service(grants, cards, connections=_connections(managed=None))

    async def renew():
        return await service.record_oauth_grant(
            grantor_subject=GRANTOR, client_id="dcr-synthetic", resource=CONCRETE_RESOURCE)
    card = await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic", scopes=["app:read"],
                                            operations=["item.read"], resource=CONCRETE_RESOURCE)
    assert (await renew()).card_revision == card.card_revision and reads == [], "an ordinary renewal reads nothing more"

    chosen = ends[card.access_id] = int(time.time()) + 2 * DAY
    authority, handles = cards.cards[card.access_id]
    cards.cards[card.access_id] = (replace(authority, expires_at=chosen), handles)
    renewed = await renew()
    assert (renewed.expires_at, renewed.card_revision) == (chosen, card.card_revision), "shown as it is, nothing written"

    cards.cards[card.access_id] = (replace(authority, expires_at=chosen + 100 * DAY), handles)
    renewed = await renew()
    assert (renewed.expires_at, renewed.card_revision) == (chosen, card.card_revision + 1), "a wrong one is put right"

    async def unavailable(_access_id):
        raise GrantStoreUnavailable("card_credentials.fixed_end")
    grants.card_credentials_fixed_end = unavailable
    assert await renew(), "a date that can't be read stops no renewal"
