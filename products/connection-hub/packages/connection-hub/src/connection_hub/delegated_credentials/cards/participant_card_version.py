"""W661 piece 2: ``card_version``, Problem Board's STAGE / PUBLISH / ROLLBACK of one Card save.

PB calls the Hub; the Hub never calls PB during a save (design v2, contract
v6.2). It replaces, for PB's save path, the Hub-to-PB ``plan-authorize`` and
``transaction_authority`` pulls and the Hub's intent copy of the Card:

- authenticates exactly like ``card_lifecycle_plan``: the caller is the
  admission proof's service id, the proof covers the digest of every request
  field, the nonce is durable and single-use, and the request is frozen
  before any await; a caller saves only in scopes its descriptor entitles it
  to plan in (``plan_scope_prefix``);
- STAGE: PB authorized the save by role, so the request carries PB's
  ``delegable_grants`` (and the project Control locator), and the Hub turns
  them into one allow per step for the generic planner (W594). The planner
  builds each new version from its base (``original_revision`` is the
  contract's ``base_version``); piece 1's store then writes it, not yet final,
  under the Card's lock. The answer carries version links. Problem Board can
  request bounded pre-save drift evidence beside those links with
  ``stage_with_drift``;
- PUBLISH and ROLLBACK carry the ``txn`` alone: piece 1's marker names the
  members, so nothing is listed and no Card value travels back;
- Hub effects (section 4a): ``handle_binding`` and the whole Save's net-added
  ``invocation_policy`` effects. Policies are prepared only inside STAGE,
  under ``txn:authority.key``; PUBLISH records every result before exposing
  the revision, and pre-decision ROLLBACK releases every prepare.

Every authenticated answer is signed (``card-version-answer.v1``, the shared
participant answer under ``AnswerContract.CARD_VERSION``), refusals included.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from service_foundation.coordination.durable_wire import canonical_json_bytes, sha256_hex
from service_foundation.coordination.participant_answer import AnswerContract
from service_foundation.coordination.participant_answer import request_digest as shared_request_digest
from service_foundation.coordination.participant_answer import sign_participant_answer

from ..admission import AdmissionRequest, ServiceProof, verify_admission_request
from ..catalog.reservations import catalog_version_digest
from ..durable_io import cancellation_safe_await
from ..project_authorization import (
    LifecyclePlanAuthorization, LifecyclePlanAuthorizationRequest, ProjectAuthorizationDecision,
    ProjectAuthorizationError, ProjectControlLocator,
)
from .effect_targets import CREDENTIAL_ISSUE_SUPERSEDED
from .lifecycle_plan_operation import MAX_REQUEST_BYTES, MAX_STEPS, _Refused as _StepsRefused, plan_steps
from .model import CARD_STATE_ACTIVE, CardAuthority
from .participant_effects import ParticipantEffectRefused
from .participant_operation import MAX_SKEW_SECONDS, ParticipantCaller
from .save_preview import (ANSWER_SCHEMA_V2, REQUEST_FIELDS_V2, REQUEST_SCHEMA_V2,
                           SavePreview, valid_v2_request)

_LOGGER = logging.getLogger("connection_hub.delegated_cards.participant_card_version")

OPERATION = "card_version"
REQUEST_SCHEMA = "card-version-request.v1"
ANSWER_SCHEMA = "card-version-answer.v1"
DIRECTION = "hub-to-authority"
REQUEST_FIELDS = ("schema", "op", "request_echo", "scope", "txn", "request_id", "at", "catalog", "actor_subject",
                  "actor_kind", "delegable_grants", "project_control", "creations", "updates", "links",
                  "compensation_at")
STAGE_FIELDS = ("request_id", "at", "catalog", "actor_subject", "actor_kind", "delegable_grants", "project_control",
                "creations", "updates")
# The answer echoes only the call's identity (AnswerContract.CARD_VERSION); request_digest binds the rest.
ECHO_FIELDS = ("op", "request_echo", "scope", "txn")
PROOF_FIELDS = frozenset({"service_id", "timestamp", "nonce", "signature"})
STAGE_WITH_DRIFT = "stage_with_drift"
_STAGE_OPS = frozenset({"stage", STAGE_WITH_DRIFT})
OPS = _STAGE_OPS | {"publish", "rollback", "outcome", "compensate"}
MAX_GRANTS = 256
_TXN = re.compile(r"[a-z0-9-]{32,128}\Z")
_ECHO = re.compile(r"[0-9a-f]{32,128}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_BOUNDED = 256

# The contract's codes (section 3-5). A planner refusal that means "the base is
# not what PB authorized against" is card_changed; any other is edit_invalid.
REFUSALS = {"save_preview_unsupported": 409, "save_preview_invalid": 400,
            "save_preview_stale": 409, "save_preview_overflow": 413,
            "save_preview_policy_unavailable": 503,
            "txn_closed": 409, "txn_unknown": 404, "card_changed": 409, "stage_catalog_moved": 409,
            "edit_invalid": 422, "effects_pending": 503, "storage_unavailable": 503,
            "request_scope_invalid": 403, "stage_txn_conflict": 409, "txn_not_staged": 409,
            # v6.3 items 5 and 7 (Ops 19:21Z): a link that is not its version file; a compensation that a
            # successor version superseded, or that this version cannot take (no recorded base, or credentials).
            "card_version_link_mismatch": 409, "compensation_superseded": 409, "compensation_unsupported": 409,
            # S5 (EMain 18:27Z): the person sees why a manual edit was refused; a fixed code, no free text.
            "card_edit_admin_grant_role_only": 409, "invocation_mode_required": 409,
            "invocation_modes_invalid": 400, "invocation_policy_unavailable": 503,
            # W872 live (20:06Z): a policy whose earlier Card change is not settled yet is named as that, not as
            # card_changed, so the editor can say what blocked the Save.
            "invocation_policy_earlier_change_undecided": 409,
            # W918: an agent Card's save names why it was refused (operator: each refusal shows its named
            # reason): a personal MCP server only its owner changes, an addition only its owner can prove,
            # and an owner's authority proof that does not verify for this edit.
            "card_custom_mcp_owner_only": 403, "card_grantor_inventory_unavailable": 409,
            "card_grantor_proof_invalid": 409,
            # W941 rehearsal: an addition beyond what this saver may add is named, not collapsed to edit_invalid.
            "delegated_access_grants_not_delegable": 409,
            # W997: actions selected without the grants they declare are named, not collapsed to edit_invalid.
            "invalid_named_service_operation_selection": 409}
# Planner refusals STAGE names as they are (fixed codes, no request content), instead of edit_invalid.
_NAMED_PLANNER_REFUSALS = frozenset({"card_edit_admin_grant_role_only", "card_custom_mcp_owner_only",
                                     "card_grantor_inventory_unavailable", "card_grantor_proof_invalid",
                                     "delegated_access_grants_not_delegable",
                                     "invalid_named_service_operation_selection"})
# W941: the one refusal that also names what it refused: the permission names (never values or request
# content), sorted, at most this many, each a plain grant name. Anything else is left out, never sent.
GRANTS_NAMED_REFUSAL = "delegated_access_grants_not_delegable"
MAX_REFUSED_GRANTS = 32
_GRANT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:*/-]{0,127}\Z")
# W997: the selection refusal names each action selected without its grants, as
# {namespace, operation, grants}: plain names only, sorted, at most this many actions.
OPERATIONS_NAMED_REFUSAL = "invalid_named_service_operation_selection"
MAX_REFUSED_OPERATIONS = 32
# Store codes PB sees under the contract's name: a txn staged under another scope or caller is out of scope.
_ALIASES = {"txn_scope_mismatch": "request_scope_invalid"}
_CARD_CHANGED = frozenset({"card_plan_original_revision_changed", "card_plan_update_target_absent",
                           "card_plan_target_exists", "card_plan_revision_invalid",
                           "card_effect_target_revision_moved", "card_plan_reset_control_moved",
                           "card_plan_reset_display_moved"})
_UNAVAILABLE = frozenset({"delegated_catalog_unavailable", "delegated_cards_unavailable"})
HANDLE_BINDING = "handle_binding"

Planner = Callable[..., Awaitable[Mapping[str, Any]]]


class CardVersionRefused(Exception):
    """A named contract refusal, raised by this handler or by piece 1's store."""

    def __init__(self, code: str, *, grants: Any = None, operations: Any = None) -> None:
        super().__init__(code)
        code = _ALIASES.get(code, code)
        self.code = code if code in REFUSALS else "storage_unavailable"
        self.grants = refused_grant_names(grants) if self.code == GRANTS_NAMED_REFUSAL else ()
        self.operations = refused_operations(operations) if self.code == OPERATIONS_NAMED_REFUSAL else ()


