# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Migration: from per-user descriptor Control copies to the one shared Control.

Design (applications journal, 2026-11-20, section 6). The migration

0. asks each agent's application to publish its shared Control when an agent
   with per-user copies has none yet. A deployment publishes it too, but a
   runtime upgraded in place may skip that step for an unchanged application,
   and only such runtimes hold per-user copies. The publication runs before
   any Card key is taken, as when an administrator opens the Control;
1. lists every per-user copy and how it differs from the shared Control (in
   practice an administrator's own copy). Copies are listed, never carried
   over: an ordinary user's copy equals the descriptor ceiling, and carrying an
   administrator's override over would newly narrow every user;
2. rebinds every Agent Card still bound to its owner's copy to the shared
   Control, through the owner's own descriptor Card edit (validated, re-pinned,
   one transaction per Card). An expired Card is left as it is: a Card
   transaction never writes an expired Card, and renewing it here would give
   an owner who stopped using the agent a fresh lease. It grants nothing while
   expired, and its owner's next sync renews it onto the shared Control even
   when the copy it names is revoked;
3. revokes each copy no unexpired Card is bound to any more.

A dry run (``apply=False``) reads only and returns the report, naming the
agents whose shared Control the apply would publish first. The apply is
idempotent: a second run finds nothing to rebind or revoke. A Card the run
misses is rebound by its owner's next sync anyway. Each report row counts the
copy's bound Agent Cards and, of those, the expired ones. The report carries ids,
counts and field names only, never a credential; a copy whose Agent Card
could not be rebound, or which could not be revoked, names that Card or the
error code in its report row.

