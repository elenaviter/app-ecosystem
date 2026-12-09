"""The picker learns which permitted operations the Agent Card does not hold yet.

``allowed_unselected`` says only that the Card's selection leaves a capability
out. Turning on an operation the Card's own grants do not cover asks the user
to approve it on the Agent Card first, so the synchronization answer names
those operations (``card_uncovered``) and the picker can say so before the user
selects one.
"""

from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.agent_capability_policy import CAPABILITY_NOT_ALLOWED
from test_descriptor_agent_consent import POST, READ, _consent, _consent_world, _sync_arguments
from test_agent_capability_control_sync import NAMED_RESOURCE, OWNER


@pytest.mark.asyncio
async def test_an_operation_the_card_does_not_hold_is_named_until_it_is_approved(tmp_path) -> None:
    service, _store, _decisions, resident, _, _, _ = await _consent_world(tmp_path)
    answer = await service.sync_agent_capability_control({"user_id": OWNER}, **_sync_arguments())
    assert answer["ok"], answer
    # The Control allows both; the Card holds only READ.
    assert answer["card_uncovered"] == {"named_service_operations": {f"slack/{POST}": NAMED_RESOURCE}}

    consented = await _consent(service, resident)
    assert consented["ok"], consented
    answer = await service.sync_agent_capability_control({"user_id": OWNER}, **_sync_arguments())
    assert answer["ok"], answer
    assert answer["card_uncovered"] == {}


@pytest.mark.asyncio
async def test_an_operation_outside_the_control_is_not_named_as_needing_approval(tmp_path) -> None:
    """Not permitted is the administrator's: no approval of the user's can enable it."""
    service, _store, _decisions, _resident, _, _, _ = await _consent_world(tmp_path, allow_post=False)
    answer = await service.sync_agent_capability_control({"user_id": OWNER}, **_sync_arguments(allow_post=False))
    assert answer["ok"], answer
    assert f"slack/{POST}" not in answer["card_uncovered"].get("named_service_operations", {})
    assert answer["states"]["named_service_operations"].get(f"slack/{POST}") in (None, CAPABILITY_NOT_ALLOWED)