def refused_grant_names(grants: Any) -> tuple[str, ...]:
    """The permission names a not-delegable refusal carries: plain names only, sorted, bounded (W941)."""
    if not isinstance(grants, (list, tuple, set, frozenset)):
        return ()
    names = sorted({grant for grant in grants if isinstance(grant, str) and _GRANT_NAME.match(grant)})
    return tuple(names[:MAX_REFUSED_GRANTS])


def refused_operations(operations: Any) -> tuple[dict[str, Any], ...]:
    """The actions a selection refusal names, each with its missing grants (W997).

    Each row is ``{namespace, operation, grants}`` with plain names only and its
    grants sorted and bounded; a row with any other value is left out, never sent.
    The rows are distinct, sorted and at most ``MAX_REFUSED_OPERATIONS``."""
    if not isinstance(operations, (list, tuple)):
        return ()
    rows: dict[tuple[str, str], tuple[str, ...]] = {}
    for row in operations:
        if not isinstance(row, Mapping):
            continue
        namespace, operation = row.get("namespace"), row.get("operation")
        if not all(isinstance(value, str) and _GRANT_NAME.match(value) for value in (namespace, operation)):
            continue
        grants = refused_grant_names(row.get("grants"))
        if grants and (namespace, operation) not in rows:
            rows[(namespace, operation)] = grants
    return tuple({"namespace": namespace, "operation": operation, "grants": list(grants)}
                 for (namespace, operation), grants in sorted(rows.items())[:MAX_REFUSED_OPERATIONS])


class _AlreadyApplied(Exception):
    """STAGE found every update already holding (v6.3 item 6): answered ``already_applied``, not a refusal."""


class CardVersionStore(Protocol):
    """Piece 1's (Ops) store, as piece 2 calls it. Every call runs under the members' Card locks.

    ``effects`` are opaque to the store. STAGE writes the marker ``staging``
    first, naming the members and the effects (Infra K4), and only then calls
    ``prepare``, writes the not-yet-final bodies and sets ``staged``. So
    nothing ``prepare`` writes (an agent's re-wrap) exists without a marker
    that names it. The store hands each effect without a recorded result to
    ``apply`` (PUBLISH, or ROLLBACK finding ``published``) and records the
    named result. ROLLBACK of ``staging`` or ``staged`` hands every effect to
    ``release``, then deletes the bodies and the marker. Every mutating path
    runs drained, under the Card locks. ``scope`` and ``caller`` are the
    authenticated binding: STAGE records them in the marker, and a replay,
    PUBLISH or ROLLBACK that names another refuses ``txn_scope_mismatch``.
    ROLLBACK also gets STAGE's answer ``links`` and STAGE's ``at``: a
    completed PUBLISH removes the marker, and the version file they name
    (carrying this txn) then answers ``already_published`` (EMain D2).
    ``outcome`` (v6.3 item 5) reads, under the linked Cards' locks and writing
    nothing, whether the txn is ``published``, ``staged``/``staging`` or
    ``unknown_txn``, and whether each Card's current version is this txn's.
    ``compensate`` (item 7) restores each Card's pre-txn content as a new
    version, only while every current version is exactly this txn's.
    """

    async def stage(self, txn: str, *, request_id: str, request_digest: str, catalog: Mapping[str, Any],
                    actor_subject: str, actor_kind: str, members: Sequence[Mapping[str, Any]],
                    effects: Sequence[Mapping[str, Any]], prepare: Callable[[], Awaitable[None]],
                    at: datetime, scope: str, caller: str,
                    reads: Sequence[Mapping[str, Any]] = ()) -> Mapping[str, Any]: ...

    async def publish(self, txn: str, *, scope: str, caller: str,
                      apply: Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[str]]) -> Mapping[str, Any]: ...

    async def rollback(self, txn: str, *, scope: str, caller: str, links: Sequence[Mapping[str, Any]],
                       at: datetime, apply: Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[str]],
                       release: Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[None]]
                       ) -> Mapping[str, Any]: ...

    async def outcome(self, txn: str, *, scope: str, caller: str, links: Sequence[Mapping[str, Any]],
                      at: datetime) -> Mapping[str, Any]: ...

    async def compensate(self, txn: str, *, scope: str, caller: str, links: Sequence[Mapping[str, Any]],
                         at: datetime, compensation_at: datetime) -> Mapping[str, Any]: ...

    async def read_current(self, subject_hash: str, access_id: str) -> Mapping[str, Any] | None: ...


