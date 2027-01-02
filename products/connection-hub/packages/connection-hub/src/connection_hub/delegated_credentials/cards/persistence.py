# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The card persistence port.

Composing durable card storage belongs to whoever owns the storage root, so
policy code receives this contract instead of building the pieces itself.

    load          committed authority and its live handles, or None when the
                  card is absent, expired, or revoked; credential-free cards
                  return an empty handle set
    current_revision
                  the committed revision whatever its state, 0 with no durable
                  history — the expected_revision a write must pass
    persist       commits the next revision; a mismatched expected_revision
                  raises CardConflict
    forget        revokes the card and drops its handles
    list_active   active, unexpired cards for one grantor, newest first
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Mapping, Protocol

from connection_hub.concurrency import bounded_gather
from connection_hub.delegated_credentials.cache_settings import (
    DelegatedCacheSettings,
)
from connection_hub.delegated_credentials.authority_config import (
    AUTHORITY_BACKEND_POSTGRESQL,
    AUTHORITY_BACKEND_REDIS_MIGRATION_SOURCE,
)
from connection_hub.delegated_credentials.cards.cache import (
    DelegatedCardRuntimeCache,
)
from connection_hub.delegated_credentials.cards.credential_handles import (
    CardCredentialHandleStore,
    RedisCardCredentialHandleStore,
)
from connection_hub.delegated_credentials.cards.model import (
    CARD_STATE_ACTIVE,
    CARD_STATE_REVOKED,
    CardAuthority,
    CardCredentialHandles,
    CardCurrentPointer,
    authority_is_credential_free,
    authority_is_credentialless,
)
from connection_hub.delegated_credentials.cards.resolver import (
    CardUnavailable,
    DelegatedCardResolver,
)
from connection_hub.delegated_credentials.cards.service import (
    BeforeCardCommit,
    CardConflict,
    CardMutationLock,
    CardServingUnavailable,
    DelegatedCardService,
)
from connection_hub.delegated_credentials.cards.store import (
    CardStorageError,
    subject_hash_for,
)

LoadedCard = tuple[CardAuthority, CardCredentialHandles]


class CardPersistence(Protocol):
    async def load(self, access_id: str, *, subject_hash: str) -> LoadedCard | None: ...

    async def current_revision(self, access_id: str, *, subject_hash: str) -> int: ...

    async def persist(
        self,
        authority: CardAuthority,
        handles: CardCredentialHandles,
        *,
        subject_hash: str,
        expected_revision: int,
    ) -> None: ...

    async def persist_guarded(
        self, authority: CardAuthority, handles: CardCredentialHandles, *,
        subject_hash: str, expected_revision: int,
        before_commit: BeforeCardCommit,
    ) -> None: ...

    async def forget_guarded(
        self, authority: CardAuthority, *, subject_hash: str,
        before_commit: BeforeCardCommit,
    ) -> None: ...

    async def forget(
        self,
        authority: CardAuthority,
        *,
        subject_hash: str,
        revoked_authority: CardAuthority | None = None,
    ) -> None: ...

    async def list_active(
        self, *, subject_hash: str, now: int | None = None
    ) -> list[CardAuthority]: ...

    async def load_current(self, access_id: str, *, subject_hash: str) -> LoadedCard | None: ...

    async def current_revision_time(self, access_id: str, *, subject_hash: str) -> str: ...

    async def list_current(
        self, *, subject_hash: str, credentialless: bool = True
    ) -> list[CardAuthority]: ...

    async def list_all_current(self, *, subject_hash: str) -> list[CardAuthority]: ...

    async def load_initial(
        self, access_id: str, *, subject_hash: str
    ) -> CardAuthority | None: ...


_log = logging.getLogger(__name__)
_REASON_CODE = re.compile(r"[a-z][a-z0-9_.]{0,79}")


def _failure_reason(exc: BaseException) -> str:
    """A fixed failure code for the log: a storage reason code, else the exception type, never its text."""
    reason = getattr(exc, "reason", None)
    return reason if isinstance(reason, str) and _REASON_CODE.fullmatch(reason) else type(exc).__name__


