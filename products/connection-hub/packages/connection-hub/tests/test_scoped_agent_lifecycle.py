"""W1060: an agent's further projects each have their own Card.

The first project keeps the agent's own Card, linked and unlinked as today
(``attach_agent`` / ``detach_agent``). For each further project the owner
consents to a new Card, and the owner's own link, ``attach_scoped_agent``,
binds it under that project's Control P and stamps P's project as its scope.
Leaving that project ends the Card (``revoke_scoped_agent``), and when the
owner leaves the project every Card scoped to it ends in the same decision.
"""

from __future__ import annotations

import dataclasses

import pytest

from connection_hub.delegated_credentials.agent_lifecycle_plan import (
    AGENT_ATTACH_SCOPED_OPERATION, AGENT_REVOKE_SCOPED_OPERATION, ATTACH_AGENT, ATTACH_SCOPED_AGENT,
    AUDIT_KEY, DETACH_AGENT, REVOKE_REPLACED_AGENT, REVOKE_SCOPED_AGENT,
)
from connection_hub.delegated_credentials.agent_launch_consent import ROTATE_SHARED, fingerprint_account
from connection_hub.delegated_credentials.automation_access import AutomationAccessService
from connection_hub.delegated_credentials.card_lifecycle_plan import plan_card_lifecycle
from connection_hub.delegated_credentials.card_succession import SucceedingCard, may_attach_for_owner
from connection_hub.delegated_credentials.cards.card_group import validate_group_candidate
from connection_hub.delegated_credentials.cards.lifecycle_plan_operation import UPDATE_STEPS, plan_steps
from connection_hub.delegated_credentials.cards.model import (
    CARD_STATE_ACTIVE, CARD_STATE_REVOKED, CardAuthority, ControlCardBinding,
)
from connection_hub.delegated_credentials.cards.resolver import CardUnavailable
from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.delegated_credentials.project_authorization import (
    PROJECT_AGENT_CARD_ATTACH_SCOPED, PROJECT_AGENT_CARD_REVOKE_SCOPED, PROJECT_PERSON_CONTROL_OPERATIONS,
    LifecyclePlanAuthorization, LifecyclePlanAuthorizationRequest, ProjectAuthorizationDecision,
    ProjectControlLocator,
)
from connection_hub.delegated_credentials.project_identity_lifecycle import new_project_person_my_card
from test_w578_card_lifecycle_plan import CREATOR, PROJECT, REQUEST, TARGET, _c, _Host, _p

OTHER_PROJECT = "work:project:another"
FAR = 4_000_000_000
AGENT_STEPS = {ATTACH_AGENT, DETACH_AGENT, ATTACH_SCOPED_AGENT, REVOKE_SCOPED_AGENT, REVOKE_REPLACED_AGENT}


def _card(access_id: str, *, owner: str = TARGET, scope: str = "", bound_under=None, **changes) -> CardAuthority:
    card = CardAuthority(access_id=access_id, client_id="synthetic-client-" + access_id, grantor_subject=owner,
                         delegate_subject="integration:synthetic-worker", source="oauth",
                         card_kind="automation", card_revision=2, expires_at=FAR, scope_ref=scope)
    if bound_under is not None:
        card = dataclasses.replace(card, card_revision=3, control_card=ControlCardBinding(
            control_id=bound_under.access_id, issuer_ref=bound_under.issuer_ref,
            issuer_kind=bound_under.issuer_kind, issuer_label=bound_under.issuer_label,
            manage_url=bound_under.manage_url, control_revision=bound_under.card_revision,
            holder_subject=bound_under.grantor_subject))
    return dataclasses.replace(card, **changes) if changes else card


def _step(kind: str, card: CardAuthority, parent: CardAuthority | None = None) -> dict:
    value = {"kind": kind, "target_subject": "card:" + card.access_id, "access_id": card.access_id,
             "subject_hash": subject_hash_for(card.grantor_subject), "original_revision": 0}
    if kind in {ATTACH_AGENT, ATTACH_SCOPED_AGENT}:
        value["parent"] = {"access_id": parent.access_id, "holder_subject": parent.grantor_subject}
    return value


def _remove(card: CardAuthority) -> dict:
    return {"kind": "remove_person", "target_subject": TARGET, "access_id": card.access_id,
            "subject_hash": subject_hash_for(card.grantor_subject), "original_revision": card.card_revision}