def card_version_request_digest(request: Mapping[str, Any]) -> str:
    """The shared helper's digest of exactly the unsigned request fields, under the closed CARD_VERSION contract."""
    v2 = request.get("schema") == REQUEST_SCHEMA_V2
    fields = REQUEST_FIELDS_V2 if v2 else REQUEST_FIELDS
    return shared_request_digest({name: request[name] for name in fields},
                                 contract=AnswerContract.CARD_VERSION_V2 if v2 else AnswerContract.CARD_VERSION)


def _bounded(value: Any) -> bool:
    return type(value) is str and 0 < len(value) <= _BOUNDED and value.isprintable()


def _at(value: Any) -> datetime | None:
    """STAGE's ``at``: the request's own time, ISO 8601 with an offset (EMain 16:41Z). A retry sends the same."""
    if not _bounded(value):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def stage_digest(data: Mapping[str, Any]) -> str:
    """The STAGE content binding: every request field but the per-call ``request_echo``.

    A retry of the same save (a fresh echo and nonce) has the same stage digest, so the store finds its own
    marker; a different edit under the same txn does not (stage_txn_conflict). The signed answer still
    binds the exact call through ``request_digest``.

    W918 H1: an agent Card owner's ``grantor_proof`` is an attestation of the edit, not part of it: a retry
    of the same Save carries the Hub's fresh proof, so the digest leaves it out. Every STAGE still verifies
    the proof it receives against this edit.
    """
    content = {name: data[name] for name in REQUEST_FIELDS
               if name not in ("schema", "op", "request_echo", "links", "compensation_at")}
    if isinstance(content.get("updates"), list):
        content["updates"] = [{key: value for key, value in update.items() if key != "grantor_proof"}
                              if isinstance(update, Mapping) else update for update in content["updates"]]
    return sha256_hex(canonical_json_bytes(content))


def _valid_stage(data: Mapping[str, Any]) -> bool:
    catalog, grants, control = data["catalog"], data["delegable_grants"], data["project_control"]
    creations, updates = data["creations"], data["updates"]
    return (_bounded(data["request_id"]) and _at(data["at"]) is not None and _bounded(data["actor_subject"])
            and data["actor_subject"] == data["actor_subject"].strip()
            and data["actor_kind"] in ("caller", "grantor")
            and isinstance(catalog, Mapping) and set(catalog) == {"version", "content_hash"}
            and _bounded(catalog["version"]) and type(catalog["content_hash"]) is str
            and bool(_HASH.fullmatch(catalog["content_hash"]))
            and type(grants) is list and len(grants) <= MAX_GRANTS and all(_bounded(grant) for grant in grants)
            and (control is None or isinstance(control, Mapping) and set(control) == {"control_id", "holder_subject"}
                 and all(_bounded(control[name]) for name in control))
            and type(creations) is list and type(updates) is list
            and 1 <= len(creations) + len(updates) <= MAX_STEPS
            and all(isinstance(item, Mapping) for item in (*creations, *updates)))


def _valid_links(links: Any) -> bool:
    """ROLLBACK's links: exactly STAGE's answer, which PB keeps in its DECIDED row (EMain D2); [] when it has none.

    A STAGE link names its fenced base_version too; ROLLBACK accepts it as returned and does not use it.
    """
    return (type(links) is list and len(links) <= MAX_STEPS and all(
        isinstance(link, Mapping) and set(link) - {"base_version"} == {"card", "version", "checksum"}
        and (link.get("base_version") is None
             or type(link["base_version"]) is int and link["base_version"] >= 1)
        and isinstance(link["card"], Mapping) and set(link["card"]) == {"subject_hash", "access_id"}
        and _bounded(link["card"]["subject_hash"]) and _bounded(link["card"]["access_id"])
        and type(link["version"]) is int and link["version"] >= 1 and _bounded(link["checksum"])
        for link in links))


def _valid_request(data: Any) -> bool:
    if not isinstance(data, Mapping) or set(data) != set(REQUEST_FIELDS) | {"service_proof"}:
        return False
    proof = data["service_proof"]
    if (not isinstance(proof, Mapping) or set(proof) != PROOF_FIELDS
            or any(type(proof[name]) is not str for name in PROOF_FIELDS)):
        return False
    if (data["schema"] != REQUEST_SCHEMA or data["op"] not in OPS or type(data["request_echo"]) is not str
            or not _ECHO.fullmatch(data["request_echo"]) or not _bounded(data["scope"])
            or type(data["txn"]) is not str or not _TXN.fullmatch(data["txn"])):
        return False
    if len(canonical_json_bytes({name: data[name] for name in REQUEST_FIELDS})) > MAX_REQUEST_BYTES:
        return False
    if data["op"] != "compensate" and data["compensation_at"] is not None:
        return False
    if data["op"] in _STAGE_OPS:
        return _valid_stage(data) and data["links"] is None
    # PUBLISH names the txn alone (its marker names the members). ROLLBACK also carries STAGE's answer
    # links, so it can find a version whose marker a completed PUBLISH already removed (EMain D2).
    if data["op"] == "publish":
        return data["links"] is None and all(data[name] is None for name in STAGE_FIELDS)
    # ROLLBACK also carries STAGE's `at`: the version file name derives from it (Ops, D2). OUTCOME (v6.3 item 5)
    # carries the same pair; COMPENSATE (item 7) also its own time and at least one link.
    if data["op"] == "compensate" and (not data["links"] or _at(data["compensation_at"]) is None):
        return False
    return (_valid_links(data["links"]) and _at(data["at"]) is not None
            and all(data[name] is None for name in STAGE_FIELDS if name != "at"))


