# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Opt-in, read-only Save evidence and fenced consumption of that exact evidence.

The full candidate and effect blueprint stay with the owner. The signed wire
carries only bounded hashes and dependency links. V1 is a separate contract.
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any, Mapping

from service_foundation.coordination.durable_wire import canonical_json_bytes, sha256_hex
from service_foundation.coordination.participant_answer import (
    AnswerContract, ParticipantAnswerRefused, verify_participant_answer,
)

from .card_group import MAX_GROUP_MEMBERS
from .model import CardAuthority, authority_is_usable
from .store import subject_hash_for

REQUEST_SCHEMA_V2 = "card-version-request.v2"
ANSWER_SCHEMA_V2 = "card-version-answer.v2"
MAX_STAGE_INPUT_BYTES = 65_536
MAX_PREVIEW_BYTES = 65_536
MAX_V2_REQUEST_BYTES = 135_168
PREVIEW_TTL_SECONDS = 120
REQUEST_FIELDS_V2 = (
    "schema", "op", "request_echo", "scope", "txn", "request_id", "at", "catalog", "actor_subject",
    "actor_kind", "delegable_grants", "project_control", "creations", "updates", "links", "compensation_at",
    "impact_resource", "preview_binding",
)
# The one field that says whether the protected profile's effective authority changes. A reader takes either name, so
# the owner can go over to the neutral one without a consumer that refuses its answers. A binding holds exactly one.
CHANGED_FIELD = "protected_authority_changed"
WRITTEN_CHANGED_FIELD = "coordinator_authority_changed"
_COMMON_BINDING_FIELDS = frozenset({
    "schema", "binding_id", "caller_service_id", "scope", "txn", "request_id", "logical_digest", "request_at",
    "catalog", "policy", "members", "reads", "effect_plan_digest", "reason", "observed_at", "expires_at",
})
BINDING_FIELDS = _COMMON_BINDING_FIELDS | {WRITTEN_CHANGED_FIELD}  # what the owner writes today


def _hash(value: Any) -> str:
    return sha256_hex(canonical_json_bytes(value))


def valid_v2_request(data: Any) -> bool:
    from .participant_card_version import REQUEST_FIELDS, REQUEST_SCHEMA, _bounded, _valid_request

    if not isinstance(data, Mapping) or set(data) != set(REQUEST_FIELDS_V2) | {"service_proof"}:
        return False
    if (data["schema"] != REQUEST_SCHEMA_V2 or data["op"] not in {"preview", "stage_bound"}
            or not _bounded(data["impact_resource"])
            or len(canonical_json_bytes(data)) > MAX_V2_REQUEST_BYTES):
        return False
    legacy = {key: data[key] for key in (*REQUEST_FIELDS, "service_proof")}
    legacy.update(schema=REQUEST_SCHEMA, op="stage")
    if not _valid_request(legacy):
        return False
    if len(canonical_json_bytes({key: legacy[key] for key in REQUEST_FIELDS})) > MAX_STAGE_INPUT_BYTES:
        return False
    if (data["creations"] or len(data["updates"]) != 1
            or data["updates"][0].get("kind") not in {"reselect_agent_card", "role_selection"}):
        return False
    update = data["updates"][0]
    if update.get("kind") == "role_selection" and update.get("target_subject") != update.get("access_id"):
        return False  # person C/My follows retain their existing v1 contract
    envelope = data["preview_binding"]
    return (envelope is None if data["op"] == "preview" else
            isinstance(envelope, Mapping) and len(canonical_json_bytes(envelope)) <= MAX_PREVIEW_BYTES)


def bound_stage_digest(binding: Mapping[str, Any]) -> str:
    return _hash({"schema": "card-save-bound-stage.v1", "logical_digest": binding["logical_digest"],
                  "binding_id": binding["binding_id"]})


def _refuse(code: str):
    from .participant_card_version import CardVersionRefused
    return CardVersionRefused(code)


def _link(card: CardAuthority) -> dict[str, Any]:
    return {"card": {"subject_hash": subject_hash_for(card.grantor_subject), "access_id": card.access_id},
            "version": card.card_revision, "checksum": card.content_hash()}


def _key(link: Mapping[str, Any]) -> tuple[str, str]:
    return link["card"]["subject_hash"], link["card"]["access_id"]


def _changed_field(binding: Mapping[str, Any]) -> str:
    names = [name for name in (CHANGED_FIELD, WRITTEN_CHANGED_FIELD) if name in binding]
    if len(names) != 1:
        raise ValueError
    return names[0]