async def _plan(host, updates, parent, *, actor: str):
    steps = plan_steps([], updates)
    request = LifecyclePlanAuthorizationRequest(actor_subject=actor, project_ref=PROJECT, request_id=REQUEST,
                                                request_digest="a" * 64, steps=steps)
    locator = ProjectControlLocator(parent.access_id, parent.grantor_subject)
    authorization = LifecyclePlanAuthorization(request=request, decisions=tuple(
        (step.ref, ProjectAuthorizationDecision.allow(
            request.step_request(step), delegable_grants=("work:admin",), platform_admin=True,
            project_control=locator if raw["kind"] in AGENT_STEPS else None))
        for step, raw in zip(steps, updates)))
    return await plan_card_lifecycle(host, project_ref=PROJECT, creations=[], updates=updates,
                                     actor_subject=actor, actor_kind="caller", request_id=REQUEST,
                                     authorization=authorization)


def _refused(result, code: str) -> None:
    assert result["ok"] is False and result["error"] == code, result


def _members(result) -> dict:
    return {member["access_id"]: member for member in result["plan"]["candidate_value"]["cards"]}


def test_the_steps_have_their_own_project_operations():
    assert UPDATE_STEPS[ATTACH_SCOPED_AGENT] == AGENT_ATTACH_SCOPED_OPERATION == PROJECT_AGENT_CARD_ATTACH_SCOPED
    assert UPDATE_STEPS[REVOKE_SCOPED_AGENT] == AGENT_REVOKE_SCOPED_OPERATION == PROJECT_AGENT_CARD_REVOKE_SCOPED
    assert {PROJECT_AGENT_CARD_ATTACH_SCOPED, PROJECT_AGENT_CARD_REVOKE_SCOPED} <= PROJECT_PERSON_CONTROL_OPERATIONS


@pytest.mark.asyncio
async def test_the_owner_links_a_further_project_with_a_new_card_and_stamps_its_scope():
    p = _p()
    first = _card("first-card", bound_under=_p())  # the agent's own Card, already in a first project
    new = _card("new-card")
    result = await _plan(_Host(p, first, new), [_step(ATTACH_SCOPED_AGENT, new, p)], p, actor=TARGET)
    assert result["ok"] is True, result
    member = _members(result)[new.access_id]
    assert member["action"] == "attach"
    linked = CardAuthority.from_mapping(member["candidate"])
    assert linked.scope_ref == PROJECT and linked.control_card.control_id == p.access_id
    assert linked.state == CARD_STATE_ACTIVE and linked.card_revision == new.card_revision + 1
    assert linked.provenance[AUDIT_KEY]["action"] == ATTACH_SCOPED_AGENT
    assert first.access_id not in _members(result)  # linking a second project leaves the first Card unchanged
    validate_group_candidate(result["plan"]["candidate_value"], reads=result["plan"]["reads"])


@pytest.mark.asyncio
async def test_only_the_cards_owner_may_link_a_further_project():
    p = _p()
    new = _card("new-card")
    _refused(await _plan(_Host(p, new), [_step(ATTACH_SCOPED_AGENT, new, p)], p, actor=CREATOR), "agent_plan_scoped_actor_not_owner")


# A Card that a succession gave may be bound by the one who asked for it, on the owner's permission for that act.

STUDIO = {"machine": "studio", "runtime": "claude-code", "account_fingerprint": fingerprint_account("a@example.test")}


class _Succession(_Host):
    """A host whose stores hold one given Card and the owner's permission; each test takes one ground away."""

    def __init__(self, *cards, given=None, consent=None, actions=("run", ROTATE_SHARED), expires_at=None):
        super().__init__(*cards)
        self.given = SucceedingCard(**{"access_id": "new-card", "project_ref": PROJECT, "owner_subject": TARGET, **STUDIO,
                                       **(given or {})})
        self.consent = {"scope": {"machines": ["studio"], "accounts": [{"runtime": "claude-code", "account": "a@example.test"}],
                                  "actions": list(actions), "capacity": 1, "expires_at": expires_at}} \
            if consent is None else consent
        self.asked = []

    async def may_attach_succeeding_card(self, *, card, project_ref):
        return await may_attach_for_owner(self, self, card=card, project_ref=project_ref)

    async def given_card(self, *, access_id):
        return self.given if self.given.access_id == access_id else None

    async def read(self, *, project_ref, owner_subject):
        self.asked.append((project_ref, owner_subject))
        return self.consent or None


