"""A refresh rotation finds its Card by the id it carries, not by reading every Card its owner ever had.

An agent refreshes every hour. The identity search reads all of the owner's current Cards, revoked ones
included, so the cost of one refresh grew with the number of the owner's agents.
"""

from __future__ import annotations

import dataclasses

import pytest

from connection_hub.delegated_credentials.automation_access import AutomationAccessService, record_from_card
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_AGENT, CARD_KIND_AUTOMATION, CARD_KIND_CONNECTOR
from test_credentialless_card_persistence import OWNER, _Handles, _agent, _persistence
from test_w676_card_identity_without_handles import _ListingStore, _oauth_card


class _CountingStore(_ListingStore):
    def __init__(self, authorities, **kwargs):
        super().__init__(authorities, **kwargs)
        self.read: list[str] = []
        self.listings = 0

    async def list_card_ids(self, *, subject_hash: str):
        self.listings += 1
        return await super().list_card_ids(subject_hash=subject_hash)

    async def read_current_authority(self, *, subject_hash: str, access_id: str, consult_decision: bool = True):
        self.read.append(access_id)
        return await super().read_current_authority(subject_hash=subject_hash, access_id=access_id,
                                                    consult_decision=consult_decision)


def _service(*, others: int = 20, extra=(), unreadable=()):
    base, oauth = _agent(), _oauth_card()
    cards = [oauth, *extra] + [
        dataclasses.replace(base, access_id=f"agent-card-{index:02d}", client_id=f"kdcube-agent:app:{index:02d}")
        for index in range(others)
    ]
    authorities = {card.access_id: card for card in cards}
    persistence = _persistence(authorities, _Handles({}))
    store = _CountingStore(authorities, unreadable=unreadable)
    persistence._store = store  # type: ignore[attr-defined]
    service = AutomationAccessService(redis=object(), tenant="tenant-a", project="project-a", config=None,
                                      grant_store=object(), card_persistence=persistence)
    return service, store, oauth


async def _identity(service, oauth, **changes):
    asked = {"grantor_subject": OWNER, "client_id": oauth.client_id, "card_kind": CARD_KIND_AUTOMATION,
             "entry_resource": "", "refreshed_access_id": oauth.access_id, **changes}
    return await service.resolve_card_identity(**asked)


@pytest.mark.asyncio
async def test_a_refresh_reads_only_its_own_card_and_answers_as_the_search_does():
    service, store, oauth = _service()
    refreshed = await _identity(service, oauth)
    assert store.read == [oauth.access_id] and store.listings == 0
    assert refreshed == await _identity(service, oauth, refreshed_access_id="")
    assert store.listings == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"client_id": "dcr-client-2"},
    {"card_kind": CARD_KIND_AGENT},
    {"refreshed_access_id": "no-such-card"},
    {"refreshed_access_id": "agent-card-00"},
])
async def test_an_id_that_does_not_match_its_stored_tuple_leaves_the_answer_to_the_search(changes):
    service, store, oauth = _service()
    asked = await _identity(service, oauth, **changes)
    assert store.listings == 1
    searched = await _identity(service, oauth, **{**changes, "refreshed_access_id": ""})
    assert asked == searched


@pytest.mark.asyncio
async def test_another_owners_card_id_is_not_used():
    service, store, oauth = _service()
    asked = await _identity(service, oauth, grantor_subject="another-owner")
    assert store.listings == 1
    assert asked.get("existing") is not True


@pytest.mark.asyncio
async def test_its_own_unreadable_card_refuses_the_refresh_and_another_card_does_not():
    service, _, oauth = _service(unreadable=("oauth-card-1",))
    refused = await _identity(service, oauth)
    assert (refused["ok"], refused["error"], refused["retryable"]) == (False, "delegated_cards_unavailable", True)
    service, _, oauth = _service(unreadable=("agent-card-00",))
    assert (await _identity(service, oauth))["access_id"] == oauth.access_id


@pytest.mark.asyncio
async def test_a_consent_still_searches_every_card_and_refuses_a_collision():
    twin = dataclasses.replace(_oauth_card(), access_id="oauth-card-2")
    service, store, oauth = _service(extra=(twin,))

    async def committed_revision(access_id, *, grantor_subject):
        return oauth.card_revision

    async def load_record(access_id, *, grantor_subject):
        return record_from_card(oauth)

    service._committed_revision = committed_revision
    service._load_record = load_record
    grant = {"grantor_subject": OWNER, "client_id": oauth.client_id, "scopes": ["messages:read"],
             "access_id": oauth.access_id, "card_kind": CARD_KIND_AUTOMATION}
    from connection_hub.delegated_credentials.cards.service import CardConflict
    with pytest.raises(CardConflict, match="card_identity_collision"):
        await service._oauth_grant_record(**grant, replace_authority=True)
    assert store.listings == 1
    record, *_ = await service._oauth_grant_record(**grant, replace_authority=False)
    assert record.access_id == oauth.access_id
    assert store.listings == 1 and store.read[-1] == oauth.access_id


@pytest.mark.asyncio
async def test_a_connector_refresh_never_uses_a_card_of_another_entry_resource():
    first = dataclasses.replace(_oauth_card(), access_id="connector-card-1", client_id="dcr-connector",
                                card_kind=CARD_KIND_CONNECTOR, entry_resource="https://hub.example/mcp/first")
    second = dataclasses.replace(first, access_id="connector-card-2", entry_resource="https://hub.example/mcp/second")
    service, store, oauth = _service(extra=(first, second))
    asked = {"client_id": first.client_id, "card_kind": CARD_KIND_CONNECTOR, "refreshed_access_id": first.access_id}

    own = await _identity(service, oauth, **asked, entry_resource=first.entry_resource)
    assert own["access_id"] == first.access_id and store.listings == 0

    other = await _identity(service, oauth, **asked, entry_resource=second.entry_resource)
    assert other["access_id"] == second.access_id and store.listings == 1
