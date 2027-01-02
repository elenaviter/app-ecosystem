# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Authoritative live resolution for pointer-backed delegated grants."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from connection_hub.delegated_credentials.agent_capability_policy import AGENT_CAPABILITY_METADATA_PROPERTY
from connection_hub.delegated_credentials.application_operation_policy import (
    APPLICATION_OPERATIONS_PROPERTY,
)
from connection_hub.delegated_credentials.cards.cache import (
    CardCacheUnusable,
    DelegatedCardRuntimeCache,
    GrantorHeld,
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
from connection_hub.delegated_credentials.project_decision import PROJECT_ISSUER_KIND
from connection_hub.delegated_credentials.resource_operations import operations_for_resource
from connection_hub.delegated_credentials.user_owned_resources import is_user_connector_resource

ACCESS_SOURCES = ("manual", "oauth", "agent")

# The person may not use the deployment now (``cards/holds.py``). Never "revoked": the Card works again after the lift.
GRANTOR_HELD = GrantorHeld.reason


# The reasons that
# mean "a Card or its Control is being changed by a transaction right now",
# answered to people and models as one retryable reason.
AUTHORITY_UPDATING = "agent_authority_updating"
AUTHORITY_UPDATE_REASONS = frozenset({
    "card_updating", "control_card_updating", "card_projection_reconciling",
    "card_transaction_undecided", "card_effects_pending", "conversation_slice_prepared",
    # A published Card version whose effects are not all recorded yet (assert_current_version_readable).
    "card_version_effects_pending",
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


def _limits_its_tools(caller: CheckedCard, chain: Iterable[CheckedCard]) -> bool:
    """Whether a resource family may refuse the Card for how many tools it selected. That needs the whole list.

    A family is declared by an agent's descriptor Control, or by a project for the caller's own connectors.
    """
    return (any(AGENT_CAPABILITY_METADATA_PROPERTY in card.properties for card in chain)
            or any(is_user_connector_resource(resource) for resource in caller.resource_grants))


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
        cls, cache: DelegatedCardRuntimeCache, access_id: str, *, card_store: Any, asked: Iterable[str] | None = None,
        call_of: str = "",
    ) -> "_ChainSnapshot | None":
        try:
            in_run, entries = await cache.read_chain_in_current_run(
                access_id, max_cards=MAX_CONTROL_DEPTH + 1, asked=asked, call_of=call_of)
        except GrantorHeld:
            raise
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
        if asked is not None and _limits_its_tools(cards[access_id], cards.values()):
            return await cls.read(cache, access_id, card_store=card_store, call_of=call_of)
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
    """Return current Caller, Control, and Effective authority, or raise; see ``_resolve_composition``."""

    return await _resolve_composition(
        redis, tenant=tenant, project=project, access_id=access_id, expected_client_id=expected_client_id,
        expected_grantor_subject=expected_grantor_subject, expected_delegate_subject=expected_delegate_subject,
        card_store=card_store, project_families=project_families, asked=None)


async def _resolve_composition(
    redis: Any,
    *,
    tenant: str,
    project: str,
    access_id: str,
    expected_client_id: str,
    expected_grantor_subject: str,
    expected_delegate_subject: str,
    card_store: Any,
    project_families: Any,
    asked: Iterable[str] | None,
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

    With ``asked`` they may hold of their operations only those and no named services, so the composition is
    not handed out: ``resolve_live_grant_for`` answers from it.
    """

    pointer = _required_text(access_id, "access_id_missing")
    cache = DelegatedCardRuntimeCache(redis, tenant=tenant, project=project)
    grantor = str(expected_grantor_subject or "").strip()
    subject_hash = _subject_hash(grantor)
    record = None
    # A store without the grantor fences the Controls but not the Card; that
    # mixed case keeps the step-by-step path.
    try:
        snapshot = (await _ChainSnapshot.read(cache, pointer, card_store=card_store, asked=asked, call_of=subject_hash)
                    if card_store is None or subject_hash else None)
    except GrantorHeld as exc:
        raise LiveGrantCardError(exc.reason) from exc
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
            record = await resolver.resolve(subject_hash=subject_hash, access_id=pointer, for_call=True)
        except CardUnavailable as exc:
            raise LiveGrantCardError(exc.reason) from exc
    else:
        # Without a durable store this caller cannot sweep, so it fails closed
        # until a store owner (the Connection Hub cron) completes the sweep.
        try:
            in_run, entry = await cache.read_in_current_run(pointer, call_of=subject_hash)
        except GrantorHeld as exc:
            raise LiveGrantCardError(exc.reason) from exc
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

    if not subject_hash:
        # This caller did not know the person before the Card was read, so the reads above could not ask.
        try:
            held = await cache.grantor_is_held(_subject_hash(record.grantor_subject))
        except Exception as exc:
            raise LiveGrantCardError("lookup_unavailable") from exc
        if held is None:
            raise LiveGrantCardError("card_projection_reconciling")
        if held:
            raise LiveGrantCardError(GRANTOR_HELD)

    caller = record
    control = None
    project_control = None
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
                # The caller's own External MCP family policy; None closes the gate.
                result = await compose_control_hierarchy(caller, load_control=load_control,
                                                         project_families=project_families)
            except ControlCardMismatch as exc:
                raise LiveGrantCardError(exc.reason) from exc
        effective = result.effective_card
        control = result.control_card
        project_control = next((one for one in reversed(result.dependencies)
                                if one.issuer_kind == PROJECT_ISSUER_KIND), None)
    return ResolvedCardComposition(
        caller_card=caller,
        control_card=control,
        effective_card=effective,
        project_control=project_control,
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


# In a Card this stands for every operation, so a check that names its operations always asks for it as well.
EVERY_OPERATION = "*"


class OperationNotAsked(RuntimeError):
    """A question about an operation the check did not name. It is a fault of the caller and never a "no"."""


@dataclass(frozen=True)
class LiveGrantAnswer:
    """The current Effective Card for a check that named the operations it decides on.

    It says who the caller is, what it was granted, and which of the named operations it has. It has no list of
    operations and no named services, because it would not know them all. For the same reason ``properties`` has no
    ``kdcube.application_operations``: ask ``application_policy_for`` with the operation.
    """

    asked: frozenset[str]
    access_id: str
    client_id: str
    grantor_subject: str
    delegate_subject: str
    card_kind: str
    card_revision: int
    expires_at: int
    identity_scope: str
    entry_resource: str
    resource_grants: Mapping[str, tuple[str, ...]]
    properties: Mapping[str, Any]
    _operations: Mapping[str, tuple[str, ...]] = field(repr=False)
    _application_policy: Any = field(repr=False)

    def operations_among(self, names: Iterable[str], *, resource: str) -> tuple[str, ...]:
        """Those of ``names`` that the Card has for this resource, and ``*`` when the Card has that."""
        wanted = {str(name) for name in names}
        self._require_asked(wanted)
        held = operations_for_resource(self._operations, resource)
        return tuple(name for name in held if name in wanted or name == EVERY_OPERATION)

    def resource_operations_among(self, names: Iterable[str]) -> dict[str, tuple[str, ...]]:
        """The same for every resource the Card has operations on, by its name on the Card; empty where it has none."""
        wanted = {str(name) for name in names}
        self._require_asked(wanted)
        return {resource: tuple(name for name in held if name in wanted or name == EVERY_OPERATION)
                for resource, held in self._operations.items()}

    def application_policy_for(self, operation: str) -> Any:
        """The Card's application policy for this one operation, or ``None``; other operations' roles may lack in it."""
        self._require_asked({str(operation)})
        return self._application_policy

    def _require_asked(self, wanted: set[str]) -> None:
        if not wanted <= self.asked:
            raise OperationNotAsked("operation_not_asked")


async def resolve_live_grant_for(
    redis: Any,
    *,
    operations: Iterable[str],
    tenant: str,
    project: str,
    access_id: str,
    expected_client_id: str = "",
    expected_grantor_subject: str = "",
    expected_delegate_subject: str = "",
    card_store: Any = None,
    project_families: Any = None,
) -> LiveGrantAnswer | None:
    """``resolve_live_grant_card`` for a check that names its operations, so that Redis sends only those.

    The same Cards are read at the same moment and composed by the same code. Each operation is decided on its
    own there, so the answer about a named one is the same as from the whole list. Where a resource family limits
    how many tools a Card may select, the whole list is read.

    One difference is meant: named services are not combined here. Two Cards whose named services do not fit each
    other are refused by ``resolve_live_grant_card`` for everything, and here not for the named operations.
    """
    asked = frozenset({str(name).strip() for name in operations} | {EVERY_OPERATION})
    if "" in asked:
        raise ValueError("asked_operation_empty")
    composition = await _resolve_composition(
        redis, tenant=tenant, project=project, access_id=access_id, expected_client_id=expected_client_id,
        expected_grantor_subject=expected_grantor_subject, expected_delegate_subject=expected_delegate_subject,
        card_store=card_store, project_families=project_families, asked=asked)
    if composition is None:
        return None
    card = composition.effective_card
    return LiveGrantAnswer(
        asked=asked, resource_grants=card.resource_grants,
        properties={name: value for name, value in card.properties.items() if name != APPLICATION_OPERATIONS_PROPERTY},
        # A policy that is there but empty stays there: it selects nothing, which is not the same as no policy.
        _application_policy=(card.properties[APPLICATION_OPERATIONS_PROPERTY] or {}
                             if APPLICATION_OPERATIONS_PROPERTY in card.properties else None),
        _operations={resource: tuple(name for name in names if name in asked)
                     for resource, names in card.resource_operations.items()},
        **{name: getattr(card, name) for name in (
            "access_id", "client_id", "grantor_subject", "delegate_subject", "card_kind", "card_revision",
            "expires_at", "identity_scope", "entry_resource")})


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
    "GRANTOR_HELD",
    "LiveGrantAnswer",
    "OperationNotAsked",
    "resolve_live_grant_for",
    "LiveGrantCardError",
    "live_grants_for_resource",
    "resolve_live_grant_card",
    "resolve_live_grant_composition",
    "whole_card_grants",
]
