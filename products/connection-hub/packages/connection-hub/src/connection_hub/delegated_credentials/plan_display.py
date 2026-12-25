# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Pure public display of an existing Card-group proposal and its originals."""

from __future__ import annotations

import copy
import dataclasses
from types import MappingProxyType
from typing import Any, Mapping

from service_foundation.coordination.durable_decision_log import DecisionRefused

from .cards.model import CardAuthority, CardRecordError
from .cards.store import subject_hash_for
from .controls.project_invitation import (
    PROJECT_INVITATION_CONTROL_ISSUER_KIND,
    ProjectInvitationControlError,
    ProjectInvitationControlIdentity,
)
from .controls.project_person import PROJECT_PERSON_CONTROL_ISSUER_KIND
from .project_identity_lifecycle import PROJECT_PERSON_MY_CARD_ISSUER_KIND

# The issuer kinds a plan displays, and the name each is displayed as (read-only).
DISPLAY_KINDS: Mapping[str, str] = MappingProxyType({
    "application": "project_control",
    PROJECT_PERSON_CONTROL_ISSUER_KIND: "person_control",
    PROJECT_PERSON_MY_CARD_ISSUER_KIND: "my_card",
    PROJECT_INVITATION_CONTROL_ISSUER_KIND: "invitation_control",
})


def _refuse(reason: str) -> DecisionRefused:
    return DecisionRefused(reason)


def _required(value: Any) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise _refuse("card_plan_display_invalid")
    return value


def selection_display(card: Mapping[str, Any]) -> dict[str, Any]:
    """Only public, operator-relevant selection and its Control parent (a deep copy).

    The one display of a Card's selection: ``plan_display`` shows every
    before and after image with it, and other displays reuse it rather than
    decoding a Card themselves (W613).
    """
    return {
        "resource_grants": copy.deepcopy(card["resource_grants"]),
        "resource_operations": copy.deepcopy(card["resource_operations"]),
        "named_service_operations": copy.deepcopy(card.get("named_service_operations")),
        "account_scope": copy.deepcopy(card["account_scope"]),
        "parent": copy.deepcopy(card.get("control_card")),
        "state": card["state"],
    }