Each row also says, field by field, what the move changes for the copy's owner
(``changes``: the operations, resources and named-service actions the owner
gains or loses, and the names of the properties that differ). A dry run carries
``report_digest``, a hash of everything the apply would act on. The store is read
once per call: an apply given ``expected_digest`` refuses with
``migration_state_changed``, writing nothing, unless that one read has the
reviewed digest, and then plans every write from it. Each rebind and revoke is
conditioned on the revision that read recorded.
"""

from __future__ import annotations

import dataclasses
import hashlib
import time
import json
import logging
from collections import Counter
from typing import Any, Awaitable, Callable, Optional

from connection_hub.delegated_credentials.agent_capability_control import (
    AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY,
    AGENT_DESCRIPTOR_ISSUER_KIND,
)
from connection_hub.delegated_credentials.controls.descriptor_control import (
    descriptor_control_coordinates,
    is_application_authority_subject,
)
from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.delegated_credentials.legacy_binding_repair import _active_cards

LOGGER = logging.getLogger(__name__)

_COMPARED = ("resource_grants", "resource_operations", "named_service_operations", "properties")


def _is_descriptor_control(card: Any) -> bool:
    return card.source == "control" and card.issuer_kind == AGENT_DESCRIPTOR_ISSUER_KIND


_CONNECTOR_PREFIXES = ("urn:connection-hub:remote-mcp:", "urn:connection-hub:remote-a2a:")


def _connectors_lost(copy: Any, shared: Any | None) -> list[str]:
    connectors = sorted(resource for resource in copy.resource_grants if resource.startswith(_CONNECTOR_PREFIXES))
    if not connectors:
        return []
    from connection_hub.delegated_credentials.agent_capability_policy import (
        AGENT_CAPABILITY_AUTHORITY_PROPERTY, AgentCapabilityPolicy,
    )
    try:
        authority = AgentCapabilityPolicy.from_property(
            dict(getattr(shared, "properties", None) or {}).get(AGENT_CAPABILITY_AUTHORITY_PROPERTY))
        families = authority.capabilities.get("resource_families", ())
    except Exception:
        families = ()
    return [] if families else connectors


def _flatten(value: Any, prefix: str = "") -> set[str]:
    """A grant value as readable paths: ``resource``, ``resource/operation``, ``service/object/action``."""
    if isinstance(value, dict) or (hasattr(value, "items") and not isinstance(value, (str, bytes))):
        out: set[str] = set()
        for key, inner in value.items():
            path = f"{prefix}/{key}" if prefix else str(key)
            nested = _flatten(inner, path)
            out |= nested or {path}
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        out = set()
        for inner in value:
            out |= _flatten(inner, prefix) if isinstance(inner, (dict, list, tuple, set, frozenset)) else {
                f"{prefix}/{inner}" if prefix else str(inner)}
        return out
    if value is None or value == "" or value == {}:
        return set()
    return {f"{prefix}/{value}" if prefix else str(value)}


def _changes(copy: Any, shared: Any | None, fields: list[str]) -> dict[str, Any]:
    """What the move to the shared Control changes for the copy's owner, per differing field.

    ``gains`` are in the shared Control and not in the copy; ``loses`` the other way round. Properties
    are named, never shown: a value can be a policy document.
    """
    if shared is None:
        return {}
    out: dict[str, Any] = {}
    for name in fields:
        if name == "properties":
            before = dict(getattr(copy, name, None) or {})
            after = dict(getattr(shared, name, None) or {})
            changed = sorted(key for key in set(before) | set(after) if before.get(key) != after.get(key))
            if changed:
                out[name] = {"changed": changed}
            continue
        before = _flatten(getattr(copy, name, None))
        after = _flatten(getattr(shared, name, None))
        out[name] = {"gains": sorted(after - before), "loses": sorted(before - after)}
    return out


def _canonical(value: Any) -> Any:
    if isinstance(value, dict) or (hasattr(value, "items") and not isinstance(value, (str, bytes))):
        return {str(key): _canonical(inner) for key, inner in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical(inner) for inner in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_canonical(inner) for inner in value)
    return value


def _report_digest(report: list[dict[str, Any]], *, shared: dict[str, Any], copies: list[Any],
                   bound: dict[str, list[Any]], expired: set[str], unpublished: list[str],
                   counts: Counter) -> str:
    """One hash over what an apply acts on: the rows, every Control's and bound Card's revision, expiry."""
    state = {
        "rows": report,
        "shared": sorted((ref, card.access_id, card.card_revision) for ref, card in shared.items()),
        "copies": sorted((card.access_id, card.card_revision) for card in copies),
        "bound": sorted((control_id, card.access_id, card.card_revision, card.access_id in expired)
                        for control_id, cards in bound.items() for card in cards),
        "shared_to_publish": list(unpublished),
        "read_errors": sorted((key, value) for key, value in counts.items()),
    }
    text = json.dumps(_canonical(state), sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _differs(copy: Any, shared: Any | None) -> list[str]:
    if shared is None:
        return ["shared_control_not_published"]
    return [name for name in _COMPARED if getattr(copy, name) != getattr(shared, name)]


async def _moved_dependency(host: Any, copy: Any, target: Any) -> str:
    """Which reserved Card a refused rebind found moved: the source copy or the shared Control."""
    try:
        current = await host._load_record_any_state(copy.access_id, grantor_subject=copy.grantor_subject)
    except Exception:  # noqa: BLE001 - unreadable: say only that something moved
        return "changed_since_review"
    if current is None or current[0].card_revision != copy.card_revision:
        return "source_copy_changed_since_review"
    return "shared_control_changed_since_review"


def _still_bound(store: Any, copy: Any) -> Callable[[], Awaitable[None]]:
    """The revoke's binding precondition, run inside the copy's mutation section.

    The reviewed read expects no unexpired Agent Card on the copy once its Cards are rebound (a copy
    with one left is never revoked). An Agent Card bound to it since is found here and refuses the
    revoke; a Hub write that binds a descriptor Agent Card reserves its Control in the same
    transaction, which needs this section, so none can bind while the check and the commit run.
    """
    from connection_hub.delegated_credentials.cards.model import CARD_STATE_ACTIVE
    from connection_hub.delegated_credentials.cards.service import CardConflict

    async def check() -> None:
        owner_hash = subject_hash_for(copy.grantor_subject)
        now = int(time.time())
        for access_id in await store.list_card_ids(subject_hash=owner_hash):
            found = await store.read_current_authority(subject_hash=owner_hash, access_id=access_id)
            card = found[1] if found is not None else None
            binding = getattr(card, "control_card", None)
            if (card is not None and card.source == "agent" and card.state == CARD_STATE_ACTIVE
                    and binding is not None and binding.control_id == copy.access_id
                    and not (card.expires_at and card.expires_at <= now)):
                raise CardConflict("control_card_still_bound")

    return check


async def _expired(host: Any, card: Any) -> bool:
    """Whether a Card transaction would find no live Card: the Card store's own answer."""

    return await host._cards().load(card.access_id, subject_hash=subject_hash_for(card.grantor_subject)) is None


PublishShared = Callable[[str], Awaitable[str]]
"""Ask the agent named by an issuer_ref to publish its shared Control; answers the outcome."""


def _split(cards: list[Any]) -> tuple[dict[str, Any], list[Any]]:
    shared = {card.issuer_ref: card for card in cards
              if _is_descriptor_control(card) and is_application_authority_subject(card.grantor_subject)}
    copies = [card for card in cards
              if _is_descriptor_control(card) and not is_application_authority_subject(card.grantor_subject)]
    return shared, copies


