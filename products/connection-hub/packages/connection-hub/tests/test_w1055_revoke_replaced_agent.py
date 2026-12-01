"""W1055: an agent's move to a new Card X ends its replaced Card Y in the same plan.

Problem Board moves an attending agent from Card Y to Card X with one lifecycle
PLAN: ``attach_agent`` X under the project Control P, and ``revoke_replaced_agent``
Y. The second step is one candidate on Y that both leaves P and ends Y. It is
accepted only in the plan that attaches a different Card of the same owner under
the same P; a Y that has already ended is a replay, never a refusal. A pb
worker's Card comes from the OAuth device flow (source "oauth"), so a refused
direct revoke of such a Card names the agent's unlink action (slice C).
"""

from __future__ import annotations

import dataclasses
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials import live_grant
from connection_hub.delegated_credentials.agent_lifecycle_plan import (
    AGENT_REVOKE_REPLACED_OPERATION, ATTACH_AGENT, REVOKE_REPLACED_AGENT, build_agent_lifecycle_update,
)
from connection_hub.delegated_credentials.card_lifecycle_plan import plan_card_lifecycle
from connection_hub.delegated_credentials.cards import transaction_store as tx
from connection_hub.delegated_credentials.cards.card_group import validate_group_candidate
from connection_hub.delegated_credentials.cards.lifecycle_plan_operation import UPDATE_STEPS, plan_steps
from connection_hub.delegated_credentials.cards.model import (
    CARD_STATE_ACTIVE, CARD_STATE_REVOKED, CardAuthority, ControlCardBinding,
)
from connection_hub.delegated_credentials.cards.service import DelegatedCardService, replace_state
from connection_hub.delegated_credentials.cards.store import BundleStorageDelegatedCardStore, subject_hash_for
from connection_hub.delegated_credentials.project_authorization import (
    PROJECT_AGENT_CARD_REVOKE_REPLACED, PROJECT_PERSON_CONTROL_OPERATIONS, LifecyclePlanAuthorization,
    LifecyclePlanAuthorizationRequest, ProjectAuthorizationDecision, ProjectControlLocator,
)
from service_foundation.coordination.durable_decision_log import DecisionRefused
from test_card_service import _Cache
from test_card_transaction_store import Decisions
from test_w638_agent_lifecycle_plan import ACTOR, OWNER, PROJECT, REQUEST, _Host, _parent

FAR = 4_000_000_000


def _card(access_id: str, worker: str, *, owner: str = OWNER, kind: str = "automation") -> CardAuthority:
    return CardAuthority(access_id=access_id, client_id="synthetic-client-" + access_id, grantor_subject=owner,
                         delegate_subject="integration:" + worker, source="oauth", card_kind=kind,
                         card_revision=3, expires_at=FAR)


def _bound(card: CardAuthority, parent: CardAuthority) -> CardAuthority:
    return dataclasses.replace(card, card_revision=card.card_revision + 1, control_card=ControlCardBinding(
        control_id=parent.access_id, issuer_ref=parent.issuer_ref, issuer_kind=parent.issuer_kind,
        issuer_label=parent.issuer_label, manage_url=parent.manage_url, control_revision=parent.card_revision,
        holder_subject=parent.grantor_subject))


def _old_and_new():
    p = _parent()
    y = _bound(_card("synthetic-old-card", "synthetic-worker"), p)
    x = _card("synthetic-new-card", "synthetic-worker")
    return p, y, x


def _attach(card: CardAuthority, parent: CardAuthority, **changes) -> dict:
    value = {"kind": ATTACH_AGENT, "target_subject": "card:" + card.access_id, "access_id": card.access_id,
             "subject_hash": subject_hash_for(card.grantor_subject), "original_revision": 0,
             "parent": {"access_id": parent.access_id, "holder_subject": parent.grantor_subject}}
    value.update(changes)
    return value


def _revoke(card: CardAuthority, **changes) -> dict:
    value = {"kind": REVOKE_REPLACED_AGENT, "target_subject": "card:" + card.access_id,
             "access_id": card.access_id, "subject_hash": subject_hash_for(card.grantor_subject),
             "original_revision": 0}
    value.update(changes)
    return value