def plan_display(
    candidate_value: Mapping[str, Any],
    originals: Mapping[tuple[str, str], Mapping[str, Any] | None],
    *, person_settings: Mapping[tuple[str, str], tuple[str, str]] | None = None,
    whole_card_settings: frozenset[tuple[str, str]] = frozenset(),
) -> list[dict[str, Any]]:
    """Project a group with a real before image for every member.

    The group stores only candidates. A caller supplies each exact original
    loaded at the member revision, or None for an absent creation slot. A
    missing, stale or replaced original refuses rather than inventing a before
    image. Display adds no authority to the signed private proposal.
    """
    if not isinstance(candidate_value, Mapping) or not isinstance(originals, Mapping):
        raise _refuse("card_plan_display_invalid")
    if (not isinstance(whole_card_settings, frozenset)
            or whole_card_settings - set(person_settings or {})):
        raise _refuse("card_plan_display_person_settings_invalid")
    cards = candidate_value.get("cards")
    if not isinstance(cards, (list, tuple)):
        raise _refuse("card_plan_display_invalid")
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for member in cards:
        if not isinstance(member, Mapping) or not isinstance(member.get("candidate"), Mapping):
            raise _refuse("card_plan_display_invalid")
        subject_hash = _required(member.get("subject_hash"))
        access_id = _required(member.get("access_id"))
        key = (subject_hash, access_id)
        if key in seen or key not in originals:
            raise _refuse("card_plan_display_original_missing")
        seen.add(key)
        before_revision = member.get("original_revision")
        if type(before_revision) is not int or before_revision < 0:
            raise _refuse("card_plan_display_original_revision_changed")
        try:
            candidate = CardAuthority.from_mapping(member["candidate"])
        except (CardRecordError, TypeError, ValueError) as exc:
            raise _refuse("card_plan_display_invalid") from exc
        if (candidate.access_id != access_id
                or subject_hash_for(candidate.grantor_subject) != subject_hash
                or candidate.card_revision != before_revision + 1):
            raise _refuse("card_plan_display_candidate_changed")
        kind = DISPLAY_KINDS.get(candidate.issuer_kind)
        if kind is None and not candidate.issuer_kind and candidate.control_card is not None:
            # W638: an owner's own Card bound under a project's Control (a project agent Card).
            kind = "agent_card"
        if (kind is None and not candidate.issuer_kind and candidate.control_card is None
                and member.get("action") in {"detach", "revoke"} and isinstance(originals[key], Mapping)):
            # W639: the same agent Card becomes unbound in the candidate. Its
            # exact original, checked below, carries the project-Control edge.
            # W1055: a replaced agent Card leaves P and ends in one revoke member.
            try:
                original_for_kind = CardAuthority.from_mapping(originals[key])
            except (CardRecordError, TypeError, ValueError) as exc:
                raise _refuse("card_plan_display_original_invalid") from exc
            if original_for_kind.control_card is not None and original_for_kind.card_kind in {"agent", "automation"}:
                kind = "agent_card"
        if (kind is None and not candidate.issuer_kind and candidate.control_card is None
                and candidate.card_kind == "automation" and member.get("action") == "revoke"
                and "retired_by_project_deletion" in dict(candidate.provenance or {})):
            # W1165: a deleted project's resident Card, revoked by that project's retirement
            # (card_lifecycle_plan.PROJECT_RETIREMENT_PROVENANCE; the plan checked it is exactly one).
            kind = "resident_card"
        if kind is None:
            raise _refuse("card_plan_display_kind_invalid")
        if kind == "invitation_control":
            try:
                ProjectInvitationControlIdentity.from_authority(candidate)
            except ProjectInvitationControlError as exc:
                raise _refuse("card_plan_display_kind_invalid") from exc
        original_raw = originals[key]
        if original_raw is None:
            if before_revision != 0 or member.get("original_absent") is not True:
                raise _refuse("card_plan_display_original_revision_changed")
            before = None
        else:
            if before_revision == 0 or member.get("original_absent") is not False:
                raise _refuse("card_plan_display_original_revision_changed")
            try:
                original = CardAuthority.from_mapping(original_raw)
            except (CardRecordError, TypeError, ValueError) as exc:
                raise _refuse("card_plan_display_original_invalid") from exc
            if (original.access_id != access_id
                    or subject_hash_for(original.grantor_subject) != subject_hash
                    or original.card_revision != before_revision):
                raise _refuse("card_plan_display_original_revision_changed")
            before = selection_display(original.to_dict())
        after = selection_display(candidate.to_dict())
        if person_settings is not None and key in person_settings:
            from .project_identity_lifecycle import ProjectPersonCardIdentity
            from .my_card_person_properties_plan import settings_display, settings_only_change
            try:
                scope, owner = person_settings[key]
                if before is None or kind != "my_card" or member.get("action") != "update":
                    raise ValueError
                settings_candidate = candidate
                if key in whole_card_settings:
                    # Only the authorized whole-My reselect builder opts in.
                    # Validate the closed properties independently, and still
                    # refuse changes outside displayed selection/name/settings.
                    from .existing_card_selection_plan import undisplayed_change
                    shown = dataclasses.replace(original, label=candidate.label, properties=candidate.properties)
                    if undisplayed_change(shown.to_dict(), candidate.to_dict()) is not None:
                        raise ValueError
                    settings_candidate = dataclasses.replace(
                        original, properties=candidate.properties, card_revision=candidate.card_revision)
                if (before is None or kind != "my_card" or member.get("action") != "update"
                        or not settings_only_change(original, settings_candidate)):
                    raise ValueError
                for card in (original, candidate):
                    identity = ProjectPersonCardIdentity.from_my_card(card)
                    if identity.project_ref != scope or identity.person_subject != owner or card.grantor_subject != owner:
                        raise ValueError
                before["properties"] = settings_display(original.properties)
                after["properties"] = settings_display(candidate.properties)
                if key in whole_card_settings:
                    before["label"], after["label"] = original.label, candidate.label
            except (ValueError, TypeError):
                raise _refuse("card_plan_display_person_settings_invalid") from None
        entries.append({
            "access_id": access_id,
            "subject_hash": subject_hash,
            "kind": kind,
            "action": _required(member.get("action")),
            "original_revision": before_revision,
            "candidate_revision": candidate.card_revision,
            "before": before,
            "after": after,
        })
    if person_settings is not None and set(person_settings) - seen:
        raise _refuse("card_plan_display_original_missing")
    return sorted(entries, key=lambda entry: (entry["subject_hash"], entry["access_id"]))


__all__ = ["DISPLAY_KINDS", "plan_display", "selection_display"]
