"""A key renewal names a Card that must still be active. Only a reviewed consent opens one again."""
from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.cards.model import CARD_STATE_REVOKED
from connection_hub.delegated_credentials.cards.persistence import DurableCardPersistence
from connection_hub.delegated_credentials.cards.resolver import CardUnavailable
from connection_hub.delegated_credentials.cards.service import CardConflict
from connection_hub.delegated_credentials.cards.store import BundleStorageDelegatedCardStore
from test_card_service import _Cache
from test_credentialless_card_persistence import _Handles
from test_managed_grants import _connections
from test_oauth_dcr_client_independence import CONCRETE_RESOURCE, GRANTOR, _GrantStore, _Persistence, _service

PERSON = {"user_id": GRANTOR, "sub": GRANTOR}


def _world():
    cards = _Persistence()
    return _service(_GrantStore({}), cards, connections=_connections(managed=None)), cards


async def _approve(service):
    return await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic",
        scopes=["app:read"], operations=["item.read"], resource=CONCRETE_RESOURCE, replace_authority=True)


async def _renew(service, card):
    return await service.record_oauth_grant(grantor_subject=GRANTOR, client_id="dcr-synthetic",
        scopes=["app:read"], resource=CONCRETE_RESOURCE, access_id=card.access_id)


@pytest.mark.asyncio
async def test_a_renewal_leaves_an_ended_card_ended_and_a_consent_opens_it_again() -> None:
    service, cards = _world()
    card = await _approve(service)
    assert (await service.revoke_access(PERSON, access_id=card.access_id))["ok"] is True
    ended = cards.cards[card.access_id]
    assert ended[0].state == CARD_STATE_REVOKED

    with pytest.raises(CardConflict) as refused:
        await _renew(service, card)

    assert refused.value.reason == "card_not_active"
    assert cards.cards[card.access_id] == ended
    again = await _approve(service)
    assert again.access_id == card.access_id
    assert (await _renew(service, again)).access_id == card.access_id


@pytest.mark.asyncio
async def test_a_renewal_that_cannot_read_the_card_changes_nothing_and_the_next_one_succeeds(monkeypatch) -> None:
    service, cards = _world()
    card = await _approve(service)
    before = cards.cards[card.access_id]

    async def unreadable(*_args, **_kwargs):
        raise CardUnavailable("cache_unavailable")

    with monkeypatch.context() as moment:
        moment.setattr(service, "_load_record", unreadable)
        with pytest.raises(CardConflict) as refused:
            await _renew(service, card)
    assert refused.value.reason == "cache_unavailable"  # why it could not be read, not that it ended
    assert cards.cards[card.access_id] == before

    renewed = await _renew(service, card)
    assert (renewed.operations, renewed.resource_grants) == (card.operations, card.resource_grants)
    assert cards.cards[card.access_id] == before  # within a day of the last write a renewal writes no version


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", [False, True])
async def test_a_renewal_that_cannot_read_the_revision_is_refused_by_the_card_store(tmp_path, monkeypatch, ended) -> None:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def mutation_lock(**_kwargs):
        yield

    # The real Card files and the real comparison of revisions at the write; only the serving copy is a stand-in.
    service, _ = _world()
    cards = DurableCardPersistence(redis=service._redis, tenant="tenant-a", project="project-a",
        card_store=BundleStorageDelegatedCardStore(tmp_path), mutation_lock=mutation_lock, credential_handles=_Handles())
    cards.card_service._cache = _Cache()
    service._persistence = cards
    card = await _approve(service)
    if ended:
        assert (await service.revoke_access(PERSON, access_id=card.access_id))["ok"] is True
    revision = await service._committed_revision(card.access_id, grantor_subject=GRANTOR)

    async def unreadable(*_args, **_kwargs):
        raise CardUnavailable("cache_unavailable")

    with monkeypatch.context() as moment:
        moment.setattr(service, "_committed_revision", unreadable)
        with pytest.raises(CardConflict):
            await _renew(service, card)
    assert await service._committed_revision(card.access_id, grantor_subject=GRANTOR) == revision
