# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Authoritative live resolution for pointer-backed delegated grants."""

from __future__ import annotations

import hashlib
import time
from typing import Any

from connection_hub.delegated_credentials.cards.cache import (
    CardCacheUnusable,
    DelegatedCardRuntimeCache,
)
from connection_hub.delegated_credentials.cards.model import (
    CARD_KIND_AGENT,
    CARD_KIND_AUTOMATION,
    CARD_STATE_ACTIVE,
    CardAuthority,
    CardFacts,
    CheckedCard,
    authority_is_credentialless,
    authority_is_usable,
)
from connection_hub.delegated_credentials.cards.resolver import (
    CardUnavailable,
    DelegatedCardResolver,
)
from connection_hub.delegated_credentials.controls.effective import (
    ControlCardMismatch,
)
from connection_hub.delegated_credentials.controls.hierarchy import (
    MAX_CONTROL_DEPTH,
    compose_control_hierarchy,
)
from connection_hub.delegated_credentials.controls.attribution import (
    ResolvedCardComposition,
)
from connection_hub.delegated_credentials.credential_view import (
    resource_matches,
)

ACCESS_SOURCES = ("manual", "oauth", "agent")


# The reasons that
# mean "a Card or its Control is being changed by a transaction right now",
# answered to people and models as one retryable reason.
AUTHORITY_UPDATING = "agent_authority_updating"
AUTHORITY_UPDATE_REASONS = frozenset({
    "card_updating", "control_card_updating", "card_projection_reconciling",
    "card_transaction_undecided", "card_effects_pending", "conversation_slice_prepared",
})
# The longest a crashed transaction can keep a Card fenced: its 60 s intent
# lifetime plus one run of the per-minute recovery cron.
AUTHORITY_UPDATE_RETRY_SECONDS = 120


def authority_update_reason(reason: str) -> str | None:
    """``agent_authority_updating`` for a fence reason, None for anything else."""
    return AUTHORITY_UPDATING if str(reason or "") in AUTHORITY_UPDATE_REASONS else None


