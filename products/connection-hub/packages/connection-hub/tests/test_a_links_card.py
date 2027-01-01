"""The Card of a link is changed and renewed by its link alone: whoever knows its number, also its owner, can do neither."""

from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.named_service_policy import LOAN_CLIENT_PREFIX
from test_managed_grants import CONCRETE_RESOURCE, DECLARED_RESOURCE, GRANTOR, USER, _connections
from test_resident_profile_cards import MEMORIES, USER as CARDS_USER, _Harness
from test_oauth_dcr_client_independence import _GrantStore, _Persistence, _service


async def _service_with(client_id):
    service = _service(_GrantStore({}), _Persistence(), connections=_connections(managed=None))
    card = await service.record_oauth_grant(grantor_subject=GRANTOR, client_id=client_id, scopes=["app:read"],
                                            operations=["item.read"], resource=CONCRETE_RESOURCE, _application_write=True)
    return service, card.access_id


async def _tries(service, access_id):
    wider = {"resource_grants": {DECLARED_RESOURCE: ["app:read", "app:steward"]},
             "resource_operations": {DECLARED_RESOURCE: ["item.read", "item.steward"]}}
    return [await service.renew_access(USER, access_id=access_id),
            await service.add_operations(USER, access_id=access_id, operations=["item.steward"]),
            await service.update_access(USER, access_id=access_id, **wider)]


@pytest.mark.asyncio
async def test_no_call_that_takes_a_number_reaches_a_links_card():
    service, access_id = await _service_with(LOAN_CLIENT_PREFIX + "wall")
    before = await service._load_record(access_id, grantor_subject=GRANTOR)
    for answer in await _tries(service, access_id):
        assert answer["ok"] is False and answer["error"] == "delegated_access_not_found", answer
        assert "access_token" not in answer
    assert await service._load_record(access_id, grantor_subject=GRANTOR) == before


@pytest.mark.asyncio
async def test_the_same_calls_reach_any_other_card():
    service, access_id = await _service_with("dcr-synthetic")
    renewed, added, updated = await _tries(service, access_id)
    assert renewed.get("error") != "delegated_access_not_found"
    assert added["ok"] is True and updated["ok"] is True, (added, updated)


@pytest.mark.asyncio
async def test_a_link_still_renews_its_own_card(tmp_path):
    """As ``LoanCards.make`` does it once less than half of the time is left: it makes the Card anew under the same client."""
    harness = _Harness(tmp_path)
    made = [await harness.service.create_access(
        CARDS_USER, label="Loan", client_id=LOAN_CLIENT_PREFIX + "wall", merge_existing=False, ttl_seconds=3600, operations=["search"],
        resource_grants={MEMORIES: ["memories:read"]}, resource_operations={MEMORIES: ["search"]}) for _ in range(2)]
    assert [one.get("ok") for one in made] == [True, True], made
    first, second = (one["access_token"] for one in made)
    assert first and second and first != second
    by_number = await harness.service.renew_access(CARDS_USER, access_id=made[1]["access"]["access_id"], ttl_seconds=3600)
    assert by_number["ok"] is False and "access_token" not in by_number
