"""Read-only PLAN candidates for a project-bound agent's existing Card.

The project host authorizes each step. This builder still checks the exact
agent, revision, project Control and operation before constructing a candidate.
It never writes a Card or treats a PLAN answer as a business decision.
"""
from __future__ import annotations

import dataclasses
from typing import Any, Mapping, Sequence

from service_foundation.coordination.durable_decision_log import DecisionRefused

from .agent_capability_control import preserve_descriptor_acceptance
from .caller_writer_gate import candidate_shape_refusal
from .cards.card_group import group_member
from .cards.identity import CARD_KIND_AGENT, CARD_KIND_AUTOMATION
from .cards.model import CARD_STATE_ACTIVE, CARD_STATE_REVOKED, CardAuthority, ControlCardBinding
from .cards.store import subject_hash_for
from .catalog.descriptors import next_resource_acceptance
from .controls.model import control_card_id_for_issuer
from .live_grant import EVERY_OPERATION
from .oauth.consent import requested_card_selection
from .project_authorization import (
    PROJECT_AGENT_CARD_APPLY_PROFILE, PROJECT_AGENT_CARD_ATTACH, PROJECT_AGENT_CARD_ATTACH_SCOPED,
    PROJECT_AGENT_CARD_DETACH, PROJECT_AGENT_CARD_REMOVE, PROJECT_AGENT_CARD_REVOKE_REPLACED,
    PROJECT_AGENT_CARD_REVOKE_SCOPED,
    ProjectAuthorizationDecision,
)

ATTACH_AGENT = "attach_agent"
DETACH_AGENT = "detach_agent"
APPLY_AGENT_PROFILE = "apply_agent_profile"
# W1055: an agent moved to a new Card X ends its replaced Card Y in the same plan.
REVOKE_REPLACED_AGENT = "revoke_replaced_agent"
# W1060: an agent that attends several projects keeps its own Card for the first and gets a new
# Card, by its owner's consent, for each further one. The owner's link binds that new Card under
# the project's Control and stamps the project as its scope; leaving that project ends the Card.
ATTACH_SCOPED_AGENT = "attach_scoped_agent"
REVOKE_SCOPED_AGENT = "revoke_scoped_agent"
# W2032: the agent leaves this project; the Hub picks revoke (a Card scoped here) or detach (its own Card).
REMOVE_AGENT = "remove_agent"
AGENT_ATTACH_OPERATION = PROJECT_AGENT_CARD_ATTACH
AGENT_DETACH_OPERATION = PROJECT_AGENT_CARD_DETACH
AGENT_PROFILE_OPERATION = PROJECT_AGENT_CARD_APPLY_PROFILE
AGENT_REVOKE_REPLACED_OPERATION = PROJECT_AGENT_CARD_REVOKE_REPLACED
AGENT_ATTACH_SCOPED_OPERATION = PROJECT_AGENT_CARD_ATTACH_SCOPED
AGENT_REVOKE_SCOPED_OPERATION = PROJECT_AGENT_CARD_REVOKE_SCOPED
AGENT_REMOVE_OPERATION = PROJECT_AGENT_CARD_REMOVE
AGENT_UPDATE_STEPS = {
    ATTACH_AGENT: AGENT_ATTACH_OPERATION,
    DETACH_AGENT: AGENT_DETACH_OPERATION,
    APPLY_AGENT_PROFILE: AGENT_PROFILE_OPERATION,
    REVOKE_REPLACED_AGENT: AGENT_REVOKE_REPLACED_OPERATION,
    ATTACH_SCOPED_AGENT: AGENT_ATTACH_SCOPED_OPERATION,
    REVOKE_SCOPED_AGENT: AGENT_REVOKE_SCOPED_OPERATION,
    REMOVE_AGENT: AGENT_REMOVE_OPERATION,
}
AUDIT_KEY = "project_agent_lifecycle_plan_audit"
AUDIT_SCHEMA = "connection_hub.project_agent_lifecycle_plan_audit.v1"

