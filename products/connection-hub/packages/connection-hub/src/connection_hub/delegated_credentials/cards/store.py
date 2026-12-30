# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Durable storage for immutable card revisions and the current-revision pointer.

Layout under a shared bundle-storage root:

    delegated-cards/v1/grantors/<subject_hash>/cards/<access_id>/
        revisions/card_revision_<stamp>_<revision>_<hash12>.json
        current.json
        shares/<grantee_hash>.json          the owner's share with one person
    delegated-cards/v1/grantees/<grantee_hash>/shared/<access_id>.json
                                            the same share, indexed by the person

This module owns paths and object IO only. The mutation protocol — critical
section, updating marker, ordered commit — belongs to the card service.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import pathlib
import re
import time
from datetime import datetime
from typing import Any, Protocol

from connection_hub.delegated_credentials.cards.model import (
    CardAuthority,
    CardCurrentPointer,
    CardRecordError,
    authority_is_credentialless,
    card_authority_payload_hash,
    card_revision_name,
)
from connection_hub.delegated_credentials.durable_io import (
    DurableStorageError,
    list_child_names,
    read_json_or_none,
    unlink_guarded_async,
    write_json_atomic,
)

CARDS_DIRNAME = "delegated-cards"
CARDS_LAYOUT_VERSION = "v1"
GRANTORS_DIRNAME = "grantors"
CARDS_SUBDIRNAME = "cards"
REVISIONS_DIRNAME = "revisions"
CURRENT_FILENAME = "current.json"
SHARES_DIRNAME = "shares"
GRANTEES_DIRNAME = "grantees"
GRANTEE_SHARED_DIRNAME = "shared"
_SHARE_FILE_PATTERN = re.compile(r"^([0-9a-f]{64})\.json$")
_SHARED_CARD_FILE_PATTERN = re.compile(r"^([A-Za-z0-9_-]{1,128})\.json$")

_SUBJECT_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_ACCESS_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_REVISION_NAME_PATTERN = re.compile(
    r"^card_revision_[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{2}-[0-9]{3}"
    r"_[0-9]{8}_[0-9a-f]{12}(?:_[0-9a-f]{12})?\.json$"  # A card-version save adds its txn tag
)
_REVISION_NUMBER_PATTERN = re.compile(r"_([0-9]{8})_([0-9a-f]{12})(?:_[0-9a-f]{12})?\.json$")



VERSION_RECORD_KEY = "version_record"


def predecessor_record(before: Any, *, at: datetime, actor_kind: str) -> dict:
    """The version record of a revision written outside a card-version txn: no txn, only its base.

    Every writer links its revision to the one it replaced, so a later proof can walk the
    history by name (``policy_marker_settlement``). ``before`` is the replaced current
    pointer (an object or its dict), or None for a Card created on an absent id.
    """
    name = before.get("revision_name") if isinstance(before, dict) else getattr(before, "revision_name", None)
    return {"txn": "", "base": name if isinstance(name, str) and name else None,
            "at": at.isoformat(), "actor": {"kind": actor_kind}}

class CardStorageError(DurableStorageError):
    """Durable card storage could not be read or written."""


def subject_hash_for(grantor_subject: str) -> str:
    """The storage scope a grantor's cards live under."""
    return hashlib.sha256(str(grantor_subject or "").encode("utf-8")).hexdigest()


def validated_subject_hash(subject_hash: str) -> str:
    value = str(subject_hash or "").strip().lower()
    if not _SUBJECT_HASH_PATTERN.match(value):
        raise CardStorageError("subject_hash_invalid")
    return value


def validated_access_id(access_id: str) -> str:
    value = str(access_id or "").strip()
    if not _ACCESS_ID_PATTERN.match(value):
        raise CardStorageError("access_id_invalid")
    return value


def validated_revision_name(revision_name: str) -> str:
    value = str(revision_name or "").strip()
    if not _REVISION_NAME_PATTERN.match(value):
        raise CardStorageError("revision_name_invalid")
    return value


class DelegatedCardStore(Protocol):
    async def read_current(
        self, *, subject_hash: str, access_id: str
    ) -> CardCurrentPointer | None: ...

    async def read_revision(
        self, *, subject_hash: str, access_id: str, revision_name: str
    ) -> CardAuthority | None: ...

    async def write_revision(
        self, *, subject_hash: str, authority: CardAuthority, updated_at: datetime
    ) -> CardCurrentPointer: ...

    async def advance_current(
        self, *, subject_hash: str, pointer: CardCurrentPointer, card_version_txn: str = ""
    ) -> None: ...

    async def list_card_ids(self, *, subject_hash: str) -> list[str]: ...

    async def read_initial_authority(
        self, *, subject_hash: str, access_id: str
    ) -> CardAuthority | None: ...