def _authorization(updates, parent: CardAuthority) -> LifecyclePlanAuthorization:
    steps = plan_steps([], updates)
    request = LifecyclePlanAuthorizationRequest(actor_subject=ACTOR, project_ref=PROJECT, request_id=REQUEST,
                                                request_digest="a" * 64, steps=steps)
    locator = ProjectControlLocator(parent.access_id, parent.grantor_subject)
    return LifecyclePlanAuthorization(request=request, decisions=tuple(
        (step.ref, ProjectAuthorizationDecision.allow(request.step_request(step), project_control=locator))
        for step in steps))


async def _plan(host, updates, parent):
    return await plan_card_lifecycle(host, project_ref=PROJECT, creations=[], updates=updates,
                                     actor_subject=ACTOR, actor_kind="caller", request_id=REQUEST,
                                     authorization=_authorization(updates, parent))


def test_the_step_has_its_own_project_operation():
    assert AGENT_REVOKE_REPLACED_OPERATION == PROJECT_AGENT_CARD_REVOKE_REPLACED == "project.agent_card.revoke_replaced"
    assert UPDATE_STEPS[REVOKE_REPLACED_AGENT] == PROJECT_AGENT_CARD_REVOKE_REPLACED
    assert PROJECT_AGENT_CARD_REVOKE_REPLACED in PROJECT_PERSON_CONTROL_OPERATIONS
    p, y, x = _old_and_new()
    steps = plan_steps([], [_attach(x, p), _revoke(y)])
    assert [(step.ref, step.operation, step.target_subject) for step in steps] == [
        ("update:0", "project.agent_card.attach", "card:" + x.access_id),
        ("update:1", PROJECT_AGENT_CARD_REVOKE_REPLACED, "card:" + y.access_id)]


@pytest.mark.asyncio
async def test_a_replacement_attaches_x_and_ends_y_in_one_candidate():
    p, y, x = _old_and_new()
    result = await _plan(_Host(p, y, x), [_attach(x, p), _revoke(y)], p)
    assert result["ok"] is True, result
    members = {member["access_id"]: member for member in result["plan"]["candidate_value"]["cards"]}
    assert set(members) == {x.access_id, y.access_id}
    old = members[y.access_id]
    assert old["action"] == "revoke" and old["original_revision"] == y.card_revision
    ended = CardAuthority.from_mapping(old["candidate"])
    assert ended.state == CARD_STATE_REVOKED and ended.control_card is None
    assert ended.card_revision == y.card_revision + 1
    # Only the binding, the state, the revision and the audit move.
    for field in ("resource_grants", "resource_operations", "account_scope", "grantor_subject",
                  "delegate_subject", "client_id", "source", "card_kind", "expires_at"):
        assert getattr(ended, field) == getattr(y, field)
    audit = old["candidate"]["provenance"]["project_agent_lifecycle_plan_audit"]
    assert audit["action"] == REVOKE_REPLACED_AGENT and audit["before_revision"] == y.card_revision
    new = members[x.access_id]
    assert new["action"] == "attach" and new["original_revision"] == x.card_revision
    attached = CardAuthority.from_mapping(new["candidate"])
    assert attached.state == CARD_STATE_ACTIVE and attached.control_card.control_id == p.access_id
    assert (p.access_id, p.card_revision) in {(read["access_id"], read["revision"])
                                              for read in result["plan"]["reads"]}
    validate_group_candidate(result["plan"]["candidate_value"], reads=result["plan"]["reads"])
    display = {entry["access_id"]: entry for entry in result["plan"]["display"]}
    assert display[y.access_id]["kind"] == "agent_card" and display[y.access_id]["action"] == "revoke"
    assert display[y.access_id]["before"]["parent"]["control_id"] == p.access_id
    assert display[y.access_id]["after"]["parent"] is None and display[y.access_id]["after"]["state"] == "revoked"


@pytest.mark.asyncio
async def test_the_order_of_the_two_steps_does_not_matter():
    p, y, x = _old_and_new()
    result = await _plan(_Host(p, y, x), [_revoke(y), _attach(x, p)], p)
    assert result["ok"] is True, result
    assert {member["action"] for member in result["plan"]["candidate_value"]["cards"]} == {"attach", "revoke"}