_COMMON = frozenset({"kind", "target_subject", "access_id", "subject_hash", "original_revision"})
_FIELDS = {
    ATTACH_AGENT: _COMMON | {"parent"},
    DETACH_AGENT: _COMMON,
    APPLY_AGENT_PROFILE: _COMMON | {"profile", "resource"},
    REVOKE_REPLACED_AGENT: _COMMON,
    ATTACH_SCOPED_AGENT: _COMMON | {"parent"},
    REVOKE_SCOPED_AGENT: _COMMON,
    REMOVE_AGENT: _COMMON,
}
# W2955: what a host may add to APPLY_AGENT_PROFILE, so that a new role neither gives back what was taken off the Card
# nor takes away what it has. Without them the Card's selection becomes the profile, as before.
#   given_operations: what this Card was given so far. One of them that it no longer holds was taken off, and stays off.
#   keep_current: true keeps every operation and grant the Card holds now.
PROFILE_OPTIONS = frozenset({"given_operations", "keep_current"})
_MAX_GIVEN = 1024


def profile_options_valid(update: Mapping[str, Any]) -> bool:
    """Each option present only on the profile step, and exactly of its form."""
    if not PROFILE_OPTIONS & set(update):
        return True
    given = update.get("given_operations", [])
    return (update.get("kind") == APPLY_AGENT_PROFILE and update.get("keep_current", True) is True
            and type(given) is list and len(given) <= _MAX_GIVEN
            and all(type(name) is str and 0 < len(name) <= 256 and name == name.strip() for name in given)
            and len(set(given)) == len(given))


def _refuse(code: str) -> DecisionRefused:
    return DecisionRefused(code)


def _text(value: Any) -> bool:
    return type(value) is str and 0 < len(value) <= 256 and value == value.strip() and value.isprintable()


def _project_parent(parent: CardAuthority | None, *, project_ref: str,
                    decision: ProjectAuthorizationDecision) -> ControlCardBinding:
    if parent is None or parent.state != CARD_STATE_ACTIVE or parent.control_card is not None:
        raise _refuse("agent_plan_project_control_invalid")
    expected = control_card_id_for_issuer("application", project_ref, grantor_subject=parent.grantor_subject)
    locator = decision.project_control
    if (parent.access_id != expected or parent.issuer_kind != "application" or parent.issuer_ref != project_ref
            or locator is None or locator.control_id != parent.access_id
            or locator.holder_subject != parent.grantor_subject):
        raise _refuse("agent_plan_project_control_invalid")
    return ControlCardBinding(control_id=parent.access_id, issuer_ref=parent.issuer_ref,
        issuer_kind=parent.issuer_kind, issuer_label=parent.issuer_label,
        manage_url=parent.manage_url, control_revision=parent.card_revision,
        holder_subject=parent.grantor_subject)


def _existing_binding(original: CardAuthority, *, project_ref: str,
                      decision: ProjectAuthorizationDecision) -> ControlCardBinding:
    binding = original.control_card
    locator = decision.project_control
    # The resolved holder, as the resolver reads it (attach leaves it empty for a same-owner link).
    if (binding is None or binding.issuer_kind != "application" or binding.issuer_ref != project_ref
            or locator is None or locator.control_id != binding.control_id
            or locator.holder_subject != (binding.holder_subject or original.grantor_subject)):
        raise _refuse("agent_plan_project_control_invalid")
    return binding


def _replacement_attach(plan_updates: Sequence[Mapping[str, Any]], *, replaced: CardAuthority,
                        decision: ProjectAuthorizationDecision) -> Mapping[str, Any]:
    """W1055: the same plan's ``attach_agent`` of the Card that replaces ``replaced``, or refuse.

    It must name a different Card of the same owner under this project's Control P (the
    decision's locator) as a live parent. Read from the plan's own updates, never a caller id.
    """
    locator = decision.project_control
    owner = subject_hash_for(replaced.grantor_subject)
    found = [raw for raw in plan_updates if isinstance(raw, Mapping) and raw.get("kind") == ATTACH_AGENT
             and raw.get("access_id") != replaced.access_id and raw.get("subject_hash") == owner
             and locator is not None and raw.get("parent") == {"access_id": locator.control_id,
                                                               "holder_subject": locator.holder_subject}]
    if len(found) != 1:
        raise _refuse("agent_plan_replacement_invalid")
    return found[0]