def _agent_card(access_id="new-card", **changes):
    return _card(access_id, **{"card_kind": "agent", **changes})


async def _bind(host, card, *, actor=CREATOR):
    p = _p()
    host.cards = type(host.cards)(p, card)
    return await _plan(host, [_step(ATTACH_SCOPED_AGENT, card, p)], p, actor=actor)


@pytest.mark.parametrize("ground", [
    {"consent": {}}, {"consent": {"scope": None}},                                   # never given, or withdrawn
    {"actions": ("run", "approve", "link")}, {"actions": ("run", "hand_over")},      # a permission for other acts
    {"expires_at": "2020-01-01T00:00:00+00:00"},
    {"given": {"access_id": "another-card"}},                                        # not a Card a succession gave
    {"given": {"project_ref": OTHER_PROJECT}}, {"given": {"owner_subject": CREATOR}},
    {"given": {"machine": "laptop"}}, {"given": {"runtime": "codex"}}, {"given": {"account_fingerprint": "f" * 64}},
])
@pytest.mark.asyncio
async def test_another_actor_is_refused_when_one_ground_is_missing(ground):
    card = _agent_card()
    _refused(await _bind(_Succession(card, **ground), card), "agent_plan_scoped_actor_not_owner")


@pytest.mark.parametrize("change, code", [
    ({"card_kind": "automation"}, "agent_plan_scoped_actor_not_owner"),
    ({"bound_under": _p()}, "agent_plan_scoped_card_not_new"),
    ({"scope": PROJECT}, "agent_plan_scoped_card_not_new"),
    ({"provenance": {AUDIT_KEY: {"action": ATTACH_SCOPED_AGENT}}}, "agent_plan_scoped_card_not_new"),
])
@pytest.mark.asyncio
async def test_a_given_card_is_bound_only_while_it_is_new(change, code):
    card = _agent_card(**change)
    _refused(await _bind(_Succession(card), card), code)


@pytest.mark.asyncio
async def test_a_given_card_is_bound_once_and_only_by_the_step_for_a_further_project():
    p, card = _p(), _agent_card()
    host = _Succession(card)
    result = await _bind(host, card)
    assert result["ok"] is True, result
    linked = CardAuthority.from_mapping(_members(result)[card.access_id]["candidate"])
    assert (linked.scope_ref, linked.control_card.control_id, linked.state) == (PROJECT, p.access_id, CARD_STATE_ACTIVE)
    assert linked.resource_grants == card.resource_grants and linked.grantor_subject == TARGET
    assert linked.provenance[AUDIT_KEY]["actor_subject"] == CREATOR, "who bound it stays on the Card"
    assert host.asked == [(PROJECT, TARGET)]
    _refused(await _bind(host, linked), "agent_plan_scoped_card_not_new")
    ended = dataclasses.replace(linked, control_card=None, state=CARD_STATE_REVOKED)
    assert (await _bind(host, ended))["ok"] is False, "nor again after it left"


@pytest.mark.asyncio
async def test_a_ground_that_cannot_be_read_is_no_ground():
    service = AutomationAccessService.__new__(AutomationAccessService)
    card = _agent_card()
    assert await service.may_attach_succeeding_card(card=card, project_ref=PROJECT) is False, "nothing is bound"
    stores = _Succession(card)
    service.bind_card_succession(claims=stores, consents=stores)
    assert await service.may_attach_succeeding_card(card=card, project_ref=PROJECT) is True

    async def broken(**_):
        raise RuntimeError("the database")
    stores.read = broken
    with pytest.raises(CardUnavailable):
        await service.may_attach_succeeding_card(card=card, project_ref=PROJECT)
    host = _Succession(card)
    host.may_attach_succeeding_card = service.may_attach_succeeding_card
    result = await _bind(host, card)
    assert result["ok"] is False and "plan" not in result, result


@pytest.mark.asyncio
async def test_the_owner_needs_no_succession_and_is_not_asked_for_one():
    card = _agent_card()
    host = _Succession(card, consent={})
    assert (await _bind(host, card, actor=TARGET))["ok"] is True and host.asked == []