def _reason(field: str, changed: bool) -> str:
    return field if changed else f"{field.removesuffix('changed')}unchanged"


def protected_authority_changed(binding: Mapping[str, Any]) -> bool:
    """Whether this Save changes the protected profile's effective authority, under either field name.

    For a binding that ``preview_binding`` returned. Anything but one plain answer is refused.
    """
    try:
        changed = binding[_changed_field(binding)]
        if type(changed) is not bool:
            raise ValueError
        return changed
    except (TypeError, ValueError):
        raise _refuse("save_preview_invalid") from None


def preview_binding(result: Any) -> dict[str, Any]:
    """Validate the closed typed result AFTER its envelope has been authenticated.

    Shared by the owner and consumers; this helper does not authenticate or
    authorize a result. In particular, no_change never authorizes a STAGE.
    """
    def text(value: Any) -> bool:
        return type(value) is str and 0 < len(value) <= 256 and value.isprintable()

    def digest(value: Any) -> bool:
        return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None

    def card(value: Any) -> bool:
        return (type(value) is dict and set(value) == {"subject_hash", "access_id"}
                and digest(value["subject_hash"]) and text(value["access_id"]))

    try:
        if (type(result) is not dict or set(result) != {"kind", "binding"}
                or result["kind"] not in {"preview", "no_change"}):
            raise ValueError
        binding = result["binding"]
        if type(binding) is not dict:
            raise ValueError
        changed_field = _changed_field(binding)
        if (set(binding) != _COMMON_BINDING_FIELDS | {changed_field}
                or binding["schema"] != "card-save-preview.v1"
                or not all(text(binding[key]) for key in ("caller_service_id", "scope", "txn", "request_id", "request_at"))
                or not all(digest(binding[key]) for key in ("binding_id", "logical_digest", "effect_plan_digest"))
                or binding["binding_id"] != _hash({key: value for key, value in binding.items() if key != "binding_id"})
                or type(binding["catalog"]) is not dict or set(binding["catalog"]) != {"version", "content_hash"}
                or not text(binding["catalog"]["version"]) or not digest(binding["catalog"]["content_hash"])
                or type(binding["policy"]) is not dict or set(binding["policy"]) != {"resource", "content_hash"}
                or not text(binding["policy"]["resource"]) or not digest(binding["policy"]["content_hash"])
                or type(binding[changed_field]) is not bool
                or binding["reason"] != _reason(changed_field, binding[changed_field])
                or type(binding["observed_at"]) is not int or type(binding["expires_at"]) is not int
                or not 0 < binding["observed_at"] < binding["expires_at"] <= binding["observed_at"] + PREVIEW_TTL_SECONDS
                or type(binding["members"]) is not list or len(binding["members"]) != 1
                or type(binding["reads"]) is not list or len(binding["reads"]) > MAX_GROUP_MEMBERS):
            raise ValueError
        member = binding["members"][0]
        if (type(member) is not dict or set(member) != {"card", "base_version", "base_checksum", "candidate_checksum"}
                or not card(member["card"]) or type(member["base_version"]) is not int or member["base_version"] < 1
                or not digest(member["base_checksum"]) or not digest(member["candidate_checksum"])):
            raise ValueError
        for read in binding["reads"]:
            if (type(read) is not dict or set(read) != {"card", "version", "checksum"} or not card(read["card"])
                    or type(read["version"]) is not int or read["version"] < 1 or not digest(read["checksum"])):
                raise ValueError
        keys = [_key(read) for read in binding["reads"]]
        if keys != sorted(set(keys)) or _key(member) in keys:
            raise ValueError
        if result["kind"] == "no_change" and (member["base_checksum"] != member["candidate_checksum"]
                or binding["effect_plan_digest"] != _hash([]) or binding[changed_field]):
            raise ValueError
        return binding
    except (KeyError, TypeError, ValueError):
        raise _refuse("save_preview_invalid") from None


