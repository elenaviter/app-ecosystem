"""``agent_grant.check`` narrows an agent's call to the conversation it names, verified in KDCube's registry.

On this path (the named-service relay and the in-process grant check) there
is no Card bearer to pair a turn token with: the caller is the
platform-carried actor. A call made in a conversation names the conversation
and its turn; on every call the Hub checks in the registry that the
conversation is the Card grantor's, of the Card's application, not being
deleted, and that the turn is its live turn, then narrows the Card to the
conversation's slice. A missing slice is seeded exactly as at turn start. A
call outside any conversation gets the Card's defaults within its Control. A
refusal never falls back to the Card's wider authority.
"""

from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.cards.identity import resident_application
from connection_hub.delegated_credentials.slices.store import BundleStorageConversationSliceStore
from connection_hub.delegated_credentials.slices.turn_operation import seed_selection_of
from connection_hub.delegated_credentials.slices.turns import TurnRefused, TurnTokens, card_generation_of
from connection_hub.named_service_admission import (
    NamedServiceAdmissionResolutionError,
    evaluate_resolved_hub_state,
    native_agent_selector,
    validate_relay_selector,
)
from test_agent_capability_control_sync import AGENT, APPLICATION, OWNER, _policy_with_named_operations
from test_descriptor_agent_consent import POST, READ, _consent, _consent_world
from test_turn_token import Registry

KEY = b"g" * 32
TURN = {"conversation_id": "c1", "turn_id": "t1"}


async def _world(tmp_path, *, registry=None):
    service, store, _decisions, resident, _, _, _ = await _consent_world(tmp_path)
    consented = await _consent(service, resident)
    assert consented["ok"], consented
    slices = BundleStorageConversationSliceStore(store._root)
    service.bind_conversation_slices(slices, TurnTokens(KEY))
    service.bind_conversation_registry(registry or Registry(owner=OWNER, application=APPLICATION))
    return service, resident, slices


async def _check(service, resident, operation, **turn):
    return await service.agent_namespace_grant_state(grantor_subject=OWNER, client_id=resident.client_id,
                                                     namespace="slack", operation=operation, **turn)


async def _narrow_to_read(service, conversation="c1"):
    narrowed = await service.update_conversation_selection(
        {"user_id": OWNER}, application=APPLICATION, agent_id=AGENT, conversation_id=conversation,
        selected_capabilities=_policy_with_named_operations(READ))
    assert narrowed["ok"], narrowed


@pytest.mark.asyncio
async def test_a_conversation_call_is_narrowed_to_its_slice(tmp_path) -> None:
    service, resident, _slices = await _world(tmp_path)
    assert (await _check(service, resident, POST, **TURN))["granted"] is True
    await _narrow_to_read(service)
    allowed = await _check(service, resident, READ, **TURN)
    assert allowed["granted"] is True and allowed["conversation_verified"] == "registry"
    refused = await _check(service, resident, POST, **TURN)
    assert refused["granted"] is False and "turn_error" not in refused
    # Another conversation of the same Card keeps its own slice.
    assert (await _check(service, resident, POST, conversation_id="c2", turn_id="t9"))["granted"] is True


@pytest.mark.asyncio
async def test_a_missing_slice_is_seeded_as_at_turn_start(tmp_path) -> None:
    service, resident, slices = await _world(tmp_path)
    assert (await _check(service, resident, READ, **TURN))["granted"] is True
    seeded = await slices.read(grantor_subject=OWNER, card_access_id=resident.access_id, conversation_id="c1")
    current = service._load_record_any_state
    loaded = await current(resident.access_id, grantor_subject=OWNER)
    from connection_hub.delegated_credentials.automation_access import card_authority_from_record

    card = card_authority_from_record(loaded[0])
    assert seeded.selection == seed_selection_of(card)
    assert seeded.card_generation == card_generation_of(card)
    # The turn operation then reuses that slice instead of seeding another.
    answer = await service.begin_agent_turn({"user_id": OWNER}, application=APPLICATION, agent_id=AGENT,
                                            conversation_id="c1", turn_id="t1")
    assert answer["ok"] and answer["slice_revision"] == seeded.slice_revision


@pytest.mark.parametrize("registry, reason, retryable", [
    (Registry(owner=OWNER, application=APPLICATION, alive=False), "turn_not_alive", False),
    (Registry(owner="someone-else", application=APPLICATION), "conversation_not_owned", False),
    (Registry(owner=OWNER, application="other@1-0"), "conversation_application_mismatch", False),
    (Registry(owner=None, application=APPLICATION), "conversation_not_owned", False),
    (Registry(owner=OWNER, application=APPLICATION, fail=True), "conversation_registry_unavailable", True),
])
@pytest.mark.asyncio
async def test_the_registry_decides_every_conversation_call(tmp_path, registry, reason, retryable) -> None:
    service, resident, _slices = await _world(tmp_path, registry=registry)
    state = await _check(service, resident, READ, **TURN)
    assert state["granted"] is False and state["turn_error"] == reason and state["retryable"] is retryable
    denial = evaluate_resolved_hub_state(selector={"client_id": resident.client_id, **TURN}, state=state)
    assert not denial.allowed and denial.denial["error"]["code"] == reason
    assert denial.denial["status"] == (503 if retryable else 403)