def _other_project_parent():
    from connection_hub.delegated_credentials.controls.model import control_card_id_for_issuer
    other = "work:project:other"
    return dataclasses.replace(_parent(), issuer_ref=other, access_id=control_card_id_for_issuer(
        "application", other, grantor_subject=OWNER))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_attach", "same_card", "other_owner", "other_control"])
async def test_y_ends_only_in_the_plan_that_attaches_its_replacement_under_the_same_p(case):
    p, y, x = _old_and_new()
    cards = [p, y, x]
    if case == "no_attach":
        updates = [_revoke(y)]
    elif case == "same_card":
        updates = [_revoke(y), _attach(y, p)]
    elif case == "other_owner":
        x = _card("synthetic-new-card", "synthetic-worker", owner="synthetic-other-owner")
        cards = [p, y, x]
        updates = [_revoke(y), _attach(x, p)]
    else:
        other = _other_project_parent()
        cards = [p, other, y, x]
        updates = [_revoke(y), _attach(x, other)]
    host = _Host(*cards)
    result = await _plan(host, updates, p)
    assert result == {"ok": False, "error": "agent_plan_replacement_invalid", "status": 409}, result


@pytest.mark.asyncio
async def test_an_attach_under_another_control_refuses_whatever_the_order():
    p, y, x = _old_and_new()
    other = _other_project_parent()
    result = await _plan(_Host(p, other, y, x), [_attach(x, other), _revoke(y)], p)
    assert result["ok"] is False, result


@pytest.mark.asyncio
@pytest.mark.parametrize("case,error", [
    ("unbound", "agent_plan_project_control_invalid"),
    ("other_project", "agent_plan_project_control_invalid"),
    ("not_agent", "agent_plan_target_invalid"),
    ("delegated_to_owner", "agent_plan_target_invalid"),
])
async def test_an_active_y_must_be_an_agent_card_bound_to_this_p(case, error):
    p, y, x = _old_and_new()
    cards = [p, x]
    if case == "unbound":
        y = dataclasses.replace(y, control_card=None)
    elif case == "other_project":
        other = _other_project_parent()
        y = _bound(_card(y.access_id, "synthetic-worker"), other)
        cards.append(other)
    elif case == "not_agent":
        y = dataclasses.replace(y, card_kind="connector")
    else:
        y = dataclasses.replace(y, delegate_subject=OWNER)
    host = _Host(*cards, y)
    result = await _plan(host, [_attach(x, p), _revoke(y)], p)
    assert result == {"ok": False, "error": error, "status": 409}, result


@pytest.mark.asyncio
async def test_the_builder_refuses_without_the_plans_updates():
    p, y, x = _old_and_new()
    decision = ProjectAuthorizationDecision(allowed=True, actor_subject=ACTOR, project_ref=PROJECT,
        target_subject="card:" + y.access_id, operation=PROJECT_AGENT_CARD_REVOKE_REPLACED, request_id=REQUEST,
        project_control=ProjectControlLocator(p.access_id, p.grantor_subject))
    update = _revoke(y, original_revision=y.card_revision)
    with pytest.raises(DecisionRefused, match="agent_plan_replacement_invalid"):
        await build_agent_lifecycle_update(None, original=y, update=update, active=None, decision=decision,
            project_ref=PROJECT, actor_subject=ACTOR, request_id=REQUEST, now=1)
    built = await build_agent_lifecycle_update(None, original=y, update=update, active=None, decision=decision,
        project_ref=PROJECT, actor_subject=ACTOR, request_id=REQUEST, now=1, plan_updates=[_attach(x, p), update])
    assert built["member"]["action"] == "revoke"
    # The detach decision does not authorize this step.
    with pytest.raises(DecisionRefused, match="agent_plan_authorization_invalid"):
        await build_agent_lifecycle_update(None, original=y, update=update, active=None,
            decision=dataclasses.replace(decision, operation="project.agent_card.detach"), project_ref=PROJECT,
            actor_subject=ACTOR, request_id=REQUEST, now=1, plan_updates=[_attach(x, p), update])