def _stamp(original: CardAuthority, candidate: CardAuthority, *, kind: str,
           actor_subject: str, project_ref: str, request_id: str, now: int,
           profile: str = "", resource: str = "") -> CardAuthority:
    provenance = dict(candidate.provenance or {})
    provenance[AUDIT_KEY] = {"schema": AUDIT_SCHEMA, "action": kind,
        "actor_subject": actor_subject, "project_ref": project_ref,
        "request_id": request_id, "occurred_at": now,
        "before_revision": original.card_revision, "after_revision": candidate.card_revision,
        "profile": profile, "resource": resource}
    return dataclasses.replace(candidate, provenance=provenance)


async def _profile_candidate(host: Any, *, original: CardAuthority, active: Any,
                             decision: ProjectAuthorizationDecision, profile: str,
                             resource: str, given: Sequence[str] = (), keep_current: bool = False) -> CardAuthority:
    # Any profile the resource itself declares, by its exact name; one it does not declare is refused below.
    if not _text(profile) or profile != profile.lower() or not _text(resource):
        raise _refuse("agent_plan_profile_invalid")
    if active is None:
        raise _refuse("agent_plan_catalog_unavailable")
    config = await host._catalog_config(active, owner_subject=original.grantor_subject)
    grants = {key: list(values) for key, values in original.resource_grants.items()}
    operations = {key: list(values) for key, values in original.resource_operations.items()}
    changed = False
    for key in tuple(grants):
        row = host._configured_resource(key, config=config)
        if row is None or resource not in {key, getattr(row, "resource", "")}:
            continue
        declared = {str(item.name).lower(): item for item in (getattr(row, "authorization_profiles", ()) or ())}
        chosen = declared.get(profile)
        if chosen is None:
            raise _refuse("agent_plan_profile_not_declared")
        selection = requested_card_selection([chosen.scope], config=config, resource=key)
        selected_grants = dict(selection.get("resource_grants") or {})
        selected_operations = dict(selection.get("resource_operations") or {})
        if not selected_grants:
            raise _refuse("agent_plan_profile_empty")
        held_grants, held = grants.pop(key), operations.pop(key, [])
        needs = {tool.name: tuple(tool.grants or row.grants) for tool in row.tools}
        if EVERY_OPERATION in held:
            # Every operation, as far as the Card's grants reach: by name, or each one would look taken off below.
            held = [name for name, asks in needs.items() if set(asks) <= set(held_grants)]
        taken_off = set(given) - set(held)
        for selected_key, values in selected_grants.items():
            chosen_operations = list(selected_operations.get(selected_key) or ())
            if taken_off:
                chosen_operations = [name for name in chosen_operations if name not in taken_off]
                values = dict.fromkeys(grant for name in chosen_operations for grant in needs.get(name, ()))
                if not chosen_operations and not (keep_current and held):
                    raise _refuse("agent_plan_profile_empty")
            if keep_current:
                chosen_operations = list(dict.fromkeys([*held, *chosen_operations]))
                values = dict.fromkeys([*held_grants, *values])
            grants[selected_key] = list(values)
            operations[selected_key] = chosen_operations
        changed = True
    if not changed:
        raise _refuse("agent_plan_profile_resource_missing")
    resolved = await host._resolve_card_authority(user={"user_id": original.grantor_subject},
        existing=original, active=active, resource_grants=grants,
        resource_operations=operations, operations=(),
        named_service_operations=original.named_service_operations.to_stored(),
        account_scope=original.account_scope, properties=original.properties,
        _delegable_grants=decision.delegable_grants, _platform_admin=decision.platform_admin)
    if resolved.error is not None or resolved.revoke:
        raise _refuse(str((resolved.error or {}).get("error") or "agent_plan_profile_invalid"))
    # Import lazily: card_lifecycle_plan dispatches into this module.
    from .card_lifecycle_plan import _with_selection
    version = host._version_of(active)
    if not _text(version):
        raise _refuse("agent_plan_catalog_unavailable")
    acceptance = next_resource_acceptance(resources=resolved.resource_grants,
        row_for=lambda name: host._configured_resource(name, config=config),
        catalog_version=version, selected_operations=resolved.resource_operations,
        previous=original.resource_acceptance)
    selected = _with_selection(original, resolved=resolved, catalog_version=version,
        resource_row_for=lambda name: host._configured_resource(name, config=config))
    candidate = dataclasses.replace(selected, card_revision=original.card_revision + 1,
        catalog_version=version, resource_acceptance=preserve_descriptor_acceptance(
            original.resource_acceptance, acceptance))
    return candidate