class LiveGrantCardError(RuntimeError):
    """The current registry card could not be trusted as authorization state."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _required_text(value: Any, reason: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise LiveGrantCardError(reason)
    return text


def _subject_hash(grantor: str) -> str:
    return hashlib.sha256(grantor.encode("utf-8")).hexdigest() if grantor else ""


def _checked(card: CardFacts | None) -> CheckedCard | None:
    return card.checked() if isinstance(card, CardAuthority) else card


class _ChainSnapshot:
    """A Card and the Controls above it, as they were in Redis at one moment.

    All of it was current together, so a chain composed only from it needs no
    second read to prove that nothing changed in between. It lives for one check
    and answers only for plain, usable Cards; for anything else the caller takes
    the step-by-step path, which repairs, restores and names every refusal.
    """

    def __init__(self, cards: dict[str, CheckedCard], card_store: Any) -> None:
        self._cards = cards
        self._store = card_store
        self._fenced: set[tuple[str, str]] = set()

    @classmethod
    async def read(
        cls, cache: DelegatedCardRuntimeCache, access_id: str, *, card_store: Any,
    ) -> "_ChainSnapshot | None":
        try:
            in_run, entries = await cache.read_chain_in_current_run(
                access_id, max_cards=MAX_CONTROL_DEPTH + 1)
        except Exception:
            return None
        if not in_run:
            return None
        now = int(time.time())
        cards: dict[str, CheckedCard] = {}
        for card_id, entry in entries.items():
            if entry is None or entry.checked is None or not authority_is_usable(entry.checked, now):
                return None
            cards[card_id] = entry.checked
        return cls(cards, card_store)

    async def load(self, access_id: str, *, grantor_subject: str) -> CheckedCard:
        card = self._cards[access_id]
        fence = (grantor_subject, access_id)
        if self._store is not None and fence not in self._fenced:
            # The same durable fence, after the projection read, as the resolver's.
            await self._store.assert_current_version_readable(
                subject_hash=_subject_hash(grantor_subject), access_id=access_id,
            )
            self._fenced.add(fence)
        return card


async def resolve_live_grant_composition(
    redis: Any,
    *,
    tenant: str,
    project: str,
    access_id: str,
    expected_client_id: str = "",
    expected_grantor_subject: str = "",
    expected_delegate_subject: str = "",
    card_store: Any = None,
    project_families: Any = None,
) -> ResolvedCardComposition | None:
    """Return current Caller, Control, and Effective authority, or raise.

    A pointer-bearing token has no snapshot fallback. Store failures, malformed
    records, and binding mismatches are authorization failures. A card whose
    Redis projection is missing is restored from its durable revision when a
    card store and the binding's grantor are both available.

    The Card and the Controls above it are read once, together, in Redis
    (``_ChainSnapshot``). Nothing is kept after the call: a Card or Control
    changed or revoked before this call is refused by this call.

    The three Cards of the answer are ``CheckedCard``: they say everything the check
    decides on, and not what an owner accepted. They are never written back.
    """

    pointer = _required_text(access_id, "access_id_missing")
    cache = DelegatedCardRuntimeCache(redis, tenant=tenant, project=project)
    grantor = str(expected_grantor_subject or "").strip()
    subject_hash = _subject_hash(grantor)
    record = None
    # A store without the grantor fences the Controls but not the Card; that
    # mixed case keeps the step-by-step path.
    snapshot = (await _ChainSnapshot.read(cache, pointer, card_store=card_store)
                if card_store is None or subject_hash else None)
    if snapshot is not None:
        try:
            record = await snapshot.load(pointer, grantor_subject=grantor)
        except Exception:
            snapshot = None

    if snapshot is not None:
        pass
    elif card_store is not None and subject_hash:
        # The resolver serves nothing until the current Redis run is swept.
        resolver = DelegatedCardResolver(cache=cache, store=card_store)
        try:
            record = await resolver.resolve(subject_hash=subject_hash, access_id=pointer)
        except CardUnavailable as exc:
            raise LiveGrantCardError(exc.reason) from exc
    else:
        # Without a durable store this caller cannot sweep, so it fails closed
        # until a store owner (the Connection Hub cron) completes the sweep.
        try:
            in_run, entry = await cache.read_in_current_run(pointer)
        except CardCacheUnusable as exc:
            # Without a durable source a damaged projection cannot be repaired,
            # so it is unavailability rather than a revoked card.
            raise LiveGrantCardError(exc.reason) from exc
        except Exception as exc:
            raise LiveGrantCardError("lookup_unavailable") from exc
        if not in_run:
            raise LiveGrantCardError("card_projection_reconciling")
        if entry is None:
            # A missing projection is not a revoked Card: a migration, an
            # eviction or a restored snapshot can remove it while the durable
            # Card stays active. Without a durable store this caller cannot
            # tell, so it answers unavailable, never revoked.
            raise LiveGrantCardError("card_projection_missing")
        if entry.is_updating:
            raise LiveGrantCardError("card_updating")
        if entry.is_revoked:
            return None
        record = entry.authority

    if record is None:
        return None
    # The same kind of Card on every path, so that the parts of one check are composed and compared alike.
    record = _checked(record)

    if authority_is_credentialless(record):
        raise LiveGrantCardError("caller_card_has_no_credential")
    _required_text(record.client_id, "client_id_missing")
    _required_text(record.grantor_subject, "grantor_subject_missing")
    _required_text(record.delegate_subject, "delegate_subject_missing")
    if record.access_id != pointer:
        raise LiveGrantCardError("access_id_mismatch")
    if record.source not in ACCESS_SOURCES:
        raise LiveGrantCardError("source_invalid")
    if record.state != CARD_STATE_ACTIVE:
        return None
    if record.expires_at <= 0:
        raise LiveGrantCardError("expiry_missing")
    if record.expires_at <= int(time.time()):
        return None

    expected = (
        (expected_client_id, record.client_id, "client_id_mismatch"),
        (expected_grantor_subject, record.grantor_subject, "grantor_subject_mismatch"),
        (expected_delegate_subject, record.delegate_subject, "delegate_subject_mismatch"),
    )
    for expected_value, actual_value, reason in expected:
        clean_expected = str(expected_value or "").strip()
        if clean_expected and clean_expected != actual_value:
            raise LiveGrantCardError(reason)

    caller = record
    control = None
    effective = caller
    if caller.control_card is not None:
        async def load_control(control_id: str, *, grantor_subject: str) -> CheckedCard | None:
            if card_store is not None:
                return _checked(await DelegatedCardResolver(cache=cache, store=card_store).resolve(
                    subject_hash=_subject_hash(grantor_subject), access_id=control_id,
                ))
            in_run, entry = await cache.read_in_current_run(control_id)
            if not in_run:
                raise LiveGrantCardError("card_projection_reconciling")
            if entry is not None and entry.is_updating:
                raise LiveGrantCardError("control_card_updating")
            return _checked(entry.authority) if entry is not None and not entry.is_revoked else None

        result = None
        if snapshot is not None:
            try:
                result = await compose_control_hierarchy(caller, load_control=snapshot.load,
                                                         project_families=project_families)
            except ControlCardMismatch:
                # An incomplete chain or a refusal: the path below decides and names it.
                result = None
        if result is None:
            try:
                # W918: the caller's own External MCP family policy; None closes the gate.
                result = await compose_control_hierarchy(caller, load_control=load_control,
                                                         project_families=project_families)
            except ControlCardMismatch as exc:
                raise LiveGrantCardError(exc.reason) from exc
        effective = result.effective_card
        control = result.control_card
    return ResolvedCardComposition(
        caller_card=caller,
        control_card=control,
        effective_card=effective,
    )


async def resolve_live_grant_card(
    redis: Any,
    *,
    tenant: str,
    project: str,
    access_id: str,
    expected_client_id: str = "",
    expected_grantor_subject: str = "",
    expected_delegate_subject: str = "",
    card_store: Any = None,
    project_families: Any = None,
) -> CheckedCard | None:
    """Compatibility view returning only the current Effective Card."""

    composition = await resolve_live_grant_composition(
        redis,
        tenant=tenant,
        project=project,
        access_id=access_id,
        expected_client_id=expected_client_id,
        expected_grantor_subject=expected_grantor_subject,
        expected_delegate_subject=expected_delegate_subject,
        card_store=card_store,
        project_families=project_families,
    )
    return composition.effective_card if composition is not None else None


def live_grants_for_resource(
    record: CardFacts,
    resource: str,
) -> tuple[str, ...] | None:
    """Return live grants for one concrete surface."""

    requested_resource = str(resource or "").strip()
    if not requested_resource:
        return None
    matched = False
    grants: list[str] = []
    for configured_resource, configured_grants in record.resource_grants.items():
        if not resource_matches(str(configured_resource), requested_resource):
            continue
        matched = True
        for grant in configured_grants:
            text = str(grant or "").strip()
            if text and text not in grants:
                grants.append(text)
    return tuple(grants) if matched else None


def whole_card_grants(record: CardFacts) -> tuple[str, ...] | None:
    """Return the union used only when refreshing a whole-Card credential."""

    if record.card_kind not in {CARD_KIND_AGENT, CARD_KIND_AUTOMATION}:
        return None
    matched = False
    grants: list[str] = []
    for configured_grants in record.resource_grants.values():
        matched = True
        for grant in configured_grants:
            text = str(grant or "").strip()
            if text and text not in grants:
                grants.append(text)
    return tuple(grants) if matched else None


__all__ = [
    "LiveGrantCardError",
    "live_grants_for_resource",
    "resolve_live_grant_card",
    "resolve_live_grant_composition",
    "whole_card_grants",
]