@pytest.mark.asyncio
@pytest.mark.parametrize("still_bound", [False, True])
async def test_an_already_revoked_y_is_a_replay_and_only_x_changes(still_bound):
    """The board cannot see Y's state: a Y revoked under the old procedure (unlinked first) or by an
    earlier commit of this move is no member and no refusal."""
    p, y, x = _old_and_new()
    revoked = replace_state(y if still_bound else dataclasses.replace(y, control_card=None), CARD_STATE_REVOKED)
    host = _Host(p, revoked, x)
    result = await _plan(host, [_attach(x, p), _revoke(revoked)], p)
    assert result["ok"] is True, result
    assert [(member["access_id"], member["action"]) for member in result["plan"]["candidate_value"]["cards"]] == [
        (x.access_id, "attach")]


@pytest.mark.asyncio
async def test_an_already_revoked_y_is_still_checked_as_this_agents_card():
    p, y, x = _old_and_new()
    revoked = replace_state(y, CARD_STATE_REVOKED)
    result = await _plan(_Host(p, revoked, x), [_attach(x, p),
                                               _revoke(revoked, target_subject="card:synthetic-other")], p)
    assert result["ok"] is False and result["error"] == "agent_plan_target_invalid", result
    result = await _plan(_Host(p, revoked, x), [_revoke(revoked)], p)
    assert result["ok"] is False and result["error"] == "agent_plan_replacement_invalid", result


@pytest.mark.asyncio
async def test_a_retry_of_the_whole_move_after_its_commit_is_already_applied():
    p, y, x = _old_and_new()
    host = _Host(p, replace_state(dataclasses.replace(y, control_card=None), CARD_STATE_REVOKED), _bound(x, p))
    result = await _plan(host, [_attach(x, p), _revoke(y)], p)
    assert result == {"ok": False, "error": "card_plan_already_applied", "status": 409}, result


@pytest.mark.asyncio
async def test_outside_a_replacement_an_already_bound_card_still_refuses():
    p, _y, x = _old_and_new()
    result = await _plan(_Host(p, _bound(x, p)), [_attach(x, p)], p)
    assert result == {"ok": False, "error": "agent_plan_already_bound", "status": 409}, result
    # X bound under another Control is not this move's attach, even in a replacement plan.
    other = _other_project_parent()
    result = await _plan(_Host(p, other, _y, _bound(x, other)), [_attach(x, p), _revoke(_y)], p)
    assert result["ok"] is False, result


@asynccontextmanager
async def _mutation_lock(**kwargs):
    yield


class _Reservations:
    def __init__(self):
        self.held = []

    async def reserve(self, **kwargs):
        self.held.append(kwargs)

    async def release(self, transaction_id, *, intent_digest):
        self.held = [item for item in self.held if item["transaction_id"] != transaction_id]


class _RecordingCache(_Cache):
    def __init__(self):
        super().__init__()
        self.tombstones: list[str] = []

    async def commit_tombstone(self, access_id, *args, **kwargs) -> bool:
        self.tombstones.append(access_id)
        return True


class _DurableOnlyCache:
    """A swept run with no projection: every lookup reads the durable Card (as after an eviction)."""

    redis = None

    def __init__(self, *args, **kwargs):
        pass

    def projection_epoch_key(self):
        return "epoch"

    def reconcile_lock_key(self):
        return "lock"

    async def read_in_current_run(self, access_id):
        return True, None

    async def restore_projection(self, *args, **kwargs):
        return None


async def _token_card(monkeypatch, store, card: CardAuthority):
    """What the refresh grant and the bearer guard read for a pointer-bearing credential of ``card``."""
    monkeypatch.setattr(live_grant, "DelegatedCardRuntimeCache", _DurableOnlyCache)
    return await live_grant.resolve_live_grant_composition(
        None, tenant="t", project="p", access_id=card.access_id, expected_client_id=card.client_id,
        expected_grantor_subject=card.grantor_subject, expected_delegate_subject=card.delegate_subject,
        card_store=store)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["committed", "aborted"])