def _unsigned_refusal(code: str, status: int) -> dict[str, Any]:
    return {"ok": False, "status": status, "error": {"code": code}}


def _refusal(code: str, grants: Sequence[str] = (), operations: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    code = code if code in REFUSALS else "storage_unavailable"
    result = {"kind": "refused", "code": code, "status": REFUSALS[code]}
    if code == GRANTS_NAMED_REFUSAL and grants:
        result["grants"] = list(grants)  # W941: the person sees which permissions were beyond the saver's
    if code == OPERATIONS_NAMED_REFUSAL and operations:
        result["operations"] = [dict(row) for row in operations]  # W997: each action and the grants it lacks
    return result


def _links(answer: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The store's member links, and nothing else: no Card field leaves the Hub."""
    members = answer.get("members") if isinstance(answer, Mapping) else None
    if not isinstance(members, (list, tuple)):
        raise CardVersionRefused("storage_unavailable")
    links = []
    for member in members:
        card = member.get("card") if isinstance(member, Mapping) else None
        if (not isinstance(card, Mapping) or type(member.get("version")) is not int
                or type(member.get("checksum")) is not str):
            raise CardVersionRefused("storage_unavailable")
        links.append({"card": {"subject_hash": card["subject_hash"], "access_id": card["access_id"]},
                      "version": member["version"], "checksum": member["checksum"]})
    return links


def _outcome_links(answer: Mapping[str, Any], sent: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """OUTCOME's member links, each with ``current``: whether the Card's current version is this txn's.

    When both PB and the store name members, they are the same links (Mint, 19:45Z): another Card or version
    is refused, never passed through. ``unknown_txn`` names none; with ``links: []`` the marker names its own.
    """
    members = answer.get("members")
    links = _links(answer)
    if any(type(member.get("current")) is not bool for member in members):
        raise CardVersionRefused("storage_unavailable")
    if sent and links and sorted(map(canonical_json_bytes, links)) != sorted(map(canonical_json_bytes, sent)):
        raise CardVersionRefused("storage_unavailable")
    return [{**link, "current": member["current"]} for link, member in zip(links, members)]


def _reset_reads(updates: Sequence[Mapping[str, Any]], plan_reads: Sequence[Mapping[str, Any]]
                 ) -> list[dict[str, Any]]:
    """The Controls a My Reset was computed from, as store read members: locked and fenced, never written.

    Only a reset's own Control is fenced (EMain, 18:10Z); the planner's other reads (chain parents) are not.
    """
    wanted = {(update["control"]["subject_hash"], update["control"]["access_id"])
              for update in updates if update.get("kind") == "reset_to_control"}
    reads = [{"card": {"subject_hash": read["subject_hash"], "access_id": read["access_id"]},
              "version": read["revision"]}
             for read in plan_reads if (read.get("subject_hash"), read.get("access_id")) in wanted]
    if len(reads) != len(wanted):
        raise CardVersionRefused("edit_invalid")  # a reset whose Control the planner did not read: never unfenced
    return reads


def _agent_parent_reads(updates: Sequence[Mapping[str, Any]], cards: Sequence[Mapping[str, Any]],
                        plan_reads: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """W918 H2: the project Control an agent Card's bound was computed from, fenced like a reset's Control.

    The planner bounds an agent Card's save by the resources its project Control P lists; P must not move
    between PLAN and COMMIT unseen, so its exact read is a locked, fenced, never-written read member.
    """
    from .store import subject_hash_for

    # Every entrance that bounds an agent Card by P: its own edit, and its W850 role follow (a role_selection
    # whose target is the agent Card itself; a person's role change targets the person and is not this).
    targets = {(update["subject_hash"], update["access_id"]) for update in updates
               if update.get("kind") == "reselect_agent_card"
               or update.get("kind") == "role_selection" and update.get("target_subject") == update.get("access_id")}
    wanted = set()
    for card in cards:
        if (card["subject_hash"], card["access_id"]) not in targets:
            continue
        binding = (card.get("candidate") or {}).get("control_card")
        if not isinstance(binding, Mapping):
            raise CardVersionRefused("edit_invalid")
        holder = str(binding.get("holder_subject") or "") or str(card["candidate"].get("grantor_subject") or "")
        wanted.add((subject_hash_for(holder), str(binding.get("control_id") or "")))
    reads = [{"card": {"subject_hash": read["subject_hash"], "access_id": read["access_id"]},
              "version": read["revision"]}
             for read in plan_reads if (read.get("subject_hash"), read.get("access_id")) in wanted]
    if len(reads) != len(wanted):
        raise CardVersionRefused("edit_invalid")  # an agent save whose P the planner did not read: never unfenced
    return reads


def invitation_seed_evidence(creations: list[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], dict[str, dict]]:
    """W746: a join's person Control seeded from an invitation names the redeemer's verified email digest.

    The planner binds the pending invitation Card to the redeemer by
    ``decision.evidence["invitation_email_digest"]`` (as the legacy PLAN callback supplied it). On STAGE, PB
    sends that digest as ``identity.invitation.email_digest`` of the seed creation: it is the
    normalized_email_digest of the provider-verified session email PB's admission matched to the invitation.
    It is lifted out of the identity here, so the planner sees the identity it always checked, and becomes
    that one step's evidence. Every other creation is returned as it came.
    """
    planned: list[Mapping[str, Any]] = []
    evidence: dict[str, dict] = {}
    for creation in creations:
        identity = creation.get("identity")
        named = identity.get("invitation") if isinstance(identity, Mapping) else None
        seed = (creation.get("kind") == "project_person_control" and isinstance(identity, Mapping)
                and identity.get("seed_origin") == "invitation")
        if (isinstance(identity, Mapping) and "email_digest" in identity
                or not seed and isinstance(named, Mapping) and "email_digest" in named):
            # Only the invitation seed's identity.invitation may carry it. The identity's top level (seed or
            # not) and every other kind refuse by name, never ignored (CodeApp, W746 review).
            raise _StepsRefused("card_plan_invitation_email_digest_misplaced", 400)
        if seed and isinstance(named, Mapping) and "email_digest" in named:
            email_digest = named["email_digest"]
            if type(email_digest) is not str or not _HASH.fullmatch(email_digest):
                raise _StepsRefused("card_plan_invitation_seed_invalid", 400)
            named = {key: value for key, value in named.items() if key != "email_digest"}
            creation = {**creation, "identity": {**identity, "invitation": named}}
            evidence[str(creation.get("ref"))] = {"invitation_ref": named.get("invitation_ref"),
                                                  "invitation_email_digest": email_digest}
        planned.append(creation)
    return planned, evidence


def stage_authorization(data: Mapping[str, Any], digest: str) -> LifecyclePlanAuthorization:
    """PB's role decision as the planner's envelope: one allow per step, bounded by PB's delegable grants.

    PB authorized the save by the actor's committed role before STAGE
    (contract section 6, step 2); the request is authenticated, so the Hub
    asks nothing back. Each step keeps only those grants and the project
    Control locator PB named; nothing here widens them.
    """
    creations, seeds = invitation_seed_evidence(list(data["creations"]))
    from ..my_card_person_properties_plan import SETTINGS_STEP, settings_update_valid
    settings_evidence = {}
    for index, update in enumerate(data["updates"]):
        mixed_settings = (update.get("kind") == "reselect"
                          and isinstance(update.get("selection"), Mapping)
                          and "properties" in update["selection"])
        if update.get("kind") == SETTINGS_STEP or mixed_settings:
            if (not mixed_settings and not settings_update_valid(update)) or _at(data.get("at")) is None:
                raise _StepsRefused("card_plan_person_settings_invalid", 400)
            settings_evidence[f"update:{index}"] = {
                "source": "card-version-stage", "request_digest": digest,
                "person_settings_at": data["at"],
            }
    steps = plan_steps(creations, list(data["updates"]))
    request = LifecyclePlanAuthorizationRequest(
        actor_subject=data["actor_subject"], project_ref=data["scope"], request_id=data["request_id"],
        request_digest=digest, steps=steps)
    locator = ProjectControlLocator.from_mapping(data["project_control"])
    return LifecyclePlanAuthorization(request=request, decisions=tuple(
        (step.ref, ProjectAuthorizationDecision.allow(
            request.step_request(step), delegable_grants=tuple(data["delegable_grants"]), project_control=locator,
            # W746: only an invitation seed step carries evidence; every other decision is as before.
            evidence=({"source": "card-version-stage", "request_digest": digest, **seeds[step.ref]}
                      if step.ref in seeds else settings_evidence.get(step.ref))))
        for step in steps))


class CardVersionOperation:
    """``answer(data)`` for ``card_version``; bound by the composition root."""

    def __init__(self, *, callers: Mapping[str, ParticipantCaller], store: CardVersionStore, planner: Planner,
                 host: Any, credential_handles: Any, nonces: Any, clock: Callable[[], float],
                 nonce_prefix: str = "connection-hub:card-version:nonce:") -> None:
        self._callers = dict(callers)
        self._store = store
        self._planner = planner
        self._host = host
        self._handles = credential_handles
        self._nonces = nonces
        self._clock = clock
        self._nonce_prefix = nonce_prefix

    async def answer(self, data: Any) -> dict[str, Any]:
        try:  # frozen before any await
            data = json.loads(json.dumps(dict(data), allow_nan=False)) if isinstance(data, Mapping) else None
        except (TypeError, ValueError):
            data = None
        try:
            valid = valid_v2_request(data) if data and data.get("schema") == REQUEST_SCHEMA_V2 else _valid_request(data)
        except Exception:  # noqa: BLE001 - a non-canonical request is invalid, by name
            valid = False
        if not valid:
            return _unsigned_refusal("card_version_request_invalid", 400)
        raw_proof = data["service_proof"]
        caller = self._callers.get(raw_proof["service_id"])
        if caller is None:
            return _unsigned_refusal("card_participant_caller_unknown", 403)
        digest = card_version_request_digest(data)
        proof = ServiceProof(**{name: raw_proof[name] for name in PROOF_FIELDS})
        schema = data["schema"]
        verdict = verify_admission_request(
            secret=caller.request_secret, proof=proof, delegated_token=f"{schema}:{data['request_echo']}",
            request=AdmissionRequest(resource=caller.hub_resource, operation=OPERATION,
                                     invocation_id=data["request_echo"], request_digest=digest,
                                     approval_context={"protocol": schema}),
            max_clock_skew_seconds=MAX_SKEW_SECONDS, now=int(self._clock()))
        if not verdict.allowed:
            return _unsigned_refusal("card_participant_unauthenticated", 401)
        try:
            fresh = await self._nonces.set(f"{self._nonce_prefix}{caller.service_id}:{proof.nonce}", "1",
                                           ex=2 * MAX_SKEW_SECONDS, nx=True)
        except Exception:  # noqa: BLE001
            return _unsigned_refusal("card_participant_unavailable", 503)
        if not fresh:
            return _unsigned_refusal("card_participant_unauthenticated", 401)
        try:
            result = await self._dispatch(caller, data, digest)
        except CardVersionRefused as exc:
            result = _refusal(exc.code, exc.grants, exc.operations)
        except Exception:  # noqa: BLE001 - authenticated, so signed; never internal text
            result = _refusal("storage_unavailable")
        return self._signed(caller, data, digest, result)

    async def _dispatch(self, caller: ParticipantCaller, data: Mapping[str, Any], digest: str) -> dict[str, Any]:
        prefix = caller.plan_scope_prefix
        if not prefix or not data["scope"].startswith(prefix):
            raise CardVersionRefused("request_scope_invalid")
        # The marker records the authenticated caller and scope at STAGE; a replay, PUBLISH or ROLLBACK
        # naming another binding refuses txn_scope_mismatch and touches nothing (Infra finding 2).
        txn, binding = data["txn"], {"scope": data["scope"], "caller": caller.service_id}
        if data["schema"] == REQUEST_SCHEMA_V2:
            return await SavePreview(self).dispatch(caller, data)
        if data["op"] in _STAGE_OPS:
            if data["op"] == STAGE_WITH_DRIFT and caller.audience != "problem-board@1-0":
                raise CardVersionRefused("request_scope_invalid")
            try:
                return await self._stage(data, binding)
            except _AlreadyApplied:
                # v6.3 item 6: every update already holds; nothing staged, nothing written, no txn marker.
                return {"kind": "already_applied"}
        if data["op"] == "publish":
            answer = await self._store.publish(txn, **binding, apply=self._apply)
            return {"kind": "published", "members": _links(answer)}
        links = [{key: link[key] for key in ("card", "version", "checksum")} for link in data["links"]]
        if data["op"] == "outcome":
            answer = await self._store.outcome(txn, **binding, links=links, at=_at(data["at"]))
            state = answer.get("state") if isinstance(answer, Mapping) else None
            if state not in ("published", "staged", "staging", "unknown_txn"):
                raise CardVersionRefused("storage_unavailable")
            return {"kind": "outcome", "state": state, "members": _outcome_links(answer, links)}
        if data["op"] == "compensate":
            answer = await self._store.compensate(txn, **binding, links=links, at=_at(data["at"]),
                                                  compensation_at=_at(data["compensation_at"]))
            state = answer.get("state") if isinstance(answer, Mapping) else None
            if state not in ("compensated", "already_compensated"):
                raise CardVersionRefused("storage_unavailable")
            return {"kind": "compensation", "state": state, "members": _links(answer)}
        answer = await self._store.rollback(txn, **binding, links=links, at=_at(data["at"]),
                                            apply=self._apply, release=self._release)
        state = answer.get("state") if isinstance(answer, Mapping) else None
        if state not in ("rolled_back", "already_published", "unknown_txn"):
            raise CardVersionRefused("storage_unavailable")
        return {"kind": "rollback", "state": state}

    async def _stage(self, data: Mapping[str, Any], binding: Mapping[str, str]) -> dict[str, Any]:
        txn, digest = data["txn"], stage_digest(data)
        with_drift = data["op"] == STAGE_WITH_DRIFT
        try:
            authorization = stage_authorization(data, digest)
        except (ProjectAuthorizationError, _StepsRefused):
            raise CardVersionRefused("edit_invalid") from None
        planned = await self._planner(self._host, project_ref=data["scope"],
                                      creations=invitation_seed_evidence(list(data["creations"]))[0],
                                      updates=list(data["updates"]), actor_subject=data["actor_subject"],
                                      actor_kind=data["actor_kind"], request_id=data["request_id"],
                                      authorization=authorization,
                                      **({"include_board_drift": True} if with_drift else {}))
        if not isinstance(planned, Mapping) or planned.get("ok") is not True:
            code = planned.get("error") if isinstance(planned, Mapping) else None
            if code in _CARD_CHANGED:
                raise CardVersionRefused("card_changed")
            if code in _NAMED_PLANNER_REFUSALS:
                raise CardVersionRefused(code, grants=planned.get("grants"), operations=planned.get("operations"))
            if code == "card_plan_already_applied":
                raise _AlreadyApplied
            if code == "card_plan_catalog_moved":  # W723: the reviewed catalog is no longer the active one
                raise CardVersionRefused("stage_catalog_moved")
            # W768: name the planner's own fixed refusal code, never request content, so a
            # collapsed edit_invalid says which check refused it.
            _LOGGER.warning("card_version stage refused by the planner: txn=%s code=%s",
                            txn, code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,80}", code) else "-")
            raise CardVersionRefused("storage_unavailable" if code in _UNAVAILABLE else "edit_invalid")
        plan = planned["plan"]
        catalog = data["catalog"]
        if plan["catalog_digest"] != catalog_version_digest(catalog["version"], catalog["content_hash"]):
            raise CardVersionRefused("stage_catalog_moved")
        cards = plan["candidate_value"]["cards"]
        # Operator, W661 Q2 (verbatim: "661 Q2: B"): an invitation recreating a person's C or My on its stable
        # id is fenced on the version the planner read, so a racing save refuses card_changed and the
        # inviter's retry overwrites. A truly absent id stages with base_version null.
        members = [{"subject_hash": card["subject_hash"], "access_id": card["access_id"],
                    "base_version": None if card["original_absent"] else card["original_revision"],
                    "value": card["candidate"]}
                   for card in cards]
        effects = await self._effects(cards, at=_at(data["at"]))
        effects.extend(await self._policy_effects(cards, data["updates"]))
        reads = _reset_reads(data["updates"], plan.get("reads") or ())
        fenced = {(read["card"]["subject_hash"], read["card"]["access_id"]) for read in reads}
        reads += [read for read in _agent_parent_reads(data["updates"], cards, plan.get("reads") or ())
                  if (read["card"]["subject_hash"], read["card"]["access_id"]) not in fenced]

        async def prepare() -> None:
            for effect in effects:
                await self._prepare(txn, effect)

        answer = await self._store.stage(
            txn, request_id=data["request_id"], request_digest=digest, catalog=dict(catalog),
            actor_subject=data["actor_subject"], actor_kind=data["actor_kind"], members=members,
            effects=effects, prepare=prepare, at=_at(data["at"]), **binding, **({"reads": reads} if reads else {}))
        # Each STAGE link also names the exact version STAGE fenced (null for a creation or an upsert): PB needs
        # it for an update whose base the Hub read itself (role_selection), and keeps it for ROLLBACK.
        bases = {(member["subject_hash"], member["access_id"]): member["base_version"] for member in members}
        links = _links(answer)
        if {(link["card"]["subject_hash"], link["card"]["access_id"]) for link in links} != set(bases):
            raise CardVersionRefused("storage_unavailable")
        staged = []
        evidence = []
        pre_save_drift = plan.get("board_drift", {}) if with_drift else {}
        ongoing_cards = {
            (card["subject_hash"], card["access_id"]) for card in cards
            if card["action"] in ("update", "attach")
        } if with_drift else set()
        for link in links:
            key = (link["card"]["subject_hash"], link["card"]["access_id"])
            staged_link = {**link, "base_version": bases[key]}
            staged.append(staged_link)
            if bases[key] is not None and key in ongoing_cards and key in pre_save_drift:
                evidence.append({**staged_link, **pre_save_drift[key]})
        result = {"kind": "staged", "members": staged}
        if with_drift:
            result["drift_evidence"] = evidence
        return result

    async def _effects(self, cards: Sequence[Mapping[str, Any]], *, at: datetime) -> list[dict[str, Any]]:
        """The save's Hub effects: ``handle_binding`` per edited credential-bearing Card, nothing else.

        An agent row's re-wrap envelope is prepared at the request's own ``at``, never this host's
        clock: a STAGE retry (the store calls ``prepare`` again on a ``staging`` marker) then prepares
        the identical envelope under the same ref, which the resident secret store answers as a replay.
        """
        produce = getattr(self._host, "_handle_binding_effects", None)
        if produce is None:
            return []
        pairs = []
        for card in cards:
            if not card["original_absent"]:
                original = await self._host._cards().load_current(card["access_id"],
                                                                  subject_hash=card["subject_hash"])
                pairs.append((original[0] if original is not None else None,
                              CardAuthority.from_mapping(card["candidate"])))
        effects = await produce(pairs)
        for effect in effects:
            if effect.get("kind") != HANDLE_BINDING:
                raise CardVersionRefused("edit_invalid")  # card_effect_adapter_unavailable: fail closed
        prepared_at = int(at.timestamp())
        return [{"kind": effect["kind"], "key": effect["key"], "access_id": effect["payload"]["access_id"],
                 "payload": {**effect["payload"],
                             "prepared_at": prepared_at if effect["payload"]["from_fingerprint"] else 0}}
                for effect in effects]

    async def _policy_effects(self, cards: Sequence[Mapping[str, Any]],
                              updates: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Derive actual added-operation policies from the planned Cards, never caller effect payloads."""
        from ..whole_card_save import WholeCardSaveRefused, added_invocation_modes
        effects = []
        for update in updates:
            if "expected_catalog_version" not in update and "invocation_modes" not in update:
                continue  # pre-existing non-screen lifecycle operations have their own effect rules
            if update.get("kind") not in {"reselect", "reselect_agent_card", "reselect_project_control",
                                          "reselect_invitation_control"}:
                continue
            card = next((item for item in cards if (item["subject_hash"], item["access_id"]) == (
                update["subject_hash"], update["access_id"])), None)
            if card is None or card["original_absent"]:
                raise CardVersionRefused("edit_invalid")
            loaded = await self._host._cards().load_current(card["access_id"], subject_hash=card["subject_hash"])
            if loaded is None or loaded[0].card_revision != card["original_revision"]:
                raise CardVersionRefused("card_changed")
            original, candidate = loaded[0], CardAuthority.from_mapping(card["candidate"])
            active = await self._host._active_catalog()
            if (update.get("expected_catalog_version") is not None
                    and update["expected_catalog_version"] != self._host._version_of(active)):
                raise CardVersionRefused("stage_catalog_moved")
            config = await self._host._catalog_config(active, owner_subject=original.grantor_subject)
            from ..project_identity_lifecycle import PROJECT_PERSON_MY_CARD_ISSUER_KIND
            bearing = (update["kind"] == "reselect_agent_card"
                       or update["kind"] == "reselect" and original.issuer_kind == PROJECT_PERSON_MY_CARD_ISSUER_KIND)
            try:
                # W872: a held operation's switched mode travels with the save and is its own policy effect.
                modes = added_invocation_modes(original=original, candidate=candidate, config=config,
                                               modes=update.get("invocation_modes"), policy_bearing=bearing,
                                               held_modes=True)
            except WholeCardSaveRefused as exc:
                raise CardVersionRefused(exc.reason) from None
            if not modes:
                continue
            if getattr(self._host, "_invocation_policies", None) is None:
                raise CardVersionRefused("invocation_policy_unavailable")
            from ..oauth_issuance import IssuanceRefused
            try:
                produced = await self._host._oauth_policy_effects(grantor=original.grantor_subject,
                    candidate=candidate, resource_operations={key: list(names) for key, names in modes.items()},
                    invocation_policies=modes)
            except IssuanceRefused:
                raise CardVersionRefused("invocation_modes_invalid") from None
            effects.extend({**effect, "access_id": candidate.access_id} for effect in produced)
        return effects

    def _policy_operation(self, name: str) -> Any:
        operation = getattr(getattr(self._host, "_invocation_policies", None), name, None)
        if not callable(operation):
            raise CardVersionRefused("invocation_policy_unavailable")
        return operation

    @staticmethod
    def _policy_authority(effect: Mapping[str, Any]) -> Any:
        from connection_hub.invocation_policy.models import InvocationAuthority
        authority = InvocationAuthority.from_mapping(effect["payload"]["authority"])
        if authority.access_id != effect["access_id"] or authority.key != effect["key"]:
            raise CardVersionRefused("effects_pending")
        return authority

    def _operation(self, name: str) -> Any:
        operation = getattr(self._handles, name, None)
        if operation is None:
            raise CardVersionRefused("edit_invalid")  # card_effect_adapter_unavailable
        return operation

    async def _mutate(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """One handle-store write, finished even if the caller is cancelled (Infra K4).

        Inside the store's drain scope the write is tracked, so the Card locks are
        not released until it has returned; a cancellation never leaves half of it.
        """
        return await cancellation_safe_await(self._operation(name)(*args, **kwargs))

    async def _prepare(self, txn: str, effect: Mapping[str, Any]) -> None:
        """STAGE: the row is still exactly the pinned identity; an agent row's AFTER envelope is prepared now."""
        payload = effect["payload"]
        if effect["kind"] == "invocation_policy":
            from connection_hub.invocation_policy.service import InvocationPolicyConflict
            try:
                await cancellation_safe_await(self._policy_operation("prepare_policy_change")(
                    owner_subject=payload["owner_subject"], authority=self._policy_authority(effect),
                    mode=payload["mode"], expected_revision=payload["expected_revision"],
                    change_id=f"{txn}:{effect['key']}"))
            except InvocationPolicyConflict as exc:
                if exc.reason == "invocation_policy_earlier_change_undecided":
                    raise CardVersionRefused("invocation_policy_earlier_change_undecided") from None
                raise CardVersionRefused("card_changed") from None
            return
        identity = await self._operation("binding_identity")(payload["access_id"])
        if not isinstance(identity, Mapping) or (identity.get("from_identity"), identity.get("from_revision"),
                                                 identity.get("from_expires_at")) != (
                payload["from_identity"], payload["from_revision"], payload["from_expires_at"]):
            raise CardVersionRefused("card_changed")
        if payload["from_fingerprint"]:
            try:
                await self._mutate("stage_rewrap", txn, payload["access_id"], payload)
            except ParticipantEffectRefused:
                raise CardVersionRefused("edit_invalid") from None

    async def _apply(self, effect: Mapping[str, Any], marker: Mapping[str, Any]) -> str:
        """PUBLISH: one effect, answered by its named result or ``effects_pending`` (contract section 4).

        Any failure of the handle store is ``effects_pending``: the effect stays unrecorded, and the txn's
        PUBLISH retry or ROLLBACK runs it again (it is idempotent by txn and key).
        """
        try:
            return await self._apply_once(effect, marker)
        except CardVersionRefused:
            raise
        except Exception:  # noqa: BLE001 - the handle store's own fault, never internal text to PB
            raise CardVersionRefused("effects_pending") from None

    async def _apply_once(self, effect: Mapping[str, Any], marker: Mapping[str, Any]) -> str:
        """Move the row only while current.json still names this txn's version of the Card."""
        payload, txn = effect["payload"], marker["txn"]
        member = next((member for member in marker["members"]
                       if member["card"]["access_id"] == effect["access_id"]), None)
        if member is None:
            raise CardVersionRefused("effects_pending")
        current = await self._store.read_current(member["card"]["subject_hash"], effect["access_id"])
        live = (isinstance(current, Mapping) and (current.get("version"), current.get("checksum"))
                == (member["version"], member["checksum"]))
        if not live:
            if effect["kind"] == "invocation_policy":
                raise CardVersionRefused("effects_pending")
            if payload["from_fingerprint"]:
                await self._mutate("discard_rewrap", txn, payload["access_id"], payload)
            return CREDENTIAL_ISSUE_SUPERSEDED
        if effect["kind"] == "invocation_policy":
            await cancellation_safe_await(self._policy_operation("commit_policy_change")(
                owner_subject=payload["owner_subject"], authority=self._policy_authority(effect),
                change_id=f"{txn}:{effect['key']}"))
            return "applied"
        if payload["from_fingerprint"]:
            outcome = await self._mutate("commit_rewrap", txn, payload["access_id"], payload)
        else:
            outcome = await self._mutate("advance_binding",
                payload["access_id"], from_identity=payload["from_identity"], from_revision=payload["from_revision"],
                from_expires_at=payload["from_expires_at"], to_revision=payload["card_revision"],
                to_expires_at=payload["expires_at"])
        if outcome in ("applied", CREDENTIAL_ISSUE_SUPERSEDED):
            return outcome
        raise CardVersionRefused("effects_pending")

    async def _release(self, effect: Mapping[str, Any], marker: Mapping[str, Any]) -> None:
        """ROLLBACK of a staged txn: an agent row's prepared envelope goes; the active row never moved."""
        payload = effect["payload"]
        if effect["kind"] == "invocation_policy":
            await cancellation_safe_await(self._policy_operation("release_policy_change")(
                owner_subject=payload["owner_subject"], authority=self._policy_authority(effect),
                change_id=f"{marker['txn']}:{effect['key']}"))
            return
        if payload["from_fingerprint"]:
            await self._mutate("discard_rewrap", marker["txn"], payload["access_id"], payload)

    def _signed(self, caller: ParticipantCaller, data: Mapping[str, Any], digest: str,
                result: Mapping[str, Any]) -> dict[str, Any]:
        v2 = data["schema"] == REQUEST_SCHEMA_V2
        schema = ANSWER_SCHEMA_V2 if v2 else ANSWER_SCHEMA
        contract = AnswerContract.CARD_VERSION_V2 if v2 else AnswerContract.CARD_VERSION
        unsigned = {"schema": schema, "direction": DIRECTION, "audience": caller.audience,
                    "request_digest": digest, **{name: data[name] for name in ECHO_FIELDS},
                    "result": dict(result)}
        proof = sign_participant_answer(unsigned, schema=schema, secret=caller.receipt_secret,
                                        signer_id=caller.receipt_signer_id, timestamp=str(int(self._clock())),
                                        contract=contract)
        return {"ok": result.get("kind") != "refused", "participant_answer": {**unsigned, "receipt_proof": proof}}


__all__ = ["ANSWER_SCHEMA", "CardVersionOperation", "CardVersionRefused", "CardVersionStore", "ECHO_FIELDS",
           "GRANTS_NAMED_REFUSAL", "MAX_REFUSED_GRANTS", "MAX_REFUSED_OPERATIONS", "OPERATION",
           "OPERATIONS_NAMED_REFUSAL", "REFUSALS", "REQUEST_FIELDS", "REQUEST_SCHEMA", "STAGE_WITH_DRIFT",
           "card_version_request_digest",
           "refused_grant_names", "refused_operations", "stage_authorization", "stage_digest"]
