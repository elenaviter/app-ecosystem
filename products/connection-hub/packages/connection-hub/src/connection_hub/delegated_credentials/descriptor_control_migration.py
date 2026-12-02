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
"""

from __future__ import annotations

import dataclasses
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


def _differs(copy: Any, shared: Any | None) -> list[str]:
    if shared is None:
        return ["shared_control_not_published"]
    return [name for name in _COMPARED if getattr(copy, name) != getattr(shared, name)]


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
                                      publish_shared: Optional[PublishShared] = None) -> dict[str, Any]:
    """Report (and with ``apply`` publish, rebind and revoke) the per-user descriptor Control copies."""

    from connection_hub.delegated_credentials.automation_access import record_from_card

    counts: Counter = Counter()
    cards = await _active_cards(store, counts)
    shared, copies = _split(cards)
    unpublished = sorted({copy.issuer_ref for copy in copies if copy.issuer_ref not in shared})
    publications: dict[str, str] = {}
    if apply and unpublished and publish_shared is not None:
        for issuer_ref in unpublished:
            try:
                outcome = str(await publish_shared(issuer_ref) or "failed")
            except Exception as exc:  # noqa: BLE001 - the agent's copies are skipped and reported
                LOGGER.warning("Descriptor Control migration: publishing the shared Control failed: agent=%s error=%s",
                               issuer_ref, type(exc).__name__)
                outcome = "failed:" + type(exc).__name__
            publications[issuer_ref] = outcome
            counts["shared_publication_" + outcome.split(":", 1)[0]] += 1
        # Re-read: a publication wrote the shared Control this run rebinds to.
        reread: Counter = Counter()
        cards = await _active_cards(store, reread)
        for key, value in reread.items():
            counts[key.replace("read_error_", "read_error_after_publication_", 1)] += value
        shared, copies = _split(cards)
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

    report = []
    for copy in sorted(copies, key=lambda c: (c.issuer_ref, c.grantor_subject)):
        target = shared.get(copy.issuer_ref)
        copy_expired = sum(1 for card in bound.get(copy.access_id, ()) if card.access_id in expired)
        row = {
            "agent": copy.issuer_ref,
            "owner": copy.grantor_subject,
            "control_id": copy.access_id,
            "administrator_edited": dict(copy.provenance or {}).get(AGENT_DESCRIPTOR_CARD_EDIT_PROVENANCE_KEY) is True,
            "differs_from_shared": _differs(copy, target),
            "bound_agent_cards": len(bound.get(copy.access_id, ())),
            # Of those, the expired ones: they keep naming the copy until
            # their owner's next sync, and do not hold the copy back.
            "expired_agent_cards": copy_expired,
            # The owner's own connectors this copy listed. After the
            # move they reach the agent only through the descriptor's resource
            # families; with none declared they are no longer admitted.
            "own_connectors_lost": _connectors_lost(copy, target),
        }
        if copy.issuer_ref in publications:
            row["shared_publication"] = publications[copy.issuer_ref]
        report.append(row)
        if not apply:
            continue
        if target is None:
            counts["skipped_shared_not_published"] += 1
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
                rebound = dataclasses.replace(original, card_revision=original.card_revision + 1,
                    control_card=dataclasses.replace(original.control_card, control_id=target.access_id,
                                                     holder_subject=target.grantor_subject,
                                                     control_revision=target.card_revision))
                await host._persist_descriptor_agent_edit(
                    original, rebound, control=record_from_card(target),
                    active_catalog=await host._active_catalog(), actor_subject=card.grantor_subject,
                    request_id=f"w41-migration-{card.access_id}")
                counts["agent_cards_rebound"] += 1
            except Exception as exc:  # noqa: BLE001 - counted; the owner's next sync rebinds it
                counts["rebind_error_" + type(exc).__name__] += 1
                failed.append({"access_id": card.access_id, "owner": card.grantor_subject,
                               "error": str(getattr(exc, "reason", "") or type(exc).__name__)})
                remaining += 1
        if remaining:
            counts["copies_kept_still_bound"] += 1
            continue
        try:
            answer = await host.control_card_revoke({"user_id": copy.grantor_subject}, control_id=copy.access_id)
        except Exception as exc:  # noqa: BLE001
            counts["revoke_error_" + type(exc).__name__] += 1
            row["revoke_failed"] = str(getattr(exc, "reason", "") or type(exc).__name__)
            continue
        revoked = answer.get("ok") is True
        counts["copies_revoked" if revoked else "revoke_refused"] += 1
        if revoked and copy_expired:
            counts["copies_revoked_with_expired_cards"] += 1
        if not revoked:
            row["revoke_failed"] = str(answer.get("error") or "revoke_refused")

    return {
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


__all__ = ["migrate_descriptor_controls"]