async def test_after_the_commit_y_serves_no_credential(tmp_path, monkeypatch, decision):
    p, y, x = _old_and_new()
    store = BundleStorageDelegatedCardStore(tmp_path)
    decisions = Decisions()
    tx.bind_transaction_decisions(store, decisions)
    reservations = _Reservations()
    tx.bind_catalog_reservations(store, reservations)
    cache = _RecordingCache()
    service = DelegatedCardService(store=store, cache=cache, mutation_lock=_mutation_lock)
    for card in (p, dataclasses.replace(y, card_revision=1), dataclasses.replace(x, card_revision=1)):
        await service.commit(card, subject_hash=subject_hash_for(card.grantor_subject), expected_revision=0, now=100)
    # The stored Cards start at revision 1.
    y, x = dataclasses.replace(y, card_revision=1), dataclasses.replace(x, card_revision=1)
    # Before the move Y's credential is served (the control for the check after the commit).
    assert (await _token_card(monkeypatch, store, y)).caller_card.access_id == y.access_id

    result = await _plan(_Host(p, y, x), [_attach(x, p), _revoke(y)], p)
    assert result["ok"] is True, result
    plan = result["plan"]
    originals = {y.access_id: y, x.access_id: x}
    members = [(member["subject_hash"], originals[member["access_id"]],
                CardAuthority.from_mapping(member["candidate"]), member["action"])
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
    stored_y = (await store.read_current_authority(subject_hash=subject_hash_for(OWNER), access_id=y.access_id))[1]
    stored_x = (await store.read_current_authority(subject_hash=subject_hash_for(OWNER), access_id=x.access_id))[1]
    if decision == "committed":
        assert stored_y.state == CARD_STATE_REVOKED and stored_y.control_card is None
        assert stored_x.control_card is not None and stored_x.control_card.control_id == p.access_id
        assert y.access_id in cache.tombstones  # the serving projection becomes Y's tombstone
        # The refresh grant (card_revoked_or_expired) and the bearer guard (binding treated as revoked)
        # both read the live Card: Y's credentials end with its Card.
        assert await _token_card(monkeypatch, store, y) is None
    else:
        assert stored_y.to_dict() == y.to_dict() and stored_x.to_dict() == x.to_dict()
        assert y.access_id not in cache.tombstones
    assert not reservations.held


# Slice C: a refused direct revoke of a pb worker's Card (source "oauth") names the agent's action.

def _kind(**fields):
    from connection_hub.delegated_credentials.managed_card_edit_forward import managed_revoke_kind
    record = SimpleNamespace(**{"issuer_kind": "", "control_card": object(), "source": "", "card_kind": "",
                                **fields})
    return managed_revoke_kind(record, authority_from_record=lambda r: r, agent_source="agent")


@pytest.mark.parametrize("card_kind", ["agent", "automation"])
def test_an_oauth_agent_card_bound_to_a_project_is_an_agent_card(card_kind):
    from connection_hub.delegated_credentials.managed_card_edit_forward import managed_revoke_reason
    assert _kind(source="oauth", card_kind=card_kind) == "agent"
    record = SimpleNamespace(issuer_kind="", control_card=object(), source="oauth", card_kind=card_kind)
    reason, message = managed_revoke_reason(record, authority_from_record=lambda r: r, agent_source="agent")
    assert reason == "managed_card_revoke_requires_unlink" and message.endswith("Nothing was changed.")


def test_the_other_managed_kinds_keep_their_texts(monkeypatch):
    from connection_hub.delegated_credentials import managed_card_edit_forward
    assert _kind(issuer_kind="project-invitation", control_card=None, card_kind="control") == "invitation_control"
    assert _kind(issuer_kind="application", control_card=None, card_kind="control") == "project_control"
    assert _kind(source="agent") == "agent"
    assert _kind(source="oauth", card_kind="connector") == "managed"
    assert _kind(source="oauth", card_kind="agent", control_card=None) == "managed"
    assert _kind() == "managed"
    # A person's My Card is detected first, whatever its kind.
    monkeypatch.setattr(managed_card_edit_forward, "managed_my_card_owner",
                        lambda authority: ("work:project:p", "platform-user-1"))
    assert _kind(source="oauth", card_kind="agent") == "person_my"