@pytest.mark.asyncio
async def test_a_turn_that_ends_closes_the_conversations_calls(tmp_path) -> None:
    registry = Registry(owner=OWNER, application=APPLICATION)
    service, resident, _slices = await _world(tmp_path, registry=registry)
    assert (await _check(service, resident, READ, **TURN))["granted"] is True
    registry.alive = False
    assert (await _check(service, resident, READ, **TURN))["turn_error"] == "turn_not_alive"


@pytest.mark.asyncio
async def test_naming_one_id_without_the_other_or_without_a_registry_is_refused(tmp_path) -> None:
    service, resident, _slices = await _world(tmp_path)
    for turn in ({"conversation_id": "c1"}, {"turn_id": "t1"}):
        state = await _check(service, resident, READ, **turn)
        assert state["turn_error"] == "conversation_turn_incomplete" and state["retryable"] is False
    service.bind_conversation_registry(None)
    state = await _check(service, resident, READ, **TURN)
    assert state["turn_error"] == "conversation_registry_unavailable" and state["retryable"] is True


@pytest.mark.asyncio
async def test_a_call_outside_any_conversation_gets_the_cards_defaults_not_a_conversations(tmp_path) -> None:
    service, resident, _slices = await _world(tmp_path)
    await _check(service, resident, READ, **TURN)
    await _narrow_to_read(service)
    # The owner's consent made POST one of the Card's defaults; a conversation's narrowing stays its own.
    assert (await _check(service, resident, READ))["granted"] is True
    outside = await _check(service, resident, POST)
    assert outside["granted"] is True and "conversation_verified" not in outside


def test_the_audit_names_the_conversation_turn_and_how_it_was_verified() -> None:
    selector = native_agent_selector(source_bundle_id=APPLICATION, source_agent_id=AGENT, client_id="client-1",
                                     grantor_user_id=OWNER, **TURN)
    evaluation = evaluate_resolved_hub_state(selector=selector, state={
        "granted": True, "resource": "r", "access_id": "aut_1", "conversation_verified": "registry"})
    assert evaluation.audit["conversation_id"] == "c1" and evaluation.audit["turn_id"] == "t1"
    assert evaluation.audit["conversation_verified"] == "registry"
    assert "turn_token" not in selector


def test_a_relayed_selector_names_both_ids_and_only_for_an_agent() -> None:
    actor = {"user_id": OWNER, "source_bundle_id": APPLICATION, "source_agent_id": AGENT}
    complete = native_agent_selector(source_bundle_id=APPLICATION, source_agent_id=AGENT, client_id="client-1",
                                     grantor_user_id=OWNER, **TURN)
    validate_relay_selector(complete, actor=actor)
    for broken in ({**complete, "turn_id": ""}, {**complete, "conversation_id": ""},
                   {**complete, "delegated_kind": "bearer_card", "access_id": "aut_1"}):
        with pytest.raises(NamedServiceAdmissionResolutionError):
            validate_relay_selector(broken, actor=actor)


def test_the_resident_application_comes_from_the_agents_client_id() -> None:
    assert resident_application("kdcube-agent:app@1-0:main") == "app@1-0"
    assert resident_application("kdcube-agent:app@1-0:team:lead") == "app@1-0"
    for other in ("automation:abc", "kdcube-agent:app@1-0", ""):
        assert resident_application(other) == ""


@pytest.mark.asyncio
async def test_a_gateway_per_call_token_expires_for_good_a_renewable_one_does_not(tmp_path) -> None:
    service, resident, _slices = await _world(tmp_path)
    for mode, retryable in (("per_call", False), ("renew", True)):
        answer = await service.begin_agent_turn({"user_id": OWNER}, application=APPLICATION, agent_id=AGENT,
                                                conversation_id=f"c-{mode}", turn_id="t1", mode=mode)
        assert answer["ok"], answer
        claims = TurnTokens(KEY).verify(answer["turn_token"], card_access_id=resident.access_id, now=0,
                                        card_generation=card_generation_of(resident))
        with pytest.raises(TurnRefused) as expired:
            TurnTokens(KEY).verify(answer["turn_token"], card_access_id=resident.access_id, now=claims.expires_at,
                                   card_generation=card_generation_of(resident))
        assert expired.value.reason == "turn_token_expired" and expired.value.retryable is retryable