class DurableCardPersistence:
    """Immutable revisions in bundle storage, projected into Redis."""

    def __init__(
        self,
        *,
        redis: Any,
        tenant: str,
        project: str,
        card_store: Any,
        mutation_lock: CardMutationLock,
        settings: DelegatedCacheSettings | None = None,
        credential_handles: CardCredentialHandleStore | None = None,
        authority_backend: str = AUTHORITY_BACKEND_REDIS_MIGRATION_SOURCE,
    ) -> None:
        resolved = settings or DelegatedCacheSettings()
        cache = DelegatedCardRuntimeCache(redis, tenant=tenant, project=project)
        self._cards = DelegatedCardService(
            store=card_store,
            cache=cache,
            mutation_lock=mutation_lock,
            settings=resolved,
        )
        self._resolver = DelegatedCardResolver(cache=cache, store=card_store, settings=resolved)
        selected_backend = str(authority_backend or "").strip().lower()
        if (
            credential_handles is None
            and selected_backend == AUTHORITY_BACKEND_POSTGRESQL
        ):
            raise CardServingUnavailable(
                "selected_authority.credential_handles_not_bound"
            )
        self._handles = credential_handles or RedisCardCredentialHandleStore(
            redis,
            tenant=tenant,
            project=project,
        )
        self._store = card_store

    @property
    def card_service(self) -> DelegatedCardService:
        """The Card service this persistence writes through."""
        return self._cards

    @property
    def card_store(self) -> Any:
        """The Card store the transaction participant stages in."""
        return self._store

    async def load(self, access_id: str, *, subject_hash: str, for_call: bool = False) -> LoadedCard | None:
        """``for_call``: the Card is to allow a call, so a held person's is refused (``cards/holds.py``)."""
        authority = await self._resolver.resolve(
            subject_hash=subject_hash, access_id=access_id, for_call=for_call
        )
        if authority is None:
            return None
        # The projection is keyed by access_id alone, so ownership is confirmed
        # against the card itself rather than the path it was read from.
        if subject_hash_for(authority.grantor_subject) != str(subject_hash):
            return None
        if authority_is_credential_free(authority):
            return authority, CardCredentialHandles(access_id=authority.access_id)
        try:
            handles = await self._handles.read(authority)
        except Exception as exc:
            raise CardServingUnavailable(
                "credential_handles_unavailable",
                access_id=authority.access_id,
            ) from exc
        return authority, handles

    async def current_revision(self, access_id: str, *, subject_hash: str) -> int:
        return await self._cards.current_revision(
            subject_hash=subject_hash, access_id=access_id
        )

    async def persist(
        self,
        authority: CardAuthority,
        handles: CardCredentialHandles,
        *,
        subject_hash: str,
        expected_revision: int,
        before_commit: BeforeCardCommit | None = None,
    ) -> None:
        now = int(time.time())
        guard = {"before_commit": before_commit} if before_commit is not None else {}
        await self._cards.commit(
            authority,
            subject_hash=subject_hash,
            expected_revision=expected_revision,
            now=now,
            **guard,
        )
        try:
            if authority_is_credential_free(authority):
                await self._handles.remove(authority)
            else:
                await self._handles.write(authority, handles)
        except Exception as exc:
            # The revision is committed; the handles it references are not.
            raise CardServingUnavailable(
                "credential_handles_unavailable", access_id=authority.access_id
            ) from exc

    async def persist_guarded(
        self, authority: CardAuthority, handles: CardCredentialHandles, *,
        subject_hash: str, expected_revision: int,
        before_commit: BeforeCardCommit,
    ) -> None:
        await self.persist(authority, handles, subject_hash=subject_hash,
                           expected_revision=expected_revision, before_commit=before_commit)

    async def forget_guarded(
        self, authority: CardAuthority, *, subject_hash: str,
        before_commit: BeforeCardCommit,
    ) -> None:
        await self.forget(authority, subject_hash=subject_hash, before_commit=before_commit)

    async def read_lifecycle_identities(self, request: Any) -> tuple[CardAuthority, CardAuthority]:
        # Deliberately bypass load_current/resolver, which may restore caches.
        return await self._cards.read_lifecycle_identities(request)

    async def update_issuer(self, query: Any, *, actor_subject: str, before_commit: Any) -> dict[str, Any]:
        # Preserve credential handles exactly; this path only widens durable
        # non-secret selections and never calls the handle store.
        return await self._cards.update_issuer(query, actor_subject=actor_subject, before_commit=before_commit)

    async def read_issuer_update_authority(self, receipt: Mapping[str, Any]) -> CardAuthority | None:
        from ..issuer_update import IssuerUpdateQuery
        if receipt.get("state") != "committed":
            return None
        query = IssuerUpdateQuery.from_mapping(receipt["binding"]["request"])
        pointer = CardCurrentPointer.from_mapping(receipt["after"])
        authority = await self._store.read_revision(subject_hash=query.target.subject_hash,
            access_id=query.target.access_id, revision_name=pointer.revision_name)
        if authority is None or authority.content_hash() != pointer.content_hash:
            raise CardStorageError("issuer_update_result_binding_invalid")
        return authority

    async def revoke_lifecycle(self, request: Any, *, actor_subject: str, before_commit: Any) -> dict[str, Any]:
        async def cleanup(authorities):
            # Executed after shared authoritative commit but while BOTH Card
            # fences are still held. Failure leaves committed/serving-pending.
            for authority in authorities:
                await self._handles.remove(authority)

        return await self._cards.revoke_lifecycle(request, actor_subject=actor_subject,
                                                 before_commit=before_commit, after_commit=cleanup)

    async def load_lifecycle_receipt(self, request: Any, *, actor_subject: str) -> dict[str, Any] | None:
        from .lifecycle import LifecycleRefused
        from .lifecycle_store import read_receipt

        receipt = await read_receipt(self._store, request.transaction_id(actor_subject))
        if receipt is not None and receipt["binding"] != request.binding(actor_subject):
            raise LifecycleRefused("issuer_lifecycle_replay_changed")
        return receipt

    async def forget(
        self,
        authority: CardAuthority,
        *,
        subject_hash: str,
        revoked_authority: CardAuthority | None = None,
        before_commit: BeforeCardCommit | None = None,
    ) -> None:
        guard = {"before_commit": before_commit} if before_commit is not None else {}
        await self._cards.revoke(
            subject_hash=subject_hash,
            access_id=authority.access_id,
            expected_revision=authority.card_revision,
            revoked_authority=revoked_authority,
            **guard,
        )
        await self._handles.remove(authority)

    async def list_active(
        self, *, subject_hash: str, now: int | None = None
    ) -> list[CardAuthority]:
        return await self._resolver.list_active(subject_hash=subject_hash, now=now)

    # -- owner-facing reads that see expired cards ---------------------------
    #
    # Why: expiry ends the credential, not the grantor's work. The grants,
    # selections, account bindings and policies on an expired card are the
    # part that took time to shape, and they live on in the durable revision.
    # These two reads let the owner's own surfaces list and renew such a card.
    # They are never authority for a call: the resolver and list_active keep
    # refusing anything expired or revoked.

    async def load_current(self, access_id: str, *, subject_hash: str) -> LoadedCard | None:
        """The durable current revision in any state, expired included, with
        whatever credential handles still exist. An expired Card returns
        empty handles; its durable authorization record remains available to
        the owner for renewal or review."""
        try:
            current = await self._store.read_current_authority(
                subject_hash=subject_hash, access_id=access_id
            )
        except Exception as exc:
            raise CardUnavailable("durable_card_unreadable") from exc
        if current is None:
            return None
        _, authority = current
        if subject_hash_for(authority.grantor_subject) != str(subject_hash):
            return None
        if authority_is_credential_free(authority):
            return authority, CardCredentialHandles(access_id=authority.access_id)
        try:
            handles = await self._handles.read_current(authority)
        except Exception as exc:
            raise CardUnavailable("credential_handles_unreadable") from exc
        return authority, handles

    async def current_revision_time(self, access_id: str, *, subject_hash: str) -> str:
        """When the current revision was written (UTC ISO text), or "" when there is none."""
        try:
            current = await self._store.read_current_authority(subject_hash=subject_hash, access_id=access_id)
        except Exception as exc:
            raise CardUnavailable("durable_card_unreadable") from exc
        return str(current[0].updated_at or "") if current is not None else ""

    async def list_current(
        self, *, subject_hash: str, credentialless: bool = True
    ) -> list[CardAuthority]:
        """Every card the grantor still owns: active and expired, revoked
        excluded. Durable membership decides, as for list_active.

        ``credentialless=False`` leaves out the Cards that carry no credential,
        and does not open those the store knows as such."""
        return [
            authority
            for authority in await self._list_owner_cards(
                subject_hash=subject_hash, revoked=False, credentialless=credentialless)
            if authority.state == CARD_STATE_ACTIVE
            and (credentialless or not authority_is_credentialless(authority))
        ]

    async def list_all_current(self, *, subject_hash: str) -> list[CardAuthority]:
        """Every durable current revision, including revoked history.

        Identity lookup needs this while old non-canonical IDs still exist: a
        renewed consent must find the tuple stored on a revoked Card instead of
        creating a second Card at the new canonical id.
        """
        return await self._list_owner_cards(subject_hash=subject_hash, revoked=True)

    async def _list_owner_cards(
        self, *, subject_hash: str, revoked: bool, credentialless: bool = True
    ) -> list[CardAuthority]:
        try:
            durable_ids = await self._store.list_card_ids(subject_hash=subject_hash)
        except Exception as exc:
            raise CardUnavailable("durable_card_unreadable") from exc
        # Authorities only: these listings (identity lookup, the owner's Cards) never use credential
        # handles, so one Card whose handles cannot be read (an agent Card's resident bearer) must not make
        # every other Card of the owner unlistable. A Card that needs its handles reads them when used.
        # A Card inside a Card transaction (another refresh rotating it) lists as its last committed
        # revision: its identity fields never change in a transaction, so this listing need not wait for
        # the coordinator's decision or the transaction's effects. Its own use still waits for them.
        # The pointers come first, together: each says whether its Card is revoked, and a person who worked with
        # many agents has more revoked Cards than live ones. Without ``revoked`` those are never opened.
        # Each remaining Card's current revision is its own few reads; read the Cards together, a few at a
        # time, in listing order. One unreadable Card still makes the whole listing unavailable.
        read_pointers = getattr(self._store, "read_listed_pointers", None)
        pointers: dict[str, CardCurrentPointer | None] | None = None
        if callable(read_pointers):
            try:
                pointers = await read_pointers(
                    subject_hash=subject_hash, access_ids=durable_ids, credentialless=credentialless)
            except Exception as exc:
                _log.warning("Card listing could not read a Card (reason=%s)", _failure_reason(exc))
                raise CardUnavailable("durable_card_unreadable") from exc
            durable_ids = [
                access_id for access_id in durable_ids
                if (pointer := pointers[access_id]) is not None
                and (revoked or pointer.state != CARD_STATE_REVOKED)
            ]

        async def read_one(access_id: str) -> tuple[CardCurrentPointer, CardAuthority] | None:
            known = {"pointer": pointers[access_id]} if pointers is not None else {}
            try:
                return await self._store.read_current_authority(
                    subject_hash=subject_hash, access_id=access_id, consult_decision=False, **known
                )
            except Exception as exc:
                _log.warning("Card listing could not read a Card (reason=%s)", _failure_reason(exc))
                raise CardUnavailable("durable_card_unreadable") from exc

        found: list[CardAuthority] = []
        for current in await bounded_gather([read_one(access_id) for access_id in durable_ids]):
            if current is None:
                continue
            _, authority = current
            if subject_hash_for(authority.grantor_subject) != str(subject_hash):
                continue
            found.append(authority)
        return found

    async def read_listed(self, access_id: str, *, subject_hash: str) -> CardAuthority | None:
        """One Card exactly as ``list_all_current`` lists it, without reading the owner's other Cards.

        Any state, revoked included; no credential handles; a Card inside a Card transaction reads as its last
        committed revision. ``None`` when this owner has no such Card.
        """
        try:
            current = await self._store.read_current_authority(
                subject_hash=subject_hash, access_id=access_id, consult_decision=False
            )
        except Exception as exc:
            _log.warning("Card identity could not read its Card (reason=%s)", _failure_reason(exc))
            raise CardUnavailable("durable_card_unreadable") from exc
        if current is None or subject_hash_for(current[1].grantor_subject) != str(subject_hash):
            return None
        return current[1]

    async def load_initial(
        self, access_id: str, *, subject_hash: str
    ) -> CardAuthority | None:
        """Read the first immutable revision for an explicit migration."""

        try:
            authority = await self._store.read_initial_authority(
                subject_hash=subject_hash,
                access_id=access_id,
            )
        except Exception as exc:
            raise CardUnavailable("durable_card_history_unreadable") from exc
        if authority is None:
            return None
        if subject_hash_for(authority.grantor_subject) != str(subject_hash):
            return None
        return authority


__all__ = [
    "CardPersistence",
    "DurableCardPersistence",
    "LoadedCard",
]
