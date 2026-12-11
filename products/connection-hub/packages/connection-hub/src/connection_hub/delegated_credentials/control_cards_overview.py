# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""The Control Cards a viewer may see, in two sections, for the Hub's Control cards tab.

- **KDCube native Control Cards** (platform administrators only): every agent's
  shared descriptor Control, held by its application, and every per-user copy
  that the migration moves (``descriptor_controls_migrate``).
- **Control Cards managed by apps**: every other active Control Card. A viewer
  sees the ones they hold, which is what ``control_card_get`` already lets them
  read; a platform administrator also sees the ones an application holds, as
  ``control_card_get`` lets them read an application's shared Control.

Only ids, labels, issuers, revisions and counts are returned, never a credential.
An ordinary viewer's read touches only their own Cards; the administrator's view
reads every grantor, as the migration's dry run does.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from connection_hub.delegated_credentials.agent_capability_control import AGENT_DESCRIPTOR_ISSUER_KIND
from connection_hub.delegated_credentials.cards.model import CARD_STATE_ACTIVE
from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.delegated_credentials.controls.descriptor_control import is_application_authority_subject
from connection_hub.delegated_credentials.legacy_binding_repair import _active_cards


async def _own_active_cards(store: Any, subject: str, counts: Counter) -> list[Any]:
    subject_hash = subject_hash_for(subject)
    cards = []
    for access_id in await store.list_card_ids(subject_hash=subject_hash):
        try:
            found = await store.read_current_authority(subject_hash=subject_hash, access_id=access_id)
        except Exception as exc:  # noqa: BLE001 - an unreadable Card is counted, never shown
            counts["read_error_" + type(exc).__name__] += 1
            continue
        if found is not None and found[1].state == CARD_STATE_ACTIVE:
            cards.append(found[1])
    return cards


def _row(card: Any, *, viewer: str, bound: Counter) -> dict[str, Any]:
    holder = card.grantor_subject
    return {
        "control_id": card.access_id,
        "label": str(getattr(card, "label", "") or ""),
        "issuer_kind": str(card.issuer_kind or ""),
        "issuer_ref": str(card.issuer_ref or ""),
        "holder": "application" if is_application_authority_subject(holder) else (
            "you" if holder == viewer else "user"),
        "revision": int(card.card_revision or 0),
        "bound_agent_cards": int(bound.get(card.access_id, 0)),
    }


async def list_control_cards(store: Any, *, viewer_subject: str, platform_admin: bool) -> dict[str, Any]:
    """Both sections for this viewer; ``native`` is None unless the viewer is a platform administrator."""

    counts: Counter = Counter()
    cards = await (_active_cards(store, counts) if platform_admin else _own_active_cards(store, viewer_subject,
                                                                                         counts))
    bound: Counter = Counter()
    for card in cards:
        binding = card.control_card
        if card.source == "agent" and binding is not None and binding.control_id:
            bound[binding.control_id] += 1

    controls = [card for card in cards if card.source == "control"]
    native_cards = [card for card in controls if card.issuer_kind == AGENT_DESCRIPTOR_ISSUER_KIND]
    managed_cards = [card for card in controls if card.issuer_kind != AGENT_DESCRIPTOR_ISSUER_KIND
                     and (card.grantor_subject == viewer_subject
                          or (platform_admin and is_application_authority_subject(card.grantor_subject)))]

    native = None
    if platform_admin:
        shared, copies = [], []
        for card in sorted(native_cards, key=lambda c: (c.issuer_ref, c.grantor_subject)):
            row = _row(card, viewer=viewer_subject, bound=bound)
            if is_application_authority_subject(card.grantor_subject):
                # Published for the agent, but no Agent Card uses it yet.
                row["unused"] = row["bound_agent_cards"] == 0
                shared.append(row)
            else:
                row["owner"] = card.grantor_subject
                copies.append(row)
        native = {"shared": shared, "copies": copies}

    managed = [_row(card, viewer=viewer_subject, bound=bound)
               for card in sorted(managed_cards, key=lambda c: (c.issuer_kind, c.issuer_ref, c.access_id))]
    return {
        "ok": True,
        "platform_admin": bool(platform_admin),
        "native": native,
        "managed": managed,
        "counts": dict(sorted(counts.items())),
    }


__all__ = ["list_control_cards"]