# A card-version marker hint written while the rows are on carries this key.
MARKER_ROW_ERA_KEY = "_card_rows_era"



async def _guard_row_write(path) -> None:
    """A row write passes the SAME writer guards as the file write it stands for (proc-only, and under R the
    Card-lock owner check), BEFORE the CAS: a writer whose Redis lock expired is refused card_lock_lost before
    it can advance the row, instead of landing the row and failing only at the file hint."""
    from connection_hub.delegated_credentials.durable_io import _check_write_guards_async

    await _check_write_guards_async(path)


async def _guard_row(rows, path) -> None:
    """Every row claim, adoption and CAS: draw this operation's fence token FIRST, then the owner guard. A guard
    that passes after the draw proves the lock was held when the token was drawn, so a successor on that lock
    draws a larger one (a stale claim must lose, never the successor)."""
    await rows.draw_fence()
    await _guard_row_write(path)


def _without_era(document):
    if isinstance(document, dict) and MARKER_ROW_ERA_KEY in document:
        document = {key: value for key, value in document.items() if key != MARKER_ROW_ERA_KEY}
    return document


LOGGER = logging.getLogger("kdcube.connection_hub.cards")

# The owners whose rows are being looked at right now in this process, so that two lists at once start one look.
_FILLING: dict[tuple[str, str, str, str], asyncio.Task] = {}
# Until when (``time.monotonic``) an owner isn't looked at again here: a card nobody can read keeps its row as it is, and
# without a rest every list of that owner would start the same look again.
_RESTS_UNTIL: dict[tuple[str, str, str, str], float] = {}
FILLING_REST_SECONDS = 3600.0


