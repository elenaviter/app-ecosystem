"""Save preview proof on the real planner and durable Card/version lock composition.

Only catalog resolution, workload secrets and the host's external handle
adapter are synthetic. No production runtime or external credential is used.
"""
from __future__ import annotations

import copy
import dataclasses
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from service_foundation.coordination.durable_wire import canonical_json_bytes, sha256_hex
from service_foundation.coordination.participant_answer import AnswerContract, verify_participant_answer
from connection_hub.delegated_credentials.admission import AdmissionRequest, sign_admission_request
from connection_hub.delegated_credentials.card_lifecycle_plan import plan_card_lifecycle
from connection_hub.delegated_credentials.cards.card_version_port import ServiceCardVersionStore
from connection_hub.delegated_credentials.cards.model import CardAuthority
from connection_hub.delegated_credentials.cards.participant_card_version import (
    CardVersionOperation, CardVersionRefused, OPERATION, card_version_request_digest,
)
from connection_hub.delegated_credentials.cards.participant_operation import ParticipantCaller
from connection_hub.delegated_credentials.cards.save_preview import (
    ANSWER_SCHEMA_V2, MAX_PREVIEW_BYTES, MAX_STAGE_INPUT_BYTES, MAX_V2_REQUEST_BYTES,
    REQUEST_FIELDS_V2, REQUEST_SCHEMA_V2, preview_binding, protected_authority_changed, valid_v2_request,
)
from connection_hub.delegated_credentials.cards.service import DelegatedCardService
from connection_hub.delegated_credentials.cards.store import BundleStorageDelegatedCardStore, subject_hash_for
from connection_hub.delegated_credentials.cards import transaction_store as tx
from connection_hub.delegated_credentials.oauth.config import (
    OAuthDelegatedAuthorizationProfileConfig as Profile, OAuthDelegatedResourceConfig as Resource,
    OAuthDelegatedToolConfig as Tool,
)
import test_w661_card_version_operation as v1
from test_card_service import _Cache
from test_w661_role_selection_plan import PB, _Host as ResolverHost, _world as cards_world
from test_w850_agent_role_follow_plan import _agent, _follow


class Catalog:
    def __init__(self):
        names = ("project.read", "work.claim", "project.cards.manage")
        self.row = Resource(resource=PB, grants=("work:read", "work:write", "work:admin"),
            tools=tuple(Tool(name=name, label=name, grants=("work:read",)) for name in names),
            authorization_profiles=(Profile("worker", "worker", "Worker", operations=names[:2]),
                                    Profile("coordinator", "coordinator", "Coordinator", operations=names)))

    def card_selector_config(self, resource):
        return self.row if resource == PB else None

    resource_config = card_selector_config


class Host(ResolverHost):
    def __init__(self, store, clock):
        super().__init__()
        self.store, self.clock, self.catalog = store, clock, Catalog()
        self.active = SimpleNamespace(version="catalog-v2", content_hash="c" * 64)
        self.plans, self.locked, self.effects = [], set(), []

    def _cards(self):
        store = self.store
        class Cards:
            async def load_current(self, access_id, *, subject_hash):
                loaded = await store.read_current_authority(subject_hash=subject_hash, access_id=access_id)
                return None if loaded is None else (loaded[1], loaded[0])
        return Cards()

    async def _active_catalog(self):
        return self.active

    async def _catalog_config(self, active, *, owner_subject):
        return self.catalog

    @staticmethod
    def _configured_resource(resource, *, config):
        return config.card_selector_config(resource)

    async def _handle_binding_effects(self, pairs):
        return copy.deepcopy(self.effects)

    async def planner(self, host, **kwargs):
        self.plans.append((copy.deepcopy(kwargs), set(self.locked)))
        return await plan_card_lifecycle(host, **kwargs)