@pytest.mark.parametrize("card", [
    _card("bound-card", bound_under=_p()),
    _card("scoped-card", scope=OTHER_PROJECT),
    _card("once-linked", provenance={AUDIT_KEY: {"action": "detach_agent"}}),
])
@pytest.mark.asyncio
async def test_a_further_project_needs_a_new_card_of_the_owners_consent(card):
    p = _p()
    _refused(await _plan(_Host(p, card), [_step(ATTACH_SCOPED_AGENT, card, p)], p, actor=TARGET), "agent_plan_scoped_card_not_new")


@pytest.mark.asyncio
async def test_the_first_project_keeps_todays_unscoped_link():
    p = _p()
    own = _card("own-card")
    result = await _plan(_Host(p, own), [_step(ATTACH_AGENT, own, p)], p, actor=CREATOR)
    linked = CardAuthority.from_mapping(_members(result)[own.access_id]["candidate"])
    assert linked.scope_ref == "" and linked.control_card.control_id == p.access_id


@pytest.mark.parametrize("kind", [ATTACH_AGENT, DETACH_AGENT, REVOKE_REPLACED_AGENT])
@pytest.mark.asyncio
async def test_a_scoped_card_is_never_merely_linked_unlinked_or_replaced(kind):
    p = _p()
    scoped = _card("scoped-card", scope=PROJECT, bound_under=p)
    _refused(await _plan(_Host(p, scoped), [_step(kind, scoped, p)], p, actor=TARGET), "agent_plan_scoped_card_step_invalid")


@pytest.mark.asyncio
async def test_leaving_a_further_project_ends_its_card():
    p = _p()
    scoped = _card("scoped-card", scope=PROJECT, bound_under=p)
    result = await _plan(_Host(p, scoped), [_step(REVOKE_SCOPED_AGENT, scoped)], p, actor=CREATOR)
    assert result["ok"] is True, result
    member = _members(result)[scoped.access_id]
    ended = CardAuthority.from_mapping(member["candidate"])
    assert member["action"] == "revoke"
    assert ended.state == CARD_STATE_REVOKED and ended.control_card is None and ended.scope_ref == PROJECT


@pytest.mark.parametrize("card", [_card("own-card", bound_under=_p()), _card("other-scope", scope=OTHER_PROJECT)])
@pytest.mark.asyncio
async def test_only_a_card_scoped_to_this_project_is_ended_by_leaving_it(card):
    p = _p()
    _refused(await _plan(_Host(p, card), [_step(REVOKE_SCOPED_AGENT, card)], p, actor=CREATOR), "agent_plan_scoped_card_scope_mismatch")


@pytest.mark.asyncio
async def test_a_repeated_unlink_of_an_ended_scoped_card_is_already_applied():
    p = _p()
    ended = _card("scoped-card", scope=PROJECT, state=CARD_STATE_REVOKED)
    _refused(await _plan(_Host(p, ended), [_step(REVOKE_SCOPED_AGENT, ended)], p, actor=CREATOR), "card_plan_already_applied")


def _person_with_agents():
    p = _p()
    c = _c(p)
    my = new_project_person_my_card(control_card=c, now=100)
    scoped = _card("scoped-here", scope=PROJECT, bound_under=p)
    elsewhere = _card("scoped-elsewhere", scope=OTHER_PROJECT)
    return p, c, my, scoped, elsewhere


@pytest.mark.asyncio
async def test_the_owner_leaving_ends_every_card_scoped_to_the_project_in_the_same_decision():
    p, c, my, scoped, elsewhere = _person_with_agents()
    host = _Host(p, c, my, scoped, elsewhere)
    result = await _plan(host, [_remove(c), _remove(my), _step(REVOKE_SCOPED_AGENT, scoped)], p, actor=CREATOR)
    assert result["ok"] is True, result
    members = _members(result)
    assert set(members) == {c.access_id, my.access_id, scoped.access_id}
    assert all(member["action"] == "revoke" for member in members.values())
    assert elsewhere.access_id not in members  # a Card scoped to another project is untouched


@pytest.mark.asyncio
async def test_the_owner_leaving_without_ending_a_card_scoped_to_the_project_is_refused():
    p, c, my, scoped, elsewhere = _person_with_agents()
    host = _Host(p, c, my, scoped, elsewhere)
    _refused(await _plan(host, [_remove(c), _remove(my)], p, actor=CREATOR), "card_plan_remove_person_agents_incomplete")