async def migrate_descriptor_controls(host: Any, store: Any, *, apply: bool,
                                      publish_shared: Optional[PublishShared] = None,
                                      expected_digest: Optional[str] = None) -> dict[str, Any]:
    """Report (and with ``apply`` publish, rebind and revoke) the per-user descriptor Control copies.

    The Card store is read once. The report, its digest and, on an apply, every write come from that one
    snapshot. With ``expected_digest`` an apply refuses, writing nothing, unless the snapshot's digest is
    the reviewed one. Each write is fenced by the revision the snapshot recorded: an Agent Card or copy
    that moved since is left alone and counted (``rebind_skipped_changed``, ``revoke_skipped_changed``).
    A shared Control the apply publishes is not acted on in the same run (the snapshot did not hold it):
    those copies are kept and the next dry run and apply moves them.
    """

    from connection_hub.delegated_credentials.automation_access import record_from_card

    counts: Counter = Counter()
    cards = await _active_cards(store, counts)
    shared, copies = _split(cards)
    unpublished = sorted({copy.issuer_ref for copy in copies if copy.issuer_ref not in shared})
    bound: dict[str, list[Any]] = {}
    for card in cards:
        binding = card.control_card
        if (card.source == "agent" and binding is not None and binding.issuer_kind == AGENT_DESCRIPTOR_ISSUER_KIND
                and binding.holder_subject in ("", card.grantor_subject)):
            bound.setdefault(binding.control_id, []).append(card)

    expired: set[str] = set()
    for card in (card for cards_of_copy in bound.values() for card in cards_of_copy):
        try:
            if await _expired(host, card):
                expired.add(card.access_id)
        except Exception as exc:  # noqa: BLE001 - unknown expiry: the rebind is tried and reports its own error
            counts["expiry_read_error_" + type(exc).__name__] += 1

    ordered = sorted(copies, key=lambda c: (c.issuer_ref, c.grantor_subject))
    report = []
    for copy in ordered:
        target = shared.get(copy.issuer_ref)
        report.append({
            "agent": copy.issuer_ref,
            "owner": copy.grantor_subject,
            "control_id": copy.access_id,
            "administrator_edited": dict(copy.provenance or {}).get(AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY) is True,
            "differs_from_shared": _differs(copy, target),
            # Field by field, what the owner gains or loses with the move.
            "changes": _changes(copy, target, _differs(copy, target)),
            "bound_agent_cards": len(bound.get(copy.access_id, ())),
            # Of those, the expired ones: they keep naming the copy until
            # their owner's next sync, and do not hold the copy back.
            "expired_agent_cards": sum(1 for card in bound.get(copy.access_id, ()) if card.access_id in expired),
            # The owner's own connectors this copy listed. After the
            # move they reach the agent only through the descriptor's resource
            # families; with none declared they are no longer admitted.
            "own_connectors_lost": _connectors_lost(copy, target),
        })
    digest = _report_digest(report, shared=shared, copies=copies, bound=bound,
                            expired=expired, unpublished=unpublished, counts=counts)
    if apply and expected_digest is not None and digest != str(expected_digest):
        return {"ok": False, "error": "migration_state_changed", "status": 409, "applied": False,
                "expected_digest": str(expected_digest), "report_digest": digest}

    publications: dict[str, str] = {}
    if apply and unpublished and publish_shared is not None:
        for issuer_ref in unpublished:
            try:
                outcome = str(await publish_shared(issuer_ref) or "failed")
            except Exception as exc:  # noqa: BLE001 - the agent's copies are kept and reported
                LOGGER.warning("Descriptor Control migration: publishing the shared Control failed: agent=%s error=%s",
                               issuer_ref, type(exc).__name__)
                outcome = "failed:" + type(exc).__name__
            publications[issuer_ref] = outcome
            counts["shared_publication_" + outcome.split(":", 1)[0]] += 1

    for copy, row in zip(ordered, report):
        if copy.issuer_ref in publications:
            row["shared_publication"] = publications[copy.issuer_ref]
        if not apply:
            continue
        target = shared.get(copy.issuer_ref)
        if target is None:
            # Not in the reviewed snapshot: a Control published just now is moved to by the next run.
            counts["skipped_shared_published_this_run" if publications.get(copy.issuer_ref) == "published"
                   else "skipped_shared_not_published"] += 1
            continue
        try:
            expected = descriptor_control_coordinates(copy.issuer_ref)
        except ValueError:
            counts["skipped_invalid_agent"] += 1
            continue
        if (target.grantor_subject, target.access_id) != (expected.holder_subject, expected.control_id):
            counts["skipped_shared_not_canonical"] += 1
            continue
        remaining = 0
        # Which Card failed, and why, so the administrator can follow it up.
        failed: list[dict[str, str]] = []
        row["rebind_failed"] = failed
        for card in bound.get(copy.access_id, ()):
            if card.access_id in expired:
                counts["agent_cards_left_expired"] += 1
                continue
            try:
                # The stored record, with its credential handles: the edit keeps them.
                loaded = await host._load_record_any_state(card.access_id, grantor_subject=card.grantor_subject)
                if loaded is None or loaded[1] != "active":
                    counts["rebind_skipped_not_active"] += 1
                    continue
                original = loaded[0]
                if (original.card_revision != card.card_revision or original.control_card is None
                        or original.control_card.control_id != copy.access_id):
                    # Moved since the reviewed snapshot: never written against a newer state.
                    counts["rebind_skipped_changed"] += 1
                    remaining += 1
                    failed.append({"access_id": card.access_id, "owner": card.grantor_subject,
                                   "error": "card_changed_since_review"})
                    continue
                rebound = dataclasses.replace(original, card_revision=original.card_revision + 1,
                    control_card=dataclasses.replace(original.control_card, control_id=target.access_id,
                                                     holder_subject=target.grantor_subject,
                                                     control_revision=target.card_revision))
                # The commit is conditioned on the Card's snapshot revision and on the shared Control's
                # snapshot revision; a Control that moved is refused, not retried against the newer one.
                await host._persist_descriptor_agent_edit(
                    original, rebound, control=record_from_card(target),
                    active_catalog=await host._active_catalog(), actor_subject=card.grantor_subject,
                    request_id=f"w41-migration-{card.access_id}", retry_on_control_move=False,
                    # The source copy is reserved at its reviewed revision in the same transaction.
                    extra_reads=({"subject_hash": subject_hash_for(copy.grantor_subject),
                                  "access_id": copy.access_id, "revision": copy.card_revision},))
                counts["agent_cards_rebound"] += 1
            except Exception as exc:  # noqa: BLE001 - counted; the owner's next sync rebinds it
                if "card_dependency_moved" in str(getattr(exc, "reason", "") or exc):
                    moved = await _moved_dependency(host, copy, target)
                    counts["rebind_skipped_changed"] += 1
                    failed.append({"access_id": card.access_id, "owner": card.grantor_subject, "error": moved})
                    remaining += 1
                    continue
                counts["rebind_error_" + type(exc).__name__] += 1
                failed.append({"access_id": card.access_id, "owner": card.grantor_subject,
                               "error": str(getattr(exc, "reason", "") or type(exc).__name__)})
                remaining += 1
        if remaining:
            counts["copies_kept_still_bound"] += 1
            continue
        try:
            # Revoked only at the revision the reviewed snapshot holds.
            answer = await host.control_card_revoke({"user_id": copy.grantor_subject}, control_id=copy.access_id,
                                                    expected_card_revision=copy.card_revision,
                                                    precondition=_still_bound(store, copy))
        except Exception as exc:  # noqa: BLE001
            counts["revoke_error_" + type(exc).__name__] += 1
            row["revoke_failed"] = str(getattr(exc, "reason", "") or type(exc).__name__)
            continue
        revoked = answer.get("ok") is True
        if not revoked and answer.get("error") == "delegated_card_revision_conflict":
            counts["revoke_skipped_changed"] += 1
            row["revoke_failed"] = "copy_changed_since_review"
            continue
        if not revoked and answer.get("error") == "control_card_still_bound":
            counts["revoke_skipped_bound"] += 1
            row["revoke_failed"] = "copy_bound_since_review"
            continue
        counts["copies_revoked" if revoked else "revoke_refused"] += 1
        if revoked and row["expired_agent_cards"]:
            counts["copies_revoked_with_expired_cards"] += 1
        if not revoked:
            row["revoke_failed"] = str(answer.get("error") or "revoke_refused")

    answer = {
        "ok": True,
        "applied": bool(apply),
        "shared_controls": len(shared),
        "per_user_copies": len(copies),
        # On a dry run, the agents whose shared Control the apply publishes first.
        "shared_to_publish": [] if apply else unpublished,
        "administrator_edited_copies": sum(1 for row in report if row["administrator_edited"]),
        "copies": report,
        "counts": dict(sorted(counts.items())),
    }
    if not apply:
        answer["report_digest"] = digest
    elif expected_digest is not None:
        answer["reviewed_digest"] = digest
    return answer


__all__ = ["migrate_descriptor_controls"]