class SavePreview:
    """Owner implementation over the existing planner and version-store port."""

    def __init__(self, operation: Any) -> None:
        self.op = operation

    async def dispatch(self, caller: Any, data: Mapping[str, Any]) -> dict[str, Any]:
        if not caller.save_impact_resource:
            raise _refuse("save_preview_unsupported")
        if data["impact_resource"] != caller.save_impact_resource:
            raise _refuse("request_scope_invalid")
        if data["op"] == "preview":
            material = await self._material(caller, data)
            # Cap the COMPLETE signed envelope, including its proof, before returning evidence.
            signed = self.op._signed(caller, data, self._request_digest(data), material["result"])
            if len(canonical_json_bytes(signed["participant_answer"])) > MAX_PREVIEW_BYTES:
                raise _refuse("save_preview_overflow")
            return material["result"]
        evidence = self._verify(caller, data)
        if not callable(getattr(self.op._store, "stage_bound", None)):
            raise _refuse("save_preview_unsupported")

        async def build() -> Mapping[str, Any]:
            # This callback runs under the txn and every signed member/read fence.
            now = int(self.op._clock())
            if now >= evidence["expires_at"] or now < evidence["observed_at"]:
                raise _refuse("save_preview_stale")
            material = await self._material(caller, data)
            fresh = material["result"]
            if fresh["kind"] != "preview":
                raise _refuse("save_preview_stale")
            identity = {key: value for key, value in evidence.items()
                        if key not in {"binding_id", "observed_at", "expires_at"}}
            current = {key: value for key, value in fresh["binding"].items()
                       if key not in {"binding_id", "observed_at", "expires_at"}}
            if canonical_json_bytes(identity) != canonical_json_bytes(current):
                raise _refuse("save_preview_stale")
            # Expiry/current eligibility may change during planning. No marker has been written yet.
            if int(self.op._clock()) >= min(evidence["expires_at"], fresh["binding"]["expires_at"]):
                raise _refuse("save_preview_stale")
            effects = material["effects"]

            async def prepare() -> None:
                for effect in effects:
                    await self.op._prepare(data["txn"], effect)

            async def before_admission() -> None:
                current_time = int(self.op._clock())
                if current_time < evidence["observed_at"] or current_time >= min(
                        evidence["expires_at"], fresh["binding"]["expires_at"]):
                    raise _refuse("save_preview_stale")

            return {"members": material["members"], "reads": evidence["reads"], "effects": effects,
                    "prepare": prepare, "before_admission": before_admission}

        from .participant_card_version import _at
        return await self.op._store.stage_bound(
            data["txn"], request_id=data["request_id"], request_digest=bound_stage_digest(evidence),
            evidence=evidence, catalog=data["catalog"], actor_subject=data["actor_subject"],
            actor_kind=data["actor_kind"], at=_at(data["at"]), scope=data["scope"], caller=caller.service_id,
            build=build)

    @staticmethod
    def _request_digest(data: Mapping[str, Any]) -> str:
        from .participant_card_version import card_version_request_digest
        return card_version_request_digest(data)

    def _verify(self, caller: Any, data: Mapping[str, Any]) -> dict[str, Any]:
        from .participant_card_version import DIRECTION, stage_digest
        envelope = data["preview_binding"]
        original = {key: data[key] for key in REQUEST_FIELDS_V2}
        original.update(op="preview", preview_binding=None, request_echo=envelope.get("request_echo"))
        try:
            # Authenticate historical evidence independently of new-stage freshness. Durable replay is
            # allowed after expiry; only a genuinely new stage checks the actual current clock below.
            signed_at = int(envelope["receipt_proof"]["timestamp"])
            result = verify_participant_answer(
                envelope, schema=ANSWER_SCHEMA_V2, secret=caller.receipt_secret,
                signer_id=caller.receipt_signer_id, audience=caller.audience, direction=DIRECTION,
                request=original, now=signed_at, contract=AnswerContract.CARD_VERSION_V2)
            binding = preview_binding(result)
            if (set(result) != {"kind", "binding"} or result["kind"] != "preview"
                    or binding["schema"] != "card-save-preview.v1"
                    or binding["binding_id"] != _hash({key: value for key, value in binding.items()
                                                      if key != "binding_id"})
                    or binding["caller_service_id"] != caller.service_id
                    or binding["scope"] != data["scope"] or binding["txn"] != data["txn"]
                    or binding["request_id"] != data["request_id"] or binding["request_at"] != data["at"]
                    or binding["logical_digest"] != stage_digest(data)
                    or binding["policy"]["resource"] != caller.save_impact_resource
                    or type(binding["observed_at"]) is not int or type(binding["expires_at"]) is not int
                    or not binding["observed_at"] < binding["expires_at"] <= binding["observed_at"] + PREVIEW_TTL_SECONDS
                    or len(binding["members"]) != 1 or len(binding["reads"]) > MAX_GROUP_MEMBERS):
                raise ValueError
            return binding
        except (ParticipantAnswerRefused, KeyError, TypeError, ValueError, OverflowError):
            raise _refuse("save_preview_invalid") from None

    async def _material(self, caller: Any, data: Mapping[str, Any]) -> dict[str, Any]:
        from .participant_card_version import (
            CardVersionRefused, _CARD_CHANGED, _NAMED_PLANNER_REFUSALS, _at, stage_authorization, stage_digest,
        )
        from ..catalog.reservations import catalog_version_digest
        digest = stage_digest(data)
        observed_at = int(self.op._clock())
        planned = await self.op._planner(
            self.op._host, project_ref=data["scope"], creations=[], updates=list(data["updates"]),
            actor_subject=data["actor_subject"], actor_kind=data["actor_kind"], request_id=data["request_id"],
            authorization=stage_authorization(data, digest), construction_at=int(_at(data["at"]).timestamp()),
            save_observation=True)
        if not isinstance(planned, Mapping) or planned.get("ok") is not True:
            code = planned.get("error") if isinstance(planned, Mapping) else None
            if code in _CARD_CHANGED:
                raise _refuse("card_changed")
            if code in _NAMED_PLANNER_REFUSALS:
                raise CardVersionRefused(code, grants=planned.get("grants"), operations=planned.get("operations"))
            if code == "card_plan_catalog_moved":
                raise _refuse("stage_catalog_moved")
            raise _refuse("edit_invalid")  # an exception/refusal is never no_change evidence
        plan = planned["plan"]
        if plan["catalog_digest"] != catalog_version_digest(data["catalog"]["version"], data["catalog"]["content_hash"]):
            raise _refuse("stage_catalog_moved")
        rows = plan["candidate_value"]["cards"]
        if len(rows) != 1 or rows[0]["original_absent"]:
            raise _refuse("edit_invalid")
        row = rows[0]
        key = row["subject_hash"], row["access_id"]
        original = CardAuthority.from_mapping(plan["save_observation"]["originals"][key])
        candidate = CardAuthority.from_mapping(row["candidate"])
        if candidate.card_revision != original.card_revision + 1:
            raise _refuse("edit_invalid")
        # Equal *full* Card content apart from the speculative next revision is a successful observation.
        unchanged = dataclasses.replace(candidate, card_revision=original.card_revision) == original
        policy_effects = await self.op._policy_effects(rows, data["updates"])
        no_change = unchanged and not policy_effects
        effects = [] if no_change else await self.op._effects(rows, at=_at(data["at"]))
        effects.extend(policy_effects)
        effects.sort(key=canonical_json_bytes)
        read_cards: dict[tuple[str, str], CardAuthority] = {key: original}
        for read in plan["reads"]:
            coordinate = read["subject_hash"], read["access_id"]
            if coordinate == key:
                if read["revision"] != original.card_revision:
                    raise _refuse("save_preview_stale")
                continue
            loaded = await self.op._host._cards().load_current(read["access_id"], subject_hash=read["subject_hash"])
            if loaded is None or loaded[0].card_revision != read["revision"]:
                raise _refuse("save_preview_stale")
            read_cards[coordinate] = loaded[0]
        if len(read_cards) - 1 > MAX_GROUP_MEMBERS:
            raise _refuse("save_preview_overflow")
        # Read back the base too: checksum identity, not merely a remembered revision number.
        current = await self.op._host._cards().load_current(original.access_id, subject_hash=key[0])
        if current is None or current[0].content_hash() != original.content_hash():
            raise _refuse("save_preview_stale")
        active = await self.op._host._active_catalog()
        catalog = {"version": self.op._host._version_of(active), "content_hash": getattr(active, "content_hash", "")}
        if catalog != data["catalog"]:
            raise _refuse("stage_catalog_moved")
        config = await self.op._host._catalog_config(active, owner_subject=original.grantor_subject)
        resource = self.op._host._configured_resource(caller.save_impact_resource, config=config)
        if resource is None:
            raise _refuse("save_preview_policy_unavailable")
        policy = {"resource": caller.save_impact_resource, "content_hash": _hash(dataclasses.asdict(resource))}
        changed = self._impact(original, candidate, resource, caller.save_impact_profiles, read_cards, effects, observed_at)
        expiries = [card.expires_at for card in (*read_cards.values(), candidate)
                    if type(card.expires_at) is int and card.expires_at > 0]
        for effect in effects:
            expiry = effect.get("payload", {}).get("from_expires_at")
            if type(expiry) is int and expiry > 0:
                expiries.append(expiry)
        token = data["updates"][0].get("grantor_proof")
        if token is not None:
            from ..grantor_authority_proof import GrantorProofError, verify_grantor_proof
            from ..card_lifecycle_plan import _grantor_edit
            try:
                authority = verify_grantor_proof(
                    token, secret=getattr(self.op._host, "_grantor_authority_secret", "") or "",
                    now=int(self.op._clock()), grantor_subject=original.grantor_subject,
                    access_id=original.access_id, original_revision=original.card_revision,
                    request_id=data["request_id"], edit=_grantor_edit(data["updates"][0]))
            except GrantorProofError:
                raise _refuse("card_grantor_proof_invalid") from None
            expiries.append(authority.expires_at)
        expires_at = min([observed_at + PREVIEW_TTL_SECONDS, *expiries])
        if expires_at <= int(self.op._clock()):
            raise _refuse("save_preview_stale")
        binding = {
            "schema": "card-save-preview.v1", "caller_service_id": caller.service_id,
            "scope": data["scope"], "txn": data["txn"], "request_id": data["request_id"],
            "logical_digest": digest, "request_at": data["at"], "catalog": catalog, "policy": policy,
            "members": [{"card": _link(original)["card"], "base_version": original.card_revision,
                         "base_checksum": original.content_hash(),
                         "candidate_checksum": original.content_hash() if no_change else candidate.content_hash()}],
            "reads": [_link(card) for coordinate, card in sorted(read_cards.items()) if coordinate != key],
            "effect_plan_digest": _hash(effects), WRITTEN_CHANGED_FIELD: changed,
            "reason": _reason(WRITTEN_CHANGED_FIELD, changed),
            "observed_at": observed_at, "expires_at": expires_at,
        }
        binding["binding_id"] = _hash(binding)
        result = {"kind": "no_change" if no_change else "preview", "binding": binding}
        preview_binding(result)
        return {"result": result,
                "members": [{"subject_hash": key[0], "access_id": key[1],
                             "base_version": original.card_revision, "value": candidate.to_dict()}],
                "effects": effects}

    @staticmethod
    def _impact(original: CardAuthority, candidate: CardAuthority, resource: Any, names: tuple[str, str] | None,
                reads: Mapping[tuple[str, str], CardAuthority], effects: Any, now: int) -> bool:
        from ..controls.hierarchy import compose_resolved_control_hierarchy
        profiles = {profile.name.lower(): profile for profile in resource.authorization_profiles}
        if names is None or not set(names) <= set(profiles):
            raise _refuse("save_preview_policy_unavailable")
        tools = {tool.name: tool for tool in resource.tools}

        def selected(profile: Any) -> set[str]:
            return set(tools) if "*" in profile.operations else set(profile.operations) & set(tools)

        ordinary, protected = names
        specific = selected(profiles[protected]) - selected(profiles[ordinary])
        if not specific:  # e.g. the two names swapped: every Save would read as unchanged
            raise _refuse("save_preview_policy_unavailable")

        def effective(card: CardAuthority) -> CardAuthority:
            chain = []
            child = card
            seen = set()
            while child.control_card is not None:
                binding = child.control_card
                coordinate = (subject_hash_for(binding.holder_subject or child.grantor_subject), binding.control_id)
                if coordinate in seen or coordinate not in reads or len(chain) >= 32:
                    raise _refuse("save_preview_stale")
                seen.add(coordinate)
                child = reads[coordinate]
                chain.append(child)
            # Impact concerns the configured named service's protected profile.
            # Caller-owned connector families are outside that policy; explicitly
            # close their project-chain gates, as in structural Card composition.
            return compose_resolved_control_hierarchy(card, tuple(chain), project_families=None).effective_card

        def authority(card: CardAuthority) -> Mapping[str, Any]:
            value = effective(card)
            enabled = set()
            if authority_is_usable(value, now):
                for key, grants in value.resource_grants.items():
                    # resource is the canonical ACTIVE descriptor row. Concrete selectors are resolved
                    # by the owner before this call; exact/wildcard rows keep their stored resource key.
                    from fnmatch import fnmatchcase
                    if key != resource.resource and not fnmatchcase(key, resource.resource):
                        continue
                    operations = set(value.resource_operations.get(key, ()))
                    for operation in specific:
                        if (operation in operations or "*" in operations) and set(tools[operation].grants) <= set(grants):
                            enabled.add(operation)
            return {"operations": sorted(enabled), **({
                "scope_ref": value.scope_ref, "state": value.state, "expires_at": value.expires_at,
                "account_scope": value.to_dict()["account_scope"],
                "parent": card.to_dict().get("control_card"),
            } if enabled else {})}

        before, after = authority(original), authority(candidate)
        if before != after:
            return True
        held = set(before["operations"]) | set(after["operations"])
        return any(effect.get("kind") == "invocation_policy"
                   and effect.get("payload", {}).get("authority", {}).get("operation") in held
                   and effect.get("payload", {}).get("authority", {}).get("resource") == resource.resource
                   for effect in effects)