@pytest.mark.asyncio
async def test_a_removal_is_unchanged_when_the_person_has_no_scoped_card_here():
    p, c, my, _scoped, elsewhere = _person_with_agents()
    first = _card("first-card", bound_under=p)  # their first project's own Card: the host detaches it
    result = await _plan(_Host(p, c, my, elsewhere, first), [_remove(c), _remove(my)], p, actor=CREATOR)
    assert result["ok"] is True, result
    assert set(_members(result)) == {c.access_id, my.access_id}


# The Card's credentials end with it. The OAuth refresh grant (SDK routes, refresh_token) and the
# bearer guard's live-grant admission both resolve the caller through resolve_live_grant_card, which
# reads the live Card from the store; a revoked Card resolves to nothing, so neither serves it.

async def _served(monkeypatch, store, card):
    from connection_hub.delegated_credentials import live_grant
    from test_w1055_revoke_replaced_agent import _DurableOnlyCache

    monkeypatch.setattr(live_grant, "DelegatedCardRuntimeCache", _DurableOnlyCache)
    return await live_grant.resolve_live_grant_card(
        None, tenant="t", project="p", access_id=card.access_id, expected_client_id=card.client_id,
        expected_grantor_subject=card.grantor_subject, expected_delegate_subject=card.delegate_subject,
        card_store=store)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["committed", "aborted"])
async def test_after_leaving_the_scoped_card_serves_no_credential_and_the_others_still_do(
        tmp_path, monkeypatch, decision):
    from datetime import datetime, timezone

    from connection_hub.delegated_credentials.cards import transaction_store as tx
    from connection_hub.delegated_credentials.cards.service import DelegatedCardService
    from connection_hub.delegated_credentials.cards.store import BundleStorageDelegatedCardStore
    from test_card_transaction_store import Decisions
    from test_w1055_revoke_replaced_agent import _RecordingCache, _Reservations, _mutation_lock

    p = _p()
    store = BundleStorageDelegatedCardStore(tmp_path)
    decisions = Decisions()
    tx.bind_transaction_decisions(store, decisions)
    reservations = _Reservations()
    tx.bind_catalog_reservations(store, reservations)
    service = DelegatedCardService(store=store, cache=_RecordingCache(), mutation_lock=_mutation_lock)
    base = _card("base-card", card_revision=1)                                   # the agent's own Card
    scoped = _card("scoped-here", scope=PROJECT, bound_under=p, card_revision=1)  # this project's Card
    other = _card("scoped-elsewhere", scope=OTHER_PROJECT, card_revision=1)      # another project's Card
    for card in (p, base, scoped, other):
        await service.commit(card, subject_hash=subject_hash_for(card.grantor_subject), expected_revision=0, now=100)
    for card in (base, scoped, other):
        assert (await _served(monkeypatch, store, card)).access_id == card.access_id

    result = await _plan(_Host(p, base, scoped, other), [_step(REVOKE_SCOPED_AGENT, scoped)], p, actor=CREATOR)
    assert result["ok"] is True, result
    plan = result["plan"]
    members = [(member["subject_hash"], scoped, CardAuthority.from_mapping(member["candidate"]), member["action"])
               for member in plan["candidate_value"]["cards"]]
    group_id, intent = "e" * 64, "f" * 64
    staged = await service.stage_group_transaction(
        transaction_id=group_id, intent_digest=intent, participant="project", members=members,
        now=datetime.fromtimestamp(100, timezone.utc), reads=plan["reads"], catalog=plan["catalog_digest"])
    assert staged["staged"] is True, staged
    decisions.recorded[group_id] = decision
    decided = await service.decide_group_transaction(transaction_id=group_id, intent_digest=intent,
                                                     decision=decision, now=100)
    assert decided["state"] == decision
    if decision == "committed":
        assert await _served(monkeypatch, store, scoped) is None
    else:
        assert (await _served(monkeypatch, store, scoped)).access_id == scoped.access_id
    assert (await _served(monkeypatch, store, base)).access_id == base.access_id
    assert (await _served(monkeypatch, store, other)).access_id == other.access_id
    assert not reservations.held
