"""W2032: an agent leaves one project in one step, ``remove_agent``; the Hub picks what that means for its Card.

The operator, 18 Dec 2026 20:27Z, on the board trying ``revoke_scoped_agent`` and then, refused, ``detach_agent``:
"the only what this operation must require is the logged in user. what is teh second way? what is the first way?"
The project host names only the agent's Card and the project. Connection Hub reads the Card it holds: a Card scoped
to this project ends (W1060's revoke), the agent's own unscoped Card is detached (W639), and a Card scoped to
another project is refused. The host never guesses the Card's kind and never sends a step it expects refused.
"""

from __future__ import annotations

import pytest

from connection_hub.delegated_credentials.agent_lifecycle_plan import (
    AGENT_REMOVE_OPERATION, AUDIT_KEY, REMOVE_AGENT,
)
from connection_hub.delegated_credentials.card_lifecycle_plan import plan_card_lifecycle
from connection_hub.delegated_credentials.cards.card_group import validate_group_candidate
from connection_hub.delegated_credentials.cards.lifecycle_plan_operation import UPDATE_STEPS, plan_steps
from connection_hub.delegated_credentials.cards.model import CARD_STATE_ACTIVE, CARD_STATE_REVOKED, CardAuthority
from connection_hub.delegated_credentials.project_authorization import (
    PROJECT_AGENT_CARD_REMOVE, PROJECT_PERSON_CONTROL_OPERATIONS, LifecyclePlanAuthorization,
    LifecyclePlanAuthorizationRequest, ProjectAuthorizationDecision, ProjectControlLocator,
)
from test_scoped_agent_lifecycle import (
    AGENT_STEPS, OTHER_PROJECT, _card, _members, _person_with_agents, _refused, _remove, _step,
)
from test_w578_card_lifecycle_plan import CREATOR, PROJECT, REQUEST, _Host, _p


async def _plan(host, updates, parent, *, actor: str = CREATOR):
    steps = plan_steps([], updates)
    request = LifecyclePlanAuthorizationRequest(actor_subject=actor, project_ref=PROJECT, request_id=REQUEST,
                                                request_digest="a" * 64, steps=steps)
    locator = ProjectControlLocator(parent.access_id, parent.grantor_subject)
    authorization = LifecyclePlanAuthorization(request=request, decisions=tuple(
        (step.ref, ProjectAuthorizationDecision.allow(
            request.step_request(step), delegable_grants=("work:admin",), platform_admin=True,
            project_control=locator if raw["kind"] in AGENT_STEPS | {REMOVE_AGENT} else None))
        for step, raw in zip(steps, updates)))
    return await plan_card_lifecycle(host, project_ref=PROJECT, creations=[], updates=updates,
                                     actor_subject=actor, actor_kind="caller", request_id=REQUEST,
                                     authorization=authorization)


def test_remove_agent_has_its_own_project_operation():
    assert UPDATE_STEPS[REMOVE_AGENT] == AGENT_REMOVE_OPERATION == PROJECT_AGENT_CARD_REMOVE
    assert PROJECT_AGENT_CARD_REMOVE in PROJECT_PERSON_CONTROL_OPERATIONS


@pytest.mark.asyncio
async def test_a_card_scoped_to_this_project_ends():
    p = _p()
    scoped = _card("scoped-card", scope=PROJECT, bound_under=p)
    result = await _plan(_Host(p, scoped), [_step(REMOVE_AGENT, scoped)], p)
    assert result["ok"] is True, result
    member = _members(result)[scoped.access_id]
    ended = CardAuthority.from_mapping(member["candidate"])
    assert member["action"] == "revoke"
    assert ended.state == CARD_STATE_REVOKED and ended.control_card is None and ended.scope_ref == PROJECT
    validate_group_candidate(result["plan"]["candidate_value"], reads=result["plan"]["reads"])


@pytest.mark.asyncio
async def test_the_agents_own_unscoped_card_is_detached_and_stays_live():
    p = _p()
    own = _card("own-card", bound_under=p)
    result = await _plan(_Host(p, own), [_step(REMOVE_AGENT, own)], p)
    assert result["ok"] is True, result
    member = _members(result)[own.access_id]
    detached = CardAuthority.from_mapping(member["candidate"])
    assert member["action"] == "detach"
    assert detached.state == CARD_STATE_ACTIVE and detached.control_card is None and detached.scope_ref == ""
    assert detached.provenance[AUDIT_KEY]["action"] == "detach_agent"
    validate_group_candidate(result["plan"]["candidate_value"], reads=result["plan"]["reads"])


@pytest.mark.asyncio
async def test_a_card_scoped_to_another_project_is_refused():
    p = _p()
    elsewhere = _card("other-scope", scope=OTHER_PROJECT)  # the model forbids binding it under this P
    _refused(await _plan(_Host(p, elsewhere), [_step(REMOVE_AGENT, elsewhere)], p),
             "agent_plan_scoped_card_scope_mismatch")


@pytest.mark.asyncio
async def test_a_repeated_removal_of_an_ended_scoped_card_is_already_applied():
    p = _p()
    ended = _card("scoped-card", scope=PROJECT, state=CARD_STATE_REVOKED)
    _refused(await _plan(_Host(p, ended), [_step(REMOVE_AGENT, ended)], p), "card_plan_already_applied")


@pytest.mark.asyncio
async def test_an_own_card_not_bound_here_is_refused_as_before():
    p = _p()
    loose = _card("loose-card")  # unscoped and bound nowhere: nothing to remove from this project
    result = await _plan(_Host(p, loose), [_step(REMOVE_AGENT, loose)], p)
    assert result["ok"] is False, result


@pytest.mark.asyncio
async def test_a_persons_removal_accepts_remove_agent_for_their_scoped_card():
    p, c, my, scoped, elsewhere = _person_with_agents()
    result = await _plan(_Host(p, c, my, scoped, elsewhere), [_remove(c), _remove(my), _step(REMOVE_AGENT, scoped)],
                         p)
    assert result["ok"] is True, result
    members = _members(result)
    assert set(members) == {c.access_id, my.access_id, scoped.access_id}
    assert all(member["action"] == "revoke" for member in members.values())


@pytest.mark.asyncio
async def test_a_persons_removal_with_remove_agent_for_their_own_card_still_needs_the_scoped_one():
    p, c, my, scoped, elsewhere = _person_with_agents()
    first = _card("first-card", bound_under=p)
    _refused(await _plan(_Host(p, c, my, scoped, elsewhere, first), [_remove(c), _remove(my),
                                                                    _step(REMOVE_AGENT, first)], p),
             "card_plan_remove_person_agents_incomplete")