async def build_agent_lifecycle_update(host: Any, *, original: CardAuthority,
        update: Mapping[str, Any], active: Any, decision: ProjectAuthorizationDecision,
        project_ref: str, actor_subject: str, request_id: str, now: int,
        parent: CardAuthority | None = None,
        plan_updates: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any] | None:
    """Construct one exact existing-agent group member for PLAN dispatch.

    ``parent`` is the live project Control P resolved by the generic planner
    for attach. Its revision must also be held as a read by that planner.
    ``plan_updates`` is the whole plan's update list: ``revoke_replaced_agent``
    requires its replacement's ``attach_agent`` there. Returns ``None`` only
    for a replacement step that already holds (a replay): a replaced Card that
    has already ended, or, in the same plan, its replacement already bound under P.
    """
    kind = update.get("kind") if isinstance(update, Mapping) else None
    if (kind not in _FIELDS or set(update) - PROFILE_OPTIONS != _FIELDS[kind] or not profile_options_valid(update)
            or not isinstance(original, CardAuthority)
            or not isinstance(decision, ProjectAuthorizationDecision)
            or not all(_text(value) for value in (project_ref, actor_subject, request_id))
            or type(now) is not int or now < 1):
        raise _refuse("agent_plan_update_invalid")
    if (not decision.allowed or decision.operation != AGENT_UPDATE_STEPS[kind]
            or decision.project_ref != project_ref or decision.actor_subject != actor_subject
            or decision.target_subject != update["target_subject"]
            or decision.request_id != request_id):
        raise _refuse("agent_plan_authorization_invalid")
    # W776: Problem Board names an agent by its Card, card:<access id> (its worker
    # registry principal); the Card's own delegate subject stays accepted.
    # W1055: a replaced Card that already ended is checked as this agent's own, then replayed below.
    # W1060: so is a scoped Card that already ended (an earlier commit of the same unlink).
    if (original.state != CARD_STATE_ACTIVE and kind not in {REVOKE_REPLACED_AGENT, REVOKE_SCOPED_AGENT, REMOVE_AGENT}
            or original.card_kind not in {CARD_KIND_AGENT, CARD_KIND_AUTOMATION}
            or not original.delegate_subject.startswith("integration:")
            or original.delegate_subject == original.grantor_subject
            or original.source not in {"oauth", "agent"}
            or update["target_subject"] not in {original.delegate_subject, "card:" + original.access_id}
            or update["access_id"] != original.access_id
            or update["subject_hash"] != subject_hash_for(original.grantor_subject)
            or type(update["original_revision"]) is not int
            or update["original_revision"] != original.card_revision or original.card_revision < 1):
        raise _refuse("agent_plan_target_invalid")
    if kind == REMOVE_AGENT:
        # W2032: the Hub reads the Card it holds; the host names only the agent and the project.
        if original.scope_ref and original.scope_ref != project_ref:
            raise _refuse("agent_plan_scoped_card_scope_mismatch")
        if not original.scope_ref and original.state != CARD_STATE_ACTIVE:
            raise _refuse("agent_plan_target_invalid")  # an ended own Card is not detached; it holds no project
        kind = REVOKE_SCOPED_AGENT if original.scope_ref else DETACH_AGENT
    if kind in {ATTACH_AGENT, DETACH_AGENT, REVOKE_REPLACED_AGENT} and original.scope_ref:
        # A scoped Card is linked and ended only by its own steps; it is never merely unlinked.
        raise _refuse("agent_plan_scoped_card_step_invalid")
    if kind == ATTACH_SCOPED_AGENT:
        # Only the Card's owner links a further project, with a new Card of its own consent:
        # unbound, unscoped and never stamped by a project lifecycle step.
        # Another actor may bind only the Card a succession gave here, on the owner's permission
        # for that act (``card_succession.may_attach_for_owner``); the Card is new all the same.
        if actor_subject != original.grantor_subject:
            may_attach = getattr(host, "may_attach_succeeding_card", None)
            if may_attach is None or await may_attach(card=original, project_ref=project_ref) is not True:
                raise _refuse("agent_plan_scoped_actor_not_owner")
        if (original.control_card is not None or original.scope_ref
                or AUDIT_KEY in (original.provenance or {})):
            raise _refuse("agent_plan_scoped_card_not_new")
        binding = _project_parent(parent, project_ref=project_ref, decision=decision)
        candidate = dataclasses.replace(original, card_revision=original.card_revision + 1,
                                        control_card=binding, scope_ref=project_ref)
        action = "attach"
    elif kind == REVOKE_SCOPED_AGENT:
        if original.scope_ref != project_ref:
            raise _refuse("agent_plan_scoped_card_scope_mismatch")
        if original.state != CARD_STATE_ACTIVE:
            return None  # already ended (an earlier commit of this unlink): a replay
        _existing_binding(original, project_ref=project_ref, decision=decision)
        candidate = dataclasses.replace(original, card_revision=original.card_revision + 1,
                                        control_card=None, state=CARD_STATE_REVOKED)
        action = "revoke"
    elif kind == ATTACH_AGENT:
        if original.control_card is not None:
            raise _refuse("agent_plan_already_bound")
        binding = _project_parent(parent, project_ref=project_ref, decision=decision)
        candidate = dataclasses.replace(original, card_revision=original.card_revision + 1,
                                        control_card=binding)
        action = "attach"
    elif kind == DETACH_AGENT:
        _existing_binding(original, project_ref=project_ref, decision=decision)
        candidate = dataclasses.replace(original, card_revision=original.card_revision + 1,
                                        control_card=None)
        action = "detach"
    elif kind == REVOKE_REPLACED_AGENT:
        # W1055 (operator: the move itself ends Y): Y leaves P and ends in one candidate, and only in
        # the plan that attaches its replacement X, a different Card of the same owner, under the same P.
        _replacement_attach(plan_updates, replaced=original, decision=decision)
        if original.state != CARD_STATE_ACTIVE:
            return None  # already ended (an earlier commit of this move, or the old procedure): a replay
        _existing_binding(original, project_ref=project_ref, decision=decision)
        candidate = dataclasses.replace(original, card_revision=original.card_revision + 1,
                                        control_card=None, state=CARD_STATE_REVOKED)
        action = "revoke"
    else:
        _existing_binding(original, project_ref=project_ref, decision=decision)
        candidate = await _profile_candidate(host, original=original, active=active, decision=decision,
            profile=update["profile"], resource=update["resource"],
            given=update.get("given_operations", ()), keep_current=update.get("keep_current", False))
        action = "update"
    candidate = _stamp(original, candidate, kind=kind, actor_subject=actor_subject,
        project_ref=project_ref, request_id=request_id, now=now,
        profile=update.get("profile", ""), resource=update.get("resource", ""))
    shape = candidate_shape_refusal(action, original.to_dict(), candidate.to_dict())
    if shape is not None:
        raise _refuse(shape)
    return {"member": group_member(original=original, candidate=candidate, action=action)}


__all__ = ["AGENT_ATTACH_OPERATION", "AGENT_ATTACH_SCOPED_OPERATION", "AGENT_DETACH_OPERATION",
    "AGENT_PROFILE_OPERATION", "AGENT_REMOVE_OPERATION", "AGENT_REVOKE_REPLACED_OPERATION",
    "AGENT_REVOKE_SCOPED_OPERATION",
    "AGENT_UPDATE_STEPS", "APPLY_AGENT_PROFILE", "PROFILE_OPTIONS", "ATTACH_AGENT", "ATTACH_SCOPED_AGENT", "DETACH_AGENT",
    "REMOVE_AGENT", "REVOKE_REPLACED_AGENT", "REVOKE_SCOPED_AGENT", "build_agent_lifecycle_update", "profile_options_valid"]