class BundleStorageDelegatedCardStore:
    """``DelegatedCardStore`` over a shared bundle-storage root."""

    def __init__(self, storage_root: str | os.PathLike[str], *, lifecycle_lock_scope: str = "") -> None:
        self._root = pathlib.Path(storage_root) / CARDS_DIRNAME / CARDS_LAYOUT_VERSION
        # This implementation uses pathlib IO and same-directory OS rename.
        # An object-storage URI is NOT that backend and must not accidentally
        # become a relative local path for lifecycle transactions.
        source = os.fspath(storage_root)
        self.lifecycle_publish_backend = (
            "filesystem-atomic-rename"
            if pathlib.Path(storage_root).is_absolute() and "://" not in source else ""
        )
        # Explicit host capability, NEVER inferred from an absolute path. A
        # shared NFS/SMB mount is not proof of coherent cross-host flock.
        self.lifecycle_lock_scope = lifecycle_lock_scope if lifecycle_lock_scope in (
            "same-host-flock", "shared-flock-verified") else ""
        # PostgresCardRows when the host runs lock_backend=postgres. Then the pointer row
        # is the authority and current.json a hint written after it; without it the file is the pointer.
        self.card_rows: Any = None

    @property
    def root(self) -> pathlib.Path:
        return self._root

    def grantor_path(self, subject_hash: str) -> pathlib.Path:
        return self._root / GRANTORS_DIRNAME / validated_subject_hash(subject_hash) / CARDS_SUBDIRNAME

    def card_path(self, *, subject_hash: str, access_id: str) -> pathlib.Path:
        return self.grantor_path(subject_hash) / validated_access_id(access_id)

    def current_path(self, *, subject_hash: str, access_id: str) -> pathlib.Path:
        return self.card_path(subject_hash=subject_hash, access_id=access_id) / CURRENT_FILENAME

    def revision_path(
        self, *, subject_hash: str, access_id: str, revision_name: str
    ) -> pathlib.Path:
        return (
            self.card_path(subject_hash=subject_hash, access_id=access_id)
            / REVISIONS_DIRNAME
            / validated_revision_name(revision_name)
        )

    async def read_pointer_document(self, *, subject_hash: str, access_id: str) -> dict | None:
        """The Card's raw pointer document (any current.json schema), or None when the Card has none.

        b-core: the row decides once it exists; current.json is never preferred over it (C2). Without a row,
        nobody wrote this Card since the cutover: a writer holding THIS Card's lock adopts the file into a row
        (first touch, no scan); a reader without that lock reads the file and creates nothing.
        """
        path = self.current_path(subject_hash=subject_hash, access_id=access_id)
        rows = self.card_rows
        if rows is None:
            return await read_json_or_none(path)
        from .locks import current_lock_session
        from .pointer_authority import ABSENT_POINTER

        session = current_lock_session()
        holder = session is not None and session.holds(f"delegated-card:{validated_access_id(access_id)}")
        if holder:
            await _guard_row(rows, path)  # the Card's lock holder claims the row: guarded like a write
        document, _revision = await rows.read_pointer(subject_hash=subject_hash, access_id=access_id,
                                                      claim=holder)
        if document is None:
            hint = await read_json_or_none(path)
            if hint is None:
                return None
            if not holder:
                return hint
            await _guard_row(rows, path)
            document, _revision = await rows.adopt_pointer(subject_hash=subject_hash, access_id=access_id,
                                                           document=hint)
        return None if document == ABSENT_POINTER else document

    async def write_pointer_document(self, *, subject_hash: str, access_id: str, document: dict | None,
                                     card_version_txn: str = "") -> None:
        """Replace (or with None remove) the Card's pointer. b-core: the row CAS first, then the file hint."""
        path = self.current_path(subject_hash=subject_hash, access_id=access_id)
        from .card_version_reservation import assert_base_available
        await assert_base_available(self, subject_hash=subject_hash, access_id=access_id, own_txn=card_version_txn)
        if self.card_rows is not None:
            from .pointer_authority import ABSENT_POINTER

            credentialless = await self._credentialless_revisions(
                subject_hash=subject_hash, access_id=access_id, document=document)
            await _guard_row(self.card_rows, path)
            await self.card_rows.write_pointer(subject_hash=subject_hash, access_id=access_id,
                                               document=ABSENT_POINTER if document is None else dict(document),
                                               credentialless=credentialless)
        if document is None:
            await unlink_guarded_async(path)
        else:
            await write_json_atomic(path, dict(document))

    async def _credentialless_revisions(self, *, subject_hash: str, access_id: str,
                                        document: dict | None) -> list[str] | None:
        """Of the stored versions a pointer document names, those that carry no credential.

        Read from the versions themselves, here, where every pointer is written, so no writer can forget it or say
        something else. A version never changes, so this stays true for good. ``None`` when one of them cannot be
        read as the document names it: then the Card is opened by every listing, which says what is wrong with it.
        """
        found: list[str] = []
        sides = [document, *((document or {}).get(name) for name in ("before", "after"))]
        for side in sides:
            if not isinstance(side, dict) or not side.get("revision_name") or side["revision_name"] in found:
                continue
            try:
                payload = self._card_value(await self._read_revision_document(
                    subject_hash=subject_hash, access_id=access_id, revision_name=side["revision_name"]))
                if payload is None or card_authority_payload_hash(payload) != side.get("content_hash"):
                    return None
                if authority_is_credentialless(CardAuthority.from_mapping(payload)):
                    found.append(side["revision_name"])
            except (CardRecordError, CardStorageError, OSError, TypeError, ValueError):
                return None
        return found

    def _fill_credentialless_later(self, subject_hash: str) -> None:
        """Look at one owner's rows from before the column, beside the list that found them, so that the next list is
        quick. The list doesn't wait, and a failure changes nothing: a list after the rest finds the same rows again."""
        rows = self.card_rows
        owner = (rows.schema, rows.tenant, rows.project, subject_hash)
        if owner in _FILLING or time.monotonic() < _RESTS_UNTIL.get(owner, 0.0):
            return

        async def fill() -> None:
            try:
                filled = await self.fill_credentialless(subject_hash=subject_hash)
                LOGGER.info("[connection-hub.cards] credentialless rows filled=%s", filled)
            except Exception as exc:  # noqa: BLE001 - its kind only; the list has its answer already
                LOGGER.warning("[connection-hub.cards] credentialless rows not filled: %s", type(exc).__name__)
            finally:
                _RESTS_UNTIL[owner] = time.monotonic() + FILLING_REST_SECONDS
                _FILLING.pop(owner, None)
        _FILLING[owner] = asyncio.create_task(fill())

    async def fill_credentialless(self, *, subject_hash: str) -> int:
        """Look once at one owner's Cards whose rows are from before the column; how many rows were filled."""
        from ...concurrency import bounded_gather

        if self.card_rows is None:
            return 0

        async def one(access_id: str, document: dict) -> bool:
            names = await self._credentialless_revisions(
                subject_hash=subject_hash, access_id=access_id, document=document)
            return names is not None and await self.card_rows.fill_credentialless(
                subject_hash=subject_hash, access_id=access_id, document=document, credentialless=names)

        rows = await self.card_rows.owner_pointers_not_looked_at(subject_hash=subject_hash)
        return sum(await bounded_gather([one(access_id, document) for access_id, document in rows.items()]))

    def card_version_marker_path(self, txn: str) -> pathlib.Path:
        return self._root / "card-versions" / f"{txn}.json"

    async def read_marker_document(self, txn: str) -> dict | None:
        """The card-version txn marker (R1). b-core: the row decides once it exists; a marker file written before
        the cutover is adopted only by an operation that holds a Card lock (every marker op does); a lock-free
        reader reads the file and creates nothing.

        Every hint written while the rows are on carries MARKER_ROW_ERA_KEY.
        A tagged hint with no row is a hint of a row that was DELETED (a stale writer's late file write after a
        conditional delete): it reads as absent, is never adopted, and a locked reader removes it. Only an
        untagged hint, written before the cutover, can be adopted. No per-txn tombstone row is kept."""
        path = self.card_version_marker_path(txn)
        rows = self.card_rows
        if rows is None:
            return _without_era(await read_json_or_none(path))
        from .locks import current_lock_session

        session = current_lock_session()
        locked = session is not None and bool(session.resources)
        if locked:
            await _guard_row(rows, path)  # a locked read claims the row: guarded like a write
        document, _revision = await rows.read_marker(txn, claim=locked)
        if document is None:
            hint = await read_json_or_none(path)
            if hint is None:
                return None
            if isinstance(hint, dict) and hint.get(MARKER_ROW_ERA_KEY) is True:
                if locked:
                    await unlink_guarded_async(path)  # an orphan hint of a deleted row: bounded cleanup
                return None
            if not locked:
                return hint
            await _guard_row(rows, path)
            document, _revision = await rows.adopt_marker(txn, hint)
        return document

    async def write_marker_document(self, txn: str, document: dict) -> None:
        """R1: the marker's every transition is a CAS on its row, then the file hint (tagged as row-era when the
        rows are on, so a late hint can never resurrect a deleted row)."""
        hint = dict(document)
        if self.card_rows is not None:
            await _guard_row(self.card_rows, self.card_version_marker_path(txn))
            await self.card_rows.write_marker(txn, dict(document))
            hint[MARKER_ROW_ERA_KEY] = True
        await write_json_atomic(self.card_version_marker_path(txn), hint)

    async def delete_marker_document(self, txn: str) -> None:
        """R1: removal is a CAS too (a stale deleter never removes a newer state), then the file hint."""
        if self.card_rows is not None:
            await _guard_row(self.card_rows, self.card_version_marker_path(txn))
            await self.card_rows.delete_marker(txn)
        await unlink_guarded_async(self.card_version_marker_path(txn))

    async def read_current(
        self, *, subject_hash: str, access_id: str, consult_decision: bool = True
    ) -> CardCurrentPointer | None:
        """The committed current pointer.

        ``consult_decision=False`` is only for a listing that needs a Card's identity, never its current
        grants: a Card inside a Card transaction then reads as its last locally committed revision instead
        of refusing while the coordinator's decision or its effects are outstanding.
        """
        payload = await self.read_pointer_document(subject_hash=subject_hash, access_id=access_id)
        return await self._resolve_pointer_document(
            payload, subject_hash=subject_hash, access_id=access_id, consult_decision=consult_decision)

    async def read_listed_pointers(
        self, *, subject_hash: str, access_ids: list[str], credentialless: bool = True
    ) -> dict[str, CardCurrentPointer | None]:
        """The committed pointer of each of one owner's Cards, for a listing (``consult_decision=False``).

        Where the pointers are database rows, one query reads them all; a Card without a row still reads its
        file. An operation that holds Card locks reads Card by Card, because each such read is recorded or
        claims its row.

        ``credentialless=False`` leaves out (``None``) a Card whose current version is known to carry no
        credential. One nobody has looked at stays in, and its reader decides from the Card itself.
        """
        from ...concurrency import bounded_gather
        from .locks import current_lock_session
        from .pointer_authority import ABSENT_POINTER

        documents: dict[str, dict] = {}
        left_out: dict[str, frozenset[str]] = {}
        read_all = getattr(self.card_rows, "read_owner_pointers", None)
        if read_all is not None and current_lock_session() is None:
            documents = await read_all(subject_hash=subject_hash)
            if not credentialless:
                left_out, some_are_new = await self.card_rows.read_owner_credentialless(subject_hash=subject_hash)
                if some_are_new:
                    self._fill_credentialless_later(subject_hash)

        async def one(access_id: str) -> CardCurrentPointer | None:
            document = documents.get(access_id)
            if document is None:
                return await self.read_current(subject_hash=subject_hash, access_id=access_id,
                                               consult_decision=False)
            pointer = await self._resolve_pointer_document(
                None if document == ABSENT_POINTER else document,
                subject_hash=subject_hash, access_id=access_id, consult_decision=False)
            if pointer is not None and pointer.revision_name in left_out.get(access_id, ()):
                return None
            return pointer

        return dict(zip(access_ids, await bounded_gather([one(access_id) for access_id in access_ids])))

    async def _resolve_pointer_document(
        self, payload: dict | None, *, subject_hash: str, access_id: str, consult_decision: bool
    ) -> CardCurrentPointer | None:
        if payload is None:
            return None
        # Old readers reject this schema. New readers resolve staged pointers
        # through ONE shared transaction visibility point, never independently.
        from .lifecycle_store import LIFECYCLE_POINTER_SCHEMA, resolve_pointer
        if payload.get("schema") == LIFECYCLE_POINTER_SCHEMA:
            return await resolve_pointer(self, payload, subject_hash=subject_hash, access_id=access_id)
        from .update_store import UPDATE_POINTER_SCHEMA, resolve_pointer as resolve_update_pointer
        if payload.get("schema") == UPDATE_POINTER_SCHEMA:
            return await resolve_update_pointer(self, payload, subject_hash=subject_hash, access_id=access_id)
        # A staged cross-realm transaction resolves through its receipt too.
        from .transaction_store import TRANSACTION_POINTER_SCHEMA, resolve_pointer as resolve_transaction_pointer
        if payload.get("schema") == TRANSACTION_POINTER_SCHEMA:
            return await resolve_transaction_pointer(self, payload, subject_hash=subject_hash, access_id=access_id,
                                                     consult_decision=consult_decision)
        return CardCurrentPointer.from_mapping(payload)

    async def read_revision(
        self, *, subject_hash: str, access_id: str, revision_name: str
    ) -> CardAuthority | None:
        payload = await self._read_revision_payload(
            subject_hash=subject_hash,
            access_id=access_id,
            revision_name=revision_name,
        )
        if payload is None:
            return None
        return CardAuthority.from_mapping(payload)

    async def read_revision_as_written(
        self, *, subject_hash: str, access_id: str, revision_name: str
    ) -> tuple[CardAuthority, str] | None:
        """A revision and the hash of what was written. A Card from an earlier version lacks what Cards got later, so its own
        ``content_hash()`` is another one than its pointer names."""
        payload = await self._read_revision_payload(subject_hash=subject_hash, access_id=access_id, revision_name=revision_name)
        if payload is None:
            return None
        written = card_authority_payload_hash(payload)
        return CardAuthority.from_mapping(payload), written

    async def _read_revision_payload(
        self, *, subject_hash: str, access_id: str, revision_name: str
    ) -> dict | None:
        # The check comes first: a rollback removes a staged file before its marker, so a file read before the
        # check could pass it. Only a pointer that names the revision allows the other order.
        if not await self._revision_is_committed(subject_hash=subject_hash, access_id=access_id,
                                                revision_name=revision_name):
            return None
        return self._card_value(await self._read_revision_document(
            subject_hash=subject_hash, access_id=access_id, revision_name=revision_name))

    async def _read_revision_document(self, *, subject_hash: str, access_id: str, revision_name: str) -> Any:
        """The revision file as written, its version record included. It never changes once written, so a reader
        that needs the record and the Card value reads it once."""
        return await read_json_or_none(
            self.revision_path(subject_hash=subject_hash, access_id=access_id, revision_name=revision_name))

    @staticmethod
    def _card_value(document: Any) -> Any:
        if isinstance(document, dict):
            document.pop(VERSION_RECORD_KEY, None)  # Who and when beside the Card value, never in it
        return document

    @staticmethod
    def _version_record(document: Any) -> dict | None:
        record = document.get(VERSION_RECORD_KEY) if isinstance(document, dict) else None
        return dict(record) if isinstance(record, dict) else None

    async def read_version_record(self, *, subject_hash: str, access_id: str, revision_name: str) -> dict | None:
        """The version's own record {txn, actor, at, catalog, binding}; one direct read, None if absent."""
        return self._version_record(await self._read_revision_document(
            subject_hash=subject_hash, access_id=access_id, revision_name=revision_name))

    async def _revision_is_committed(self, *, subject_hash: str, access_id: str, revision_name: str,
                                     document: Any = None) -> bool:
        """``document`` is the revision file when the caller has already read it."""
        path = self.revision_path(subject_hash=subject_hash, access_id=access_id, revision_name=revision_name)
        update_marker = await read_json_or_none(path.with_suffix(".issuer-update.json"))
        if update_marker is not None:
            if not isinstance(update_marker, dict) or set(update_marker) != {"transaction_id"}:
                raise CardStorageError("issuer_update_revision_binding_invalid")
            from .update_store import read_receipt as read_update_receipt
            receipt = await read_update_receipt(self, update_marker["transaction_id"])
            if receipt is None:
                raise CardStorageError("issuer_update_receipt_missing")
            from ..issuer_update import IssuerUpdateQuery
            target = IssuerUpdateQuery.from_mapping(receipt["binding"]["request"]).target
            if ((target.subject_hash, target.access_id, receipt["after"]["revision_name"])
                    != (subject_hash, access_id, revision_name)):
                raise CardStorageError("issuer_update_revision_binding_invalid")
            return receipt["state"] == "committed"
        # A staged Card version is history only once its txn is published (D2: "not yet final
        # version does not work until theres final arrives").
        version_marker = await read_json_or_none(path.with_suffix(".card-version.json"))
        if version_marker is None:
            # The old publisher removed sidecars before its effects.
            # The immutable record still binds this version to that transaction.
            record = self._version_record(document) if document is not None else await self.read_version_record(
                subject_hash=subject_hash, access_id=access_id, revision_name=revision_name)
            if record is not None and record.get("txn"):
                version_marker = {"txn": record["txn"]}
        if version_marker is not None:
            from .transaction_store import card_version_revision_committed
            return await card_version_revision_committed(self, version_marker, subject_hash=subject_hash,
                                                         access_id=access_id, revision_name=revision_name)
        transaction_marker = await read_json_or_none(path.with_suffix(".card-transaction.json"))
        if transaction_marker is not None:
            from .transaction_store import revision_is_committed
            return await revision_is_committed(self, transaction_marker, subject_hash=subject_hash,
                                               access_id=access_id, revision_name=revision_name)
        marker = await read_json_or_none(path.with_suffix(".lifecycle.json"))
        if marker is None:
            return True  # ordinary immutable revision, unchanged v1 format
        if not isinstance(marker, dict) or set(marker) != {"transaction_id"}:
            raise CardStorageError("lifecycle_revision_binding_invalid")
        from .lifecycle_store import read_receipt

        receipt = await read_receipt(self, marker["transaction_id"])
        if receipt is None:
            raise CardStorageError("lifecycle_receipt_missing")
        entries = [entry for entry in receipt["targets"]
                   if (entry["subject_hash"], entry["access_id"], entry["after"]["revision_name"])
                   == (subject_hash, access_id, revision_name)]
        if len(entries) != 1:
            raise CardStorageError("lifecycle_revision_binding_invalid")
        return receipt["state"] == "committed"

    async def assert_current_version_readable(self, *, subject_hash: str, access_id: str,
                                              current: Any = None, record: Any = None) -> None:
        """The durable CardVersion serving fence, also used by cache hits."""
        from .transaction_store import assert_current_version_readable
        await assert_current_version_readable(self, subject_hash=subject_hash, access_id=access_id,
                                              current=current, record=record)

    async def read_current_authority(
        self, *, subject_hash: str, access_id: str, consult_decision: bool = True,
        pointer: CardCurrentPointer | None = None,
    ) -> tuple[CardCurrentPointer, CardAuthority] | None:
        """The latest committed revision, with its pointer's hash verified.

        ``None`` means the card is confirmed absent. A pointer that names a
        missing or altered revision raises: that is corruption, not absence.
        ``pointer`` is the committed pointer when a listing has just read it.
        """
        if pointer is None:
            pointer = await self.read_current(
                subject_hash=subject_hash, access_id=access_id, consult_decision=consult_decision
            )
        if pointer is None:
            return None
        # One read of the revision file serves the version fence, the commit check and the Card value. The
        # committed pointer names this revision and its hash, so the file cannot be a version rolled back since.
        document = await self._read_revision_document(
            subject_hash=subject_hash, access_id=access_id, revision_name=pointer.revision_name)
        await self.assert_current_version_readable(subject_hash=subject_hash, access_id=access_id,
                                                  current=pointer,
                                                  record=self._version_record(document) or {})
        if document is None or not await self._revision_is_committed(
                subject_hash=subject_hash, access_id=access_id, revision_name=pointer.revision_name,
                document=document):
            raise CardStorageError("current_revision_missing")
        payload = self._card_value(document)
        # Verify the immutable object exactly as it was written. A v1 reader
        # projects flat operations into the v2 in-memory map, which must not
        # change the hash used by its already-committed current pointer.
        if card_authority_payload_hash(payload) != pointer.content_hash:
            raise CardRecordError("revision_content_hash_mismatch")
        authority = CardAuthority.from_mapping(payload)
        if authority.card_revision != pointer.card_revision:
            raise CardRecordError("revision_number_mismatch")
        return pointer, authority

    async def write_revision(
        self, *, subject_hash: str, authority: CardAuthority, updated_at: datetime, record: dict | None = None,
        txn: str = "",
    ) -> CardCurrentPointer:
        """Write the immutable revision and return the pointer that commits it.

        Advancing ``current.json`` is a separate step so the caller can validate
        the written object first. ``record`` is the version's who and when,
        stored beside the Card value under ``version_record`` and never hashed.
        """
        content_hash = authority.content_hash()
        revision_name = card_revision_name(
            card_revision=authority.card_revision,
            content_hash=content_hash,
            updated_at=updated_at,
            txn=txn,
        )
        await write_json_atomic(
            self.revision_path(
                subject_hash=subject_hash,
                access_id=authority.access_id,
                revision_name=revision_name,
            ),
            authority.to_dict() if record is None else {**authority.to_dict(), VERSION_RECORD_KEY: dict(record)},
        )
        return CardCurrentPointer.for_revision(
            authority,
            revision_name=revision_name,
            content_hash=content_hash,
            updated_at=updated_at,
        )

    async def advance_current(self, *, subject_hash: str, pointer: CardCurrentPointer,
                              card_version_txn: str = "") -> None:
        from .lifecycle_store import assert_pointer_replaceable
        await assert_pointer_replaceable(self, subject_hash=subject_hash, access_id=pointer.access_id,
                                         card_version_txn=card_version_txn)
        await self.write_pointer_document(subject_hash=subject_hash, access_id=pointer.access_id,
                                          document=pointer.to_dict(), card_version_txn=card_version_txn)

    async def list_card_ids(self, *, subject_hash: str) -> list[str]:
        names = await list_child_names(self.grantor_path(subject_hash))
        return [name for name in names if _ACCESS_ID_PATTERN.match(name)]

    async def list_grantor_hashes(self) -> list[str]:
        names = await list_child_names(self._root / GRANTORS_DIRNAME)
        return [name for name in names if _SUBJECT_HASH_PATTERN.match(name)]

    async def find_current_authority(self, access_id: str) -> CardAuthority | None:
        """Find one Card by stable id across the durable grantor partitions.

        A Card id is globally stable. More than one matching partition is
        durable corruption and must stop migration rather than pick a winner.
        """

        identifier = validated_access_id(access_id)
        found: list[CardAuthority] = []
        for subject_hash in await self.list_grantor_hashes():
            if identifier not in await self.list_card_ids(subject_hash=subject_hash):
                continue
            loaded = await self.read_current_authority(
                subject_hash=subject_hash,
                access_id=identifier,
            )
            if loaded is None:
                continue
            _pointer, authority = loaded
            if subject_hash_for(authority.grantor_subject) != subject_hash:
                raise CardStorageError("card_grantor_partition_mismatch")
            found.append(authority)
        if len(found) > 1:
            raise CardStorageError("card_access_id_not_unique")
        return found[0] if found else None

    # -- Shares: the owner shares one Card with a named person --------
    #
    # The share next to the Card is the authority; the grantee index only
    # finds it. A share is written Card-side first; an unshare rewrites the
    # Card-side record as revoked, so it takes effect at once.

    def share_path(self, *, subject_hash: str, access_id: str, grantee_hash: str) -> pathlib.Path:
        return (
            self.card_path(subject_hash=subject_hash, access_id=access_id)
            / SHARES_DIRNAME
            / f"{validated_subject_hash(grantee_hash)}.json"
        )

    def grantee_share_path(self, *, grantee_hash: str, access_id: str) -> pathlib.Path:
        return (
            self._root
            / GRANTEES_DIRNAME
            / validated_subject_hash(grantee_hash)
            / GRANTEE_SHARED_DIRNAME
            / f"{validated_access_id(access_id)}.json"
        )

    async def read_share(self, *, subject_hash: str, access_id: str, grantee_hash: str) -> dict | None:
        return await read_json_or_none(
            self.share_path(subject_hash=subject_hash, access_id=access_id, grantee_hash=grantee_hash)
        )

    async def list_shares(self, *, subject_hash: str, access_id: str) -> list[dict]:
        directory = self.card_path(subject_hash=subject_hash, access_id=access_id) / SHARES_DIRNAME
        shares: list[dict] = []
        for name in await list_child_names(directory):
            match = _SHARE_FILE_PATTERN.match(name)
            if match is None:
                continue
            payload = await self.read_share(
                subject_hash=subject_hash, access_id=access_id, grantee_hash=match.group(1)
            )
            if isinstance(payload, dict):
                shares.append(payload)
        return shares

    async def write_share(
        self, *, subject_hash: str, access_id: str, grantee_hash: str, share: dict
    ) -> None:
        await write_json_atomic(
            self.share_path(subject_hash=subject_hash, access_id=access_id, grantee_hash=grantee_hash),
            share,
        )
        await write_json_atomic(
            self.grantee_share_path(grantee_hash=grantee_hash, access_id=access_id),
            {"access_id": access_id, "grantor_hash": validated_subject_hash(subject_hash)},
        )

    async def list_shared_with(self, *, grantee_hash: str) -> list[dict]:
        """The index entries for one person: which Card, under which owner partition."""

        directory = self._root / GRANTEES_DIRNAME / validated_subject_hash(grantee_hash) / GRANTEE_SHARED_DIRNAME
        entries: list[dict] = []
        for name in await list_child_names(directory):
            if _SHARED_CARD_FILE_PATTERN.match(name) is None:
                continue
            payload = await read_json_or_none(directory / name)
            if isinstance(payload, dict):
                entries.append(payload)
        return entries

    async def list_revision_names(self, *, subject_hash: str, access_id: str) -> list[str]:
        path = self.card_path(subject_hash=subject_hash, access_id=access_id) / REVISIONS_DIRNAME
        names = await list_child_names(path)
        return [name for name in names if _REVISION_NAME_PATTERN.match(name)
                and await self._revision_is_committed(subject_hash=subject_hash, access_id=access_id,
                                                      revision_name=name)]

    async def policy_recovery_candidates(
        self, *, subject_hash: str, access_id: str, current_revision: int,
        max_predecessors: int = 64, max_entries: int = 256,
    ) -> list[str]:
        """Names only, for ONE Card's broken historical predecessor chain.

        Bound directory enumeration itself, not a slice of an unbounded list.
        Ambiguous revision numbers refuse rather than selecting an object.
        Serving/publication checks remain the caller's exact-read proof.
        """
        directory = self.card_path(subject_hash=subject_hash, access_id=access_id) / REVISIONS_DIRNAME

        def names():
            ranked = {}
            try:
                with os.scandir(directory) as entries:
                    for count, entry in enumerate(entries, 1):
                        if count > max_entries:
                            raise CardStorageError("policy_recovery_history_limit")
                        if not _REVISION_NAME_PATTERN.fullmatch(entry.name):
                            continue
                        match = _REVISION_NUMBER_PATTERN.search(entry.name)
                        revision = int(match.group(1))
                        if not max(1, current_revision - max_predecessors) <= revision <= current_revision:
                            continue
                        if revision in ranked:
                            raise CardStorageError("policy_recovery_history_ambiguous")
                        ranked[revision] = entry.name
            except FileNotFoundError:
                return []
            return [ranked[revision] for revision in sorted(ranked, reverse=True)]

        return await asyncio.to_thread(names)

    async def read_initial_authority(
        self, *, subject_hash: str, access_id: str
    ) -> CardAuthority | None:
        """The lowest immutable revision for one Card, independent of clock order."""

        names = await self.list_revision_names(
            subject_hash=subject_hash,
            access_id=access_id,
        )
        ranked: list[tuple[int, str, str]] = []
        for name in names:
            match = _REVISION_NUMBER_PATTERN.search(name)
            if match is not None:
                ranked.append((int(match.group(1)), match.group(2), name))
        if not ranked:
            return None
        first_revision = min(revision for revision, _, _ in ranked)
        first = [item for item in ranked if item[0] == first_revision]
        if first_revision != 1:
            raise CardStorageError("initial_revision_missing")
        if len(first) != 1:
            raise CardStorageError("initial_revision_ambiguous")
        revision, expected_hash, name = first[0]
        payload = await self._read_revision_payload(
            subject_hash=subject_hash,
            access_id=access_id,
            revision_name=name,
        )
        if payload is None:
            raise CardStorageError("initial_revision_missing")
        if card_authority_payload_hash(payload)[:12] != expected_hash:
            raise CardRecordError("revision_content_hash_mismatch")
        authority = CardAuthority.from_mapping(payload)
        if authority.card_revision != revision:
            raise CardRecordError("revision_number_mismatch")
        return authority


__all__ = [
    "CARDS_DIRNAME",
    "CARDS_LAYOUT_VERSION",
    "CURRENT_FILENAME",
    "BundleStorageDelegatedCardStore",
    "CardStorageError",
    "DelegatedCardStore",
    "REVISIONS_DIRNAME",
    "validated_access_id",
    "validated_revision_name",
    "subject_hash_for",
    "validated_subject_hash",
]