async def world(tmp_path, monkeypatch):
    clock = [v1.NOW]
    monkeypatch.setattr("connection_hub.delegated_credentials.card_lifecycle_plan.time.time", lambda: clock[0])
    store = BundleStorageDelegatedCardStore(tmp_path)
    host = Host(store, clock)

    @asynccontextmanager
    async def lock(*, lock_path, resource_id, **kwargs):
        key = str(lock_path)
        assert key not in host.locked, "unexpected reentrant Card lock"
        host.locked.add(key)
        try:
            yield
        finally:
            host.locked.remove(key)

    service = DelegatedCardService(store=store, cache=_Cache(), mutation_lock=lock)
    project, control, my = cards_world()
    project = dataclasses.replace(project, resource_grants={PB: ("work:read", "work:write", "work:admin")},
                                  resource_operations={PB: ("project.read", "work.claim", "project.cards.manage")})
    # W850 planner-only fixtures do not serve credentials; this fixture exercises live authority.
    agent = _agent(project, expires_at=clock[0] + 3600)
    for card in (project, agent):
        # Seed existing revisions through the store; production writes subsequently use the service locks.
        pointer = await store.write_revision(subject_hash=subject_hash_for(card.grantor_subject), authority=card,
                                              updated_at=datetime.fromtimestamp(clock[0], timezone.utc))
        await store.advance_current(subject_hash=subject_hash_for(card.grantor_subject), pointer=pointer)
    caller = ParticipantCaller(service_id=v1.PEER, request_secret=v1.REQUEST_SECRET,
        receipt_secret=v1.RECEIPT_SECRET, receipt_signer_id="connection-hub@1-0",
        audience="problem-board@1-0", hub_resource="connection-hub@1-0", bind=None,
        plan_scope_prefix="work:project:", save_impact_resource=PB,
        save_impact_profiles=("worker", "coordinator"))
    catalogs = SimpleNamespace(read_active=host._active_catalog)
    operation = CardVersionOperation(callers={v1.PEER: caller},
        store=ServiceCardVersionStore(service, refused=CardVersionRefused, catalog_store=catalogs),
        planner=host.planner, host=host, credential_handles=v1._Handles(), nonces=v1._Nonces(), clock=lambda: clock[0])
    return host, service, operation, caller, project, agent, clock


def request(agent, clock, *, op="preview", envelope=None, update=None, **changes):
    update = update or _follow(agent, add_operations=["work.claim"])
    value = {"schema": REQUEST_SCHEMA_V2, "op": op, "request_echo": os.urandom(16).hex(),
        "scope": "work:project:w607", "txn": v1.TXN, "request_id": "save-1", "at": v1.AT,
        "catalog": {"version": "catalog-v2", "content_hash": "c" * 64}, "actor_subject": "operator-1",
        "actor_kind": "caller", "delegable_grants": ["work:read", "work:write", "work:admin"],
        "project_control": None, "creations": [], "updates": [update], "links": None,
        "compensation_at": None, "impact_resource": PB, "preview_binding": envelope, **changes}
    return sign(value, clock)


def sign(value, clock):
    value = {key: copy.deepcopy(item) for key, item in value.items() if key != "service_proof"}
    proof = {"service_id": v1.PEER, "timestamp": str(clock[0]), "nonce": os.urandom(16).hex()}
    proof["signature"] = sign_admission_request(secret=v1.REQUEST_SECRET, **proof,
        delegated_token=f"{value['schema']}:{value['request_echo']}", request=AdmissionRequest(
            resource="connection-hub@1-0", operation=OPERATION, invocation_id=value["request_echo"],
            request_digest=card_version_request_digest(value), approval_context={"protocol": value["schema"]}))
    return {**value, "service_proof": proof}


def verified(response, sent, clock):
    return verify_participant_answer(response["participant_answer"], schema=ANSWER_SCHEMA_V2,
        secret=v1.RECEIPT_SECRET, signer_id="connection-hub@1-0", audience="problem-board@1-0",
        direction="hub-to-authority", request={key: sent[key] for key in REQUEST_FIELDS_V2},
        now=clock[0], contract=AnswerContract.CARD_VERSION_V2)


async def preview(operation, agent, clock, **kwargs):
    sent = request(agent, clock, **kwargs)
    response = await operation.answer(sent)
    result = verified(response, sent, clock)
    assert result["kind"] in {"preview", "no_change"}, result
    return response["participant_answer"], result["binding"]


@pytest.mark.asyncio
async def test_real_follow_preview_is_read_only_and_stage_replans_under_exact_sorted_fences(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    files = sorted((p.relative_to(tmp_path), p.read_bytes()) for p in tmp_path.rglob('*') if p.is_file())
    envelope, binding = await preview(operation, agent, clock)
    assert sorted((p.relative_to(tmp_path), p.read_bytes()) for p in tmp_path.rglob('*') if p.is_file()) == files
    assert binding["members"][0]["base_version"] == agent.card_revision  # original_revision=0 remains supported
    assert binding["coordinator_authority_changed"] is False  # shared worker/coordinator operation
    assert binding["reads"] == [{"card": {"subject_hash": subject_hash_for(project.grantor_subject),
        "access_id": project.access_id}, "version": project.card_revision, "checksum": project.content_hash()}]
    clock[0] += 7
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    staged = verified(await operation.answer(sent), sent, clock)
    assert staged["kind"] == "staged", staged
    assert len(host.plans) == 2
    expected = {str(service._lock_path(subject_hash=subject_hash_for(card.grantor_subject), access_id=card.access_id))
                for card in (project, agent)}
    assert not host.plans[0][1] and expected < host.plans[1][1]  # also holds the txn fence
    assert host.plans[0][0]["construction_at"] == host.plans[1][0]["construction_at"]
    assert (await host._cards().load_current(agent.access_id, subject_hash=subject_hash_for(agent.grantor_subject)))[0] == agent


@pytest.mark.asyncio
@pytest.mark.parametrize("movement", ["base", "parent", "catalog", "policy", "effect", "expiry"])
async def test_stale_evidence_refuses_before_marker_or_effect_prepare(tmp_path, monkeypatch, movement):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    envelope, binding = await preview(operation, agent, clock)
    prepared = []
    async def prepare(*args):
        prepared.append(args)
    operation._prepare = prepare
    if movement in {"base", "parent"}:
        card = agent if movement == "base" else project
        await service.commit(dataclasses.replace(card, card_revision=card.card_revision + 1, label="moved"),
            subject_hash=subject_hash_for(card.grantor_subject), expected_revision=card.card_revision, now=clock[0])
    elif movement == "catalog":
        host.active = SimpleNamespace(version="catalog-v3", content_hash="d" * 64)
    elif movement == "policy":
        host.catalog.row = dataclasses.replace(host.catalog.row, authorization_profiles=(
            Profile("worker", "worker", "Worker", operations=("project.read",)),
            Profile("coordinator", "coordinator", "Coordinator", operations=("project.read", "work.claim"))))
    elif movement == "effect":
        host.effects = [{"kind": "handle_binding", "key": "changed", "payload": {"access_id": agent.access_id, "from_fingerprint": ""}}]
    else:
        clock[0] = binding["expires_at"]  # expires AT the boundary
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    result = verified(await operation.answer(sent), sent, clock)
    assert result["kind"] == "refused", result
    assert not prepared and not tx.card_version_marker_path(host.store, v1.TXN).exists()


@pytest.mark.asyncio
async def test_expired_exact_stage_replays_and_completed_publish_uses_immutable_evidence(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    envelope, binding = await preview(operation, agent, clock)
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    first = verified(await operation.answer(sent), sent, clock)
    clock[0] = binding["expires_at"] + 1000
    replay = request(agent, clock, op="stage_bound", envelope=envelope)
    assert verified(await operation.answer(replay), replay, clock) == first
    assert len(host.plans) == 2  # no replan after possible dispatch
    assert (await operation._store.publish(v1.TXN, scope=sent["scope"], caller=caller.service_id,
                                           apply=operation._apply))["members"]
    terminal = await tx.read_card_version_marker(host.store, v1.TXN)
    assert terminal["state"] == "published" and terminal["effects"] == []
    replay = request(agent, clock, op="stage_bound", envelope=envelope)
    result = verified(await operation.answer(replay), replay, clock)
    assert result["kind"] == "outcome" and result["state"] == "published"


@pytest.mark.asyncio
async def test_no_change_is_explicit_success_and_can_never_stage(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    update = _follow(agent, add_operations=["project.read"])
    envelope, binding = await preview(operation, agent, clock, update=update)
    assert envelope["result"]["kind"] == "no_change"
    member = binding["members"][0]
    assert member["base_checksum"] == member["candidate_checksum"] == agent.content_hash()
    sent = request(agent, clock, op="stage_bound", envelope=envelope, update=update)
    assert verified(await operation.answer(sent), sent, clock)["code"] == "save_preview_invalid"
    assert len(host.plans) == 1 and not tx.card_version_marker_path(host.store, v1.TXN).exists()


@pytest.mark.asyncio
async def test_coordinator_specific_effective_authority_is_distinct_from_shared_operations(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    envelope, binding = await preview(operation, agent, clock,
                                      update=_follow(agent, add_operations=["project.cards.manage"]))
    assert binding["coordinator_authority_changed"] is True
    assert binding["reason"] == "coordinator_authority_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("profiles", [None, ("worker", "missing"), ("missing", "coordinator"),
                                      ("coordinator", "worker")])
async def test_a_preview_without_two_right_profile_names_is_refused(tmp_path, monkeypatch, profiles):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    operation._callers[caller.service_id] = dataclasses.replace(caller, save_impact_profiles=profiles)
    for added in ("project.cards.manage", "work.claim"):
        sent = request(agent, clock, update=_follow(agent, add_operations=[added]))
        assert verified(await operation.answer(sent), sent, clock)["code"] == "save_preview_policy_unavailable"
    assert not tx.card_version_marker_path(host.store, v1.TXN).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation_added, changed", [("work.claim", False), ("project.cards.manage", True)])
async def test_the_profiles_are_the_callers_own_names(tmp_path, monkeypatch, operation_added, changed):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    row = host.catalog.row
    host.catalog.row = dataclasses.replace(row, authorization_profiles=tuple(
        dataclasses.replace(profile, name={"worker": "Member", "coordinator": "Lead"}[profile.name])
        for profile in row.authorization_profiles))
    operation._callers[caller.service_id] = dataclasses.replace(caller, save_impact_profiles=("member", "lead"))
    _, binding = await preview(operation, agent, clock, update=_follow(agent, add_operations=[operation_added]))
    assert protected_authority_changed(binding) is changed


def _renamed(binding, **changes):
    """The same answer as an owner writes it that has gone over to the neutral name."""
    changed = binding["coordinator_authority_changed"]
    value = {key: item for key, item in binding.items() if key not in {"binding_id", "coordinator_authority_changed"}}
    value.update(protected_authority_changed=changed,
                 reason="protected_authority_changed" if changed else "protected_authority_unchanged")
    return _identified({**value, **changes})


def _identified(value):
    value = {key: item for key, item in value.items() if key != "binding_id"}
    return {**value, "binding_id": sha256_hex(canonical_json_bytes(value))}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation_added, changed", [("work.claim", False), ("project.cards.manage", True)])
async def test_a_reader_takes_the_changed_answer_under_either_name(tmp_path, monkeypatch, operation_added, changed):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    _, today = await preview(operation, agent, clock, update=_follow(agent, add_operations=[operation_added]))
    assert "protected_authority_changed" not in today  # the owner still writes the name every reader knows
    for binding in (today, _renamed(today)):
        assert preview_binding({"kind": "preview", "binding": binding}) is binding
        assert protected_authority_changed(binding) is changed


@pytest.mark.asyncio
async def test_a_binding_names_the_changed_answer_exactly_once(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    _, today = await preview(operation, agent, clock)
    neutral = _renamed(today)
    neither = _identified({key: item for key, item in today.items() if key != "coordinator_authority_changed"})
    both = _identified({**today, "protected_authority_changed": True})
    for binding in (neither, both):
        with pytest.raises(CardVersionRefused, match="save_preview_invalid"):
            protected_authority_changed(binding)
    for binding in (neither, both, _renamed(today, reason=today["reason"]),
                    _identified({**today, "reason": neutral["reason"]}),
                    _renamed(today, protected_authority_changed=True), _renamed(today, protected_authority_changed=0),
                    {**neutral, "binding_id": today["binding_id"]}):
        with pytest.raises(CardVersionRefused, match="save_preview_invalid"):
            preview_binding({"kind": "preview", "binding": binding})


@pytest.mark.asyncio
async def test_rollback_retains_exact_terminal_identity_and_late_stage_cannot_restart(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    envelope, binding = await preview(operation, agent, clock)
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    staged = verified(await operation.answer(sent), sent, clock)
    assert (await operation._store.rollback(v1.TXN, scope=sent["scope"], caller=caller.service_id,
        links=staged["members"], at=datetime.fromisoformat(v1.AT), apply=operation._apply,
        release=operation._release))["state"] == "rolled_back"
    clock[0] = binding["expires_at"] + 1
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    assert verified(await operation.answer(sent), sent, clock)["code"] == "txn_closed"
    assert len(host.plans) == 2


@pytest.mark.asyncio
async def test_opt_in_and_tampering_fail_closed_without_stage(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    envelope, binding = await preview(operation, agent, clock)
    for changes in ({"impact_resource": "other"}, {"scope": "work:project:other"},
                    {"txn": "txn-" + "b" * 40}, {"at": "2026-10-10T18:00:00+00:00"}):
        sent = request(agent, clock, op="stage_bound", envelope=envelope, **changes)
        assert verified(await operation.answer(sent), sent, clock)["kind"] == "refused"
    altered = copy.deepcopy(envelope)
    altered["result"]["binding"]["coordinator_authority_changed"] = True
    sent = request(agent, clock, op="stage_bound", envelope=altered)
    assert verified(await operation.answer(sent), sent, clock)["code"] == "save_preview_invalid"
    operation._callers[caller.service_id] = dataclasses.replace(caller, save_impact_resource="")
    sent = request(agent, clock)
    assert verified(await operation.answer(sent), sent, clock)["code"] == "save_preview_unsupported"
    assert not tx.card_version_marker_path(host.store, v1.TXN).exists()


def test_two_maximum_transport_inner_values_fit_independent_complete_request_cap():
    # The transport admits bounded opaque signed evidence before authenticating its inner meaning.
    # Test the complete size budget, rather than a small representative request.
    clock = [v1.NOW]
    project, _, _ = cards_world()
    sent = request(_agent(project), clock)
    legacy_fields = REQUEST_FIELDS_V2[:-2]
    unsigned_input = {key: sent[key] for key in legacy_fields}
    unsigned_input.update(schema="card-version-request.v1", op="stage")
    unsigned_input["updates"][0]["padding"] = ""
    unsigned_input["updates"][0]["padding"] = "x" * (MAX_STAGE_INPUT_BYTES - len(canonical_json_bytes(unsigned_input)))
    envelope = {"padding": ""}
    envelope["padding"] = "y" * (MAX_PREVIEW_BYTES - len(canonical_json_bytes(envelope)))
    sent.update(updates=unsigned_input["updates"], op="stage_bound", preview_binding=envelope)
    assert len(canonical_json_bytes(unsigned_input)) == MAX_STAGE_INPUT_BYTES
    assert len(canonical_json_bytes(envelope)) == MAX_PREVIEW_BYTES
    assert len(canonical_json_bytes(sent)) <= MAX_V2_REQUEST_BYTES
    assert valid_v2_request(sent)
    sent["preview_binding"]["padding"] += "y"
    assert not valid_v2_request(sent)


@pytest.mark.asyncio
async def test_dependency_expiry_shortens_evidence_and_no_change_errors_never_become_success(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    # A project Control is credentialless and cannot expire. Its agent member can.
    agent = dataclasses.replace(agent, card_revision=agent.card_revision + 1, expires_at=clock[0] + 30)
    await service.commit(agent, subject_hash=subject_hash_for(agent.grantor_subject),
                         expected_revision=agent.card_revision - 1, now=clock[0])
    envelope, binding = await preview(operation, agent, clock)
    assert binding["expires_at"] == clock[0] + 30
    async def refused(*args, **kwargs):
        return {"ok": False, "error": "card_plan_already_applied"}
    operation._planner = refused
    sent = request(agent, clock)
    assert verified(await operation.answer(sent), sent, clock)["kind"] == "refused"
    assert not tx.card_version_marker_path(host.store, v1.TXN).exists()


@pytest.mark.asyncio
async def test_partial_stage_keeps_uncertain_owner_evidence_and_never_replans_after_expiry(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    # The handle adapter's blueprint is real input to the full effect hash; fail after the owner marker.
    host.effects = [{"kind": "handle_binding", "key": f"handle:{agent.access_id}", "payload": {"access_id": agent.access_id, "from_fingerprint": ""}}]
    envelope, binding = await preview(operation, agent, clock)
    async def lost(*args):
        raise RuntimeError("synthetic prepare interruption")
    operation._prepare = lost
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    assert verified(await operation.answer(sent), sent, clock)["kind"] == "refused"
    marker = await tx.read_card_version_marker(host.store, v1.TXN)
    assert marker["state"] == "staging"
    clock[0] = binding["expires_at"] + 1000
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    assert verified(await operation.answer(sent), sent, clock)["code"] == "effects_pending"
    assert len(host.plans) == 2


@pytest.mark.asyncio
async def test_fixed_construction_time_never_freezes_current_grantor_proof_validation(tmp_path, monkeypatch):
    from connection_hub.delegated_credentials.grantor_authority_proof import edit_of, issue_grantor_proof
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    host._grantor_authority_secret = "synthetic-proof-key-" * 3
    update = {"kind": "reselect_agent_card", "target_subject": agent.access_id, "access_id": agent.access_id,
        "subject_hash": subject_hash_for(agent.grantor_subject), "original_revision": agent.card_revision,
        "selection": {}, "label": "Renamed agent", "governed_resources": [PB],
        "expected_catalog_version": "catalog-v2"}
    update["grantor_proof"] = issue_grantor_proof(
        secret=host._grantor_authority_secret, user={"user_id": agent.grantor_subject, "roles": [], "permissions": []},
        grantor_subject=agent.grantor_subject, access_id=agent.access_id, original_revision=agent.card_revision,
        request_id="save-1", edit=edit_of(update), now=clock[0], ttl_seconds=40)
    envelope, binding = await preview(operation, agent, clock, update=update,
                                      actor_subject=agent.grantor_subject, actor_kind="grantor")
    assert binding["expires_at"] == clock[0] + 40
    clock[0] += 41
    sent = request(agent, clock, update=update, actor_subject=agent.grantor_subject, actor_kind="grantor")
    result = verified(await operation.answer(sent), sent, clock)
    assert result["kind"] == "refused" and result["code"] == "card_grantor_proof_invalid"
    assert not tx.card_version_marker_path(host.store, v1.TXN).exists()


@pytest.mark.asyncio
async def test_bound_rollback_keeps_v1_outcome_and_repeated_rollback_wire_receipts(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    envelope, binding = await preview(operation, agent, clock)
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    staged = verified(await operation.answer(sent), sent, clock)
    links = [{"card": {key: member["card"][key] for key in ("subject_hash", "access_id")},
              "base_version": member["base_version"], "version": member["version"], "checksum": member["checksum"]}
             for member in staged["members"]]
    for op in ("rollback", "outcome", "rollback", "outcome"):
        sent = v1._request(op, scope="work:project:w607", links=links)
        result = v1._verified(await operation.answer(sent), sent)
        if op == "outcome":
            assert result == {"kind": "outcome", "state": "unknown_txn", "members": []}
        else:
            assert result == {"kind": "rollback", "state": "rolled_back"}
    assert (await tx.read_card_version_marker(host.store, v1.TXN))["state"] == "rolled_back"


@pytest.mark.asyncio
async def test_completed_bound_transaction_rejects_another_binding_and_replays_after_current_advances(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    envelope, binding = await preview(operation, agent, clock)
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    assert verified(await operation.answer(sent), sent, clock)["kind"] == "staged"
    await operation._store.publish(v1.TXN, scope=sent["scope"], caller=caller.service_id, apply=operation._apply)
    current = (await host._cards().load_current(agent.access_id, subject_hash=subject_hash_for(agent.grantor_subject)))[0]
    fresh_update = _follow(current, add_operations=["project.cards.manage"])
    fresh, _ = await preview(operation, current, clock, update=fresh_update)
    sent = request(current, clock, op="stage_bound", envelope=fresh, update=fresh_update)
    assert verified(await operation.answer(sent), sent, clock)["code"] == "stage_txn_conflict"
    successor = dataclasses.replace(current, card_revision=current.card_revision + 1, label="later version")
    await service.commit(successor, subject_hash=subject_hash_for(agent.grantor_subject),
                         expected_revision=current.card_revision, now=clock[0])
    clock[0] = binding["expires_at"] + 1000
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    result = verified(await operation.answer(sent), sent, clock)
    assert result["kind"] == "outcome" and result["state"] == "published"
    assert result["members"][0]["current"] is False


@pytest.mark.asyncio
async def test_expiry_during_authoritative_storage_checks_precedes_all_new_durable_admission(tmp_path, monkeypatch):
    host, service, operation, caller, project, agent, clock = await world(tmp_path, monkeypatch)
    envelope, binding = await preview(operation, agent, clock)
    prepared = []
    async def prepare(*args):
        prepared.append(args)
    operation._prepare = prepare
    async def slow_active():
        clock[0] = binding["expires_at"]
        return host.active
    # This callback is storage's active catalog check, AFTER lock-local builder validation.
    operation._store._catalog_store.read_active = slow_active
    before = sorted((p.relative_to(tmp_path), p.read_bytes()) for p in tmp_path.rglob('*') if p.is_file())
    sent = request(agent, clock, op="stage_bound", envelope=envelope)
    result = verified(await operation.answer(sent), sent, clock)
    assert result["code"] == "save_preview_stale"
    assert not prepared
    assert sorted((p.relative_to(tmp_path), p.read_bytes()) for p in tmp_path.rglob('*') if p.is_file()) == before
