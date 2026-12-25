# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""W661 lock (b), b-core: the Card's mutable objects as PostgreSQL rows fenced by compare-and-swap.

Design (Ops 19:28Z + 20:29Z, Spark OK 20:30Z with C1 and C2):

- The ONE mutable object per Card, its current pointer, is a row in ``connection_hub_card_pointers``. It holds
  the whole links-only pointer document (any of the four ``current.json`` schemas: plain, W578 transaction,
  issuer update, lifecycle), bounded, plus ``row_revision``. Every change is
  ``UPDATE ... WHERE key AND row_revision = <the revision this operation read>``. Zero rows is a stale writer,
  refused ``card_pointer_moved`` whatever its lock state: the advisory lock only serializes the normal case.
- The card-version txn marker is a row in ``connection_hub_card_version_txns`` under the same rule (R1).
- ``current.json`` and the marker file stay as HINTS, written after the row; once a row exists no reader
  prefers the file (C2). A missing row means nobody wrote that object since the cutover: a writer holding the
  Card lock then creates the row from the file (first touch, INSERT ... ON CONFLICT DO NOTHING, no scan); a
  reader that holds no lock never creates a row.
- The revision an operation read is remembered in its row context (locks.CardRowOperation, one per Card
  operation, opened by row_fenced_lock around whatever mutation lock serializes the normal case: the local flock,
  or the per-Card KDCube Redis cluster lock of option R), so a write can only fence against what this operation
  actually decided on. A write with nothing observed is refused. The lock is the performance layer; the CAS is
  the storage-level optimistic check the KDCube data-bus doc requires (operator 21:50Z: "R now, with P").

Rows hold links and ids only (revision names, checksums, versions, txn ids), never a Card body.
"""

from __future__ import annotations

import re
from typing import Any

from service_foundation.coordination.durable_wire import canonical_json_bytes, parse_canonical_json_bytes, sha256_hex

from .store import CardStorageError

TABLE_CARD_POINTERS = "connection_hub_card_pointers"
TABLE_CARD_VERSION_TXNS = "connection_hub_card_version_txns"
TABLE_CARD_POINTER_AUTHORITY = "connection_hub_card_pointer_authority"
POINTER_DOCUMENT_MAX_BYTES = 4096
MARKER_DOCUMENT_MAX_BYTES = 65536
# A removed pointer (an aborted create of a new id) stays a row, so row_revision never restarts (no ABA).
ABSENT_POINTER = {"schema": "connection_hub.card-current-absent.v1"}
_SCHEMA_PATTERN = re.compile(r"^kdcube_[a-z0-9_]{1,56}$")


def card_pointer_schema_sql(schema: str) -> str:
    if not _SCHEMA_PATTERN.fullmatch(str(schema or "")):
        raise ValueError("The exact validated tenant/project schema is required.")
    return f"""
CREATE SCHEMA IF NOT EXISTS {schema};

CREATE TABLE IF NOT EXISTS {schema}.{TABLE_CARD_POINTERS} (
    tenant        TEXT NOT NULL,
    project       TEXT NOT NULL,
    subject_hash  TEXT NOT NULL,
    access_id     TEXT NOT NULL,
    document      BYTEA NOT NULL CHECK (octet_length(document) BETWEEN 2 AND {POINTER_DOCUMENT_MAX_BYTES}),
    digest        CHAR(64) NOT NULL,
    row_revision  BIGINT NOT NULL CHECK (row_revision >= 1),
    fence_token   BIGINT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant, project, subject_hash, access_id)
);
ALTER TABLE {schema}.{TABLE_CARD_POINTERS} ADD COLUMN IF NOT EXISTS fence_token BIGINT NULL;
-- Of the stored versions the document names, those that carry no credential, written in one statement with the
-- document. NULL: nobody looked. It counts only for a version it names, so a writer that does not know the column
-- leaves a name behind that no pointer uses any more, never a wrong answer.
ALTER TABLE {schema}.{TABLE_CARD_POINTERS} ADD COLUMN IF NOT EXISTS credentialless_revisions TEXT[] NULL;

CREATE TABLE IF NOT EXISTS {schema}.{TABLE_CARD_VERSION_TXNS} (
    tenant        TEXT NOT NULL,
    project       TEXT NOT NULL,
    txn           TEXT NOT NULL,
    document      BYTEA NOT NULL CHECK (octet_length(document) BETWEEN 2 AND {MARKER_DOCUMENT_MAX_BYTES}),
    row_revision  BIGINT NOT NULL CHECK (row_revision >= 1),
    incarnation   TEXT NOT NULL DEFAULT gen_random_uuid()::text,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant, project, txn)
);
-- Infra's ABA HOLD (9cd86893): a deleted and re-created marker row restarts at row_revision 1, so the CAS
-- also names the row's incarnation (random, set at creation): a stale observation never matches a new row.
ALTER TABLE {schema}.{TABLE_CARD_VERSION_TXNS}
    ADD COLUMN IF NOT EXISTS incarnation TEXT NOT NULL DEFAULT gen_random_uuid()::text;
-- Infra's post-owner-guard HOLD (6e0320df) and Ops' late-claim review (b1693251): a locked read claims the row
-- with its operation's fence token unless a newer token holds it, and every CAS requires the claiming token.
ALTER TABLE {schema}.{TABLE_CARD_VERSION_TXNS} ADD COLUMN IF NOT EXISTS fence_token BIGINT NULL;
-- One sequence per schema orders the tokens (no per-Card or per-operation key; it lives with the rows it fences,
-- so a database restore moves both together).
-- CACHE 1 (Ops): the fence order needs nextval order to equal real-time order across connections; a cached
-- sequence hands each session its own block, so never raise it.
CREATE SEQUENCE IF NOT EXISTS {schema}.{SEQUENCE_CARD_ROW_FENCE} CACHE 1;

CREATE TABLE IF NOT EXISTS {schema}.{TABLE_CARD_POINTER_AUTHORITY} (
    tenant        TEXT NOT NULL,
    project       TEXT NOT NULL,
    activated_at  TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant, project)
);
"""


def _encode(document: Any, *, limit: int) -> bytes:
    if not isinstance(document, dict):
        raise CardStorageError("card_row_document_invalid")
    encoded = canonical_json_bytes(document)
    if not 2 <= len(encoded) <= limit:
        raise CardStorageError("card_row_document_too_large")
    return encoded


SEQUENCE_CARD_ROW_FENCE = "connection_hub_card_row_fence"


def _session():
    from .locks import current_lock_session

    return current_lock_session()


class PostgresCardRows:
    """The pointer and txn-marker rows of one tenant/project. ``pool`` is a dedicated, bounded asyncpg pool."""

    def __init__(self, pool: Any, *, schema: str, tenant: str, project: str) -> None:
        if not _SCHEMA_PATTERN.fullmatch(str(schema or "")):
            raise ValueError("The exact validated tenant/project schema is required.")
        self.pool, self.schema, self.tenant, self.project = pool, schema, str(tenant), str(project)

    async def ensure_schema(self) -> None:
        """Idempotent bootstrap, guarded as KDCube prescribes for concurrent proc replicas (critical-section-README,
        "Database Bootstrap Critical Section"): one transaction under pg_advisory_xact_lock, on ONE connection."""
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                         f"{self.schema}:connection-hub-card-rows-schema")
                await connection.execute(card_pointer_schema_sql(self.schema))

    # ---- one statement, on this operation's lock session when there is one --------------------------------

    async def _fetchrow(self, query: str, *args: Any) -> Any:
        # Each statement on its own pool connection: the fence is the row CAS, not a session (option P under R).
        async with self.pool.acquire() as connection:
            return await connection.fetchrow(query, *args)

    async def draw_fence(self) -> None:
        """This operation's fence token, drawn once per lock acquisition. The store calls it BEFORE the owner
        guard of every claim and write: the guard then proves the lock was still held after the draw, so any
        successor on that lock draws a larger token (the ordering a late claim needs to lose)."""
        session = _session()
        if session is not None and session.fence_token is None:
            row = await self._fetchrow(f"SELECT nextval('{self.schema}.{SEQUENCE_CARD_ROW_FENCE}') AS token")
            session.fence_token = int(row["token"])

    async def _claim_token(self) -> int:
        """The token to claim or create with. The store has drawn it before its guard; a direct row caller (no
        owner guard to order against) draws it here."""
        await self.draw_fence()
        return _session().fence_token

    def _claimed(self, kind: str, key: tuple, token: int | None) -> None:
        """Record (or with None forget) the token this operation holds the row's claim with."""
        if token is None:
            _session().claims.pop((kind, key), None)
        else:
            _session().claims[(kind, key)] = token

    def _write_fence(self, kind: str, key: tuple) -> int | None:
        """The token this operation claimed the row with (None: it saw no row, so there was nothing to claim)."""
        return _session().claims.get((kind, key))

    # ---- the cutover gate (C1) -----------------------------------------------------------------------------

    async def activate(self) -> None:
        """Record that this scope's Card pointers are row-authoritative (idempotent; at b-core startup)."""
        await self._fetchrow(
            f"""INSERT INTO {self.schema}.{TABLE_CARD_POINTER_AUTHORITY} (tenant, project) VALUES ($1, $2)
                ON CONFLICT DO NOTHING RETURNING tenant""", self.tenant, self.project)

    async def activation_recorded(self) -> bool:
        """Whether this scope was ever activated, WITHOUT creating anything: no authority table means never
        activated (a scope where P is off gets no DDL; Ops' N3)."""
        row = await self._fetchrow("SELECT to_regclass($1) IS NOT NULL AS present",
                                   f"{self.schema}.{TABLE_CARD_POINTER_AUTHORITY}")
        return bool(row and row["present"]) and await self.is_activated()

    async def is_activated(self) -> bool:
        row = await self._fetchrow(
            f"""SELECT 1 AS active FROM {self.schema}.{TABLE_CARD_POINTER_AUTHORITY}
                WHERE tenant=$1 AND project=$2""", self.tenant, self.project)
        return row is not None

    # ---- generic fenced rows -------------------------------------------------------------------------------

    def _observed(self, kind: str, key: tuple, *, required: bool) -> int | None:
        session = _session()
        if session is None:
            if required:
                raise CardStorageError("card_lock_not_held")
            return None
        if required and (kind, key) not in session.observed:
            raise CardStorageError("card_row_unobserved")
        return session.observed.get((kind, key))

    def _observe(self, kind: str, key: tuple, revision: int) -> None:
        session = _session()
        if session is not None:
            session.observed[(kind, key)] = revision

    async def read_pointer(self, *, subject_hash: str, access_id: str,
                           claim: bool = True) -> tuple[dict | None, int | None]:
        """(document, row_revision) or (None, None) when no row exists. Records the revision read. ``claim`` (the
        store passes it only for the holder of THIS Card's lock): the read CLAIMS the row with the operation's
        fence token in the same statement, unless a newer token holds it. A refused claim is an unclaimed read:
        the fence, document and revision stay as they are, and a later CAS of this operation refuses. Otherwise
        the read claims nothing."""
        session = _session()
        if session is None or not claim:
            row = await self._fetchrow(
                f"""SELECT document, row_revision FROM {self.schema}.{TABLE_CARD_POINTERS}
                    WHERE tenant=$1 AND project=$2 AND subject_hash=$3 AND access_id=$4""",
                self.tenant, self.project, subject_hash, access_id)
        else:
            token = await self._claim_token()
            row = await self._fetchrow(
                f"""UPDATE {self.schema}.{TABLE_CARD_POINTERS}
                    SET fence_token = CASE WHEN fence_token IS NULL OR fence_token <= $5 THEN $5 ELSE fence_token END
                    WHERE tenant=$1 AND project=$2 AND subject_hash=$3 AND access_id=$4
                    RETURNING document, row_revision, fence_token = $5 AS claimed""",
                self.tenant, self.project, subject_hash, access_id, token)
            if row is not None:
                self._claimed("pointer", (subject_hash, access_id), token if row["claimed"] else None)
        if row is None:
            self._observe("pointer", (subject_hash, access_id), 0)
            return None, None
        self._observe("pointer", (subject_hash, access_id), int(row["row_revision"]))
        return parse_canonical_json_bytes(bytes(row["document"])), int(row["row_revision"])

    async def read_owner_pointers(self, *, subject_hash: str) -> dict[str, dict]:
        """Every pointer row of one owner, by access id, in one query, for a listing outside any Card lock. It
        claims and records nothing, so no later CAS can rest on it."""
        async with self.pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT access_id, document FROM {self.schema}.{TABLE_CARD_POINTERS}
                    WHERE tenant=$1 AND project=$2 AND subject_hash=$3""",
                self.tenant, self.project, subject_hash)
        return {row["access_id"]: parse_canonical_json_bytes(bytes(row["document"])) for row in rows}

    async def read_owner_credentialless(self, *, subject_hash: str) -> dict[str, frozenset[str]]:
        """By access id, the stored versions of one owner's Cards that are known to carry no credential."""
        async with self.pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT access_id, credentialless_revisions FROM {self.schema}.{TABLE_CARD_POINTERS}
                    WHERE tenant=$1 AND project=$2 AND subject_hash=$3 AND cardinality(credentialless_revisions) > 0""",
                self.tenant, self.project, subject_hash)
        return {row["access_id"]: frozenset(row["credentialless_revisions"]) for row in rows}

    async def owner_pointers_not_looked_at(self, *, subject_hash: str) -> dict[str, dict]:
        """The pointers of one owner's Cards whose versions nobody has looked at yet (rows from before the column)."""
        async with self.pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT access_id, document FROM {self.schema}.{TABLE_CARD_POINTERS}
                    WHERE tenant=$1 AND project=$2 AND subject_hash=$3 AND credentialless_revisions IS NULL""",
                self.tenant, self.project, subject_hash)
        return {row["access_id"]: parse_canonical_json_bytes(bytes(row["document"])) for row in rows}

    async def fill_credentialless(self, *, subject_hash: str, access_id: str, document: dict,
                                  credentialless: list[str]) -> bool:
        """Fill the column of a row from before it. It touches no pointer, revision or fence, and only a row that
        still holds exactly this document, so it needs no Card lock."""
        row = await self._fetchrow(
            f"""UPDATE {self.schema}.{TABLE_CARD_POINTERS} SET credentialless_revisions=$6
                WHERE tenant=$1 AND project=$2 AND subject_hash=$3 AND access_id=$4 AND document=$5
                  AND credentialless_revisions IS NULL
                RETURNING row_revision""",
            self.tenant, self.project, subject_hash, access_id,
            _encode(document, limit=POINTER_DOCUMENT_MAX_BYTES), list(credentialless))
        return row is not None

    async def adopt_pointer(self, *, subject_hash: str, access_id: str, document: dict) -> tuple[dict, int]:
        """First touch under the Card lock: create the row from the file's document unless one exists."""
        self._observed("pointer", (subject_hash, access_id), required=True)  # only a lock holder adopts
        encoded = _encode(document, limit=POINTER_DOCUMENT_MAX_BYTES)
        await self._fetchrow(
            f"""INSERT INTO {self.schema}.{TABLE_CARD_POINTERS}
                (tenant, project, subject_hash, access_id, document, digest, row_revision, fence_token)
                VALUES ($1, $2, $3, $4, $5, $6, 1, $7) ON CONFLICT DO NOTHING RETURNING row_revision""",
            self.tenant, self.project, subject_hash, access_id, encoded, sha256_hex(encoded),
            await self._claim_token())
        found, revision = await self.read_pointer(subject_hash=subject_hash, access_id=access_id)
        if found is None or revision is None:
            raise CardStorageError("card_pointer_adoption_failed")
        return found, revision

    async def write_pointer(self, *, subject_hash: str, access_id: str, document: dict,
                            credentialless: list[str] | None = None) -> int:
        """CAS from the revision this operation read (0: no row yet). Zero rows: card_pointer_moved.
        ``credentialless``: of the versions the document names, those that carry no credential."""
        key = (subject_hash, access_id)
        expected = self._observed("pointer", key, required=True)
        encoded = _encode(document, limit=POINTER_DOCUMENT_MAX_BYTES)
        if expected == 0:
            row = await self._fetchrow(
                f"""INSERT INTO {self.schema}.{TABLE_CARD_POINTERS}
                    (tenant, project, subject_hash, access_id, document, digest, row_revision, fence_token,
                     credentialless_revisions)
                    VALUES ($1, $2, $3, $4, $5, $6, 1, $7, $8) ON CONFLICT DO NOTHING RETURNING row_revision""",
                self.tenant, self.project, subject_hash, access_id, encoded, sha256_hex(encoded),
                await self._claim_token(), credentialless)
            if row is not None:
                self._claimed("pointer", key, await self._claim_token())
        else:
            # The CAS names the revision this operation read AND the token it claimed the row with: a later
            # locked reader's claim (the successor) refuses this write even if no new revision was written yet.
            row = await self._fetchrow(
                f"""UPDATE {self.schema}.{TABLE_CARD_POINTERS}
                    SET document=$5, digest=$6, row_revision=row_revision+1, updated_at=clock_timestamp(),
                        credentialless_revisions=$9
                    WHERE tenant=$1 AND project=$2 AND subject_hash=$3 AND access_id=$4 AND row_revision=$7
                      AND fence_token=$8
                    RETURNING row_revision""",
                self.tenant, self.project, subject_hash, access_id, encoded, sha256_hex(encoded), expected,
                self._write_fence("pointer", key), credentialless)
        if row is None:
            raise CardStorageError("card_pointer_moved")
        self._observe("pointer", key, int(row["row_revision"]))
        return int(row["row_revision"])

    async def read_marker(self, txn: str, *, claim: bool = True) -> tuple[dict | None, int | None]:
        """As read_pointer; ``claim`` is passed for an operation inside any Card or txn section (every marker
        writer is: _may_write_markers)."""
        session = _session()
        if session is None or not claim:
            row = await self._fetchrow(
                f"""SELECT document, row_revision, incarnation FROM {self.schema}.{TABLE_CARD_VERSION_TXNS}
                    WHERE tenant=$1 AND project=$2 AND txn=$3""", self.tenant, self.project, txn)
        else:  # a locked read claims the row unless a newer token holds it (see read_pointer)
            token = await self._claim_token()
            row = await self._fetchrow(
                f"""UPDATE {self.schema}.{TABLE_CARD_VERSION_TXNS}
                    SET fence_token = CASE WHEN fence_token IS NULL OR fence_token <= $4 THEN $4 ELSE fence_token END
                    WHERE tenant=$1 AND project=$2 AND txn=$3
                    RETURNING document, row_revision, incarnation, fence_token = $4 AS claimed""",
                self.tenant, self.project, txn, token)
            if row is not None:
                self._claimed("marker", (txn,), token if row["claimed"] else None)
        if row is None:
            self._observe("marker", (txn,), (0, None))
            return None, None
        self._observe("marker", (txn,), (int(row["row_revision"]), str(row["incarnation"])))
        return parse_canonical_json_bytes(bytes(row["document"])), int(row["row_revision"])

    async def adopt_marker(self, txn: str, document: dict) -> tuple[dict, int]:
        """First touch of a marker written before the cutover: only an operation holding a Card lock adopts."""
        self._observed("marker", (txn,), required=True)
        encoded = _encode(document, limit=MARKER_DOCUMENT_MAX_BYTES)
        await self._fetchrow(
            f"""INSERT INTO {self.schema}.{TABLE_CARD_VERSION_TXNS} (tenant, project, txn, document, row_revision, fence_token)
                VALUES ($1, $2, $3, $4, 1, $5) ON CONFLICT DO NOTHING RETURNING row_revision""",
            self.tenant, self.project, txn, encoded, await self._claim_token())
        found, revision = await self.read_marker(txn)
        if found is None or revision is None:
            raise CardStorageError("card_version_marker_adoption_failed")
        return found, revision

    async def write_marker(self, txn: str, document: dict) -> int:
        """R1: INSERT when this operation saw no row, else CAS on the revision it read. Outside any lock only a
        create is possible (a ROLLBACK of a txn with no links holds no Card lock): INSERT ... ON CONFLICT DO
        NOTHING is itself the fence, so it never replaces a marker someone else wrote."""
        session = _session()
        expected, incarnation = (0, None) if session is None else self._observed("marker", (txn,), required=True)
        token = None if session is None else await self._claim_token()
        encoded = _encode(document, limit=MARKER_DOCUMENT_MAX_BYTES)
        if expected == 0:
            row = await self._fetchrow(
                f"""INSERT INTO {self.schema}.{TABLE_CARD_VERSION_TXNS} (tenant, project, txn, document, row_revision, fence_token)
                    VALUES ($1, $2, $3, $4, 1, $5) ON CONFLICT DO NOTHING RETURNING row_revision, incarnation""",
                self.tenant, self.project, txn, encoded, token)
            if row is not None and session is not None:
                self._claimed("marker", (txn,), token)
        else:
            # The CAS names the exact row this operation read (revision AND incarnation, Infra's ABA) and this
            # token this operation claimed it with (a successor's newer claim refuses it, Infra's post-owner-guard
            # HOLD; a stale operation's older claim never displaces the successor's, Ops' late-claim review).
            row = await self._fetchrow(
                f"""UPDATE {self.schema}.{TABLE_CARD_VERSION_TXNS}
                    SET document=$4, row_revision=row_revision+1, updated_at=clock_timestamp()
                    WHERE tenant=$1 AND project=$2 AND txn=$3 AND row_revision=$5 AND incarnation=$6
                      AND fence_token=$7
                    RETURNING row_revision, incarnation""",
                self.tenant, self.project, txn, encoded, expected, incarnation, self._write_fence("marker", (txn,)))
        if row is None:
            raise CardStorageError("card_version_marker_moved")
        self._observe("marker", (txn,), (int(row["row_revision"]), str(row["incarnation"])))
        return int(row["row_revision"])

    async def delete_marker(self, txn: str) -> None:
        """R1: the marker's removal is a CAS too; a stale deleter never removes a newer state."""
        expected, incarnation = self._observed("marker", (txn,), required=True)
        if expected == 0:
            return  # this operation saw it absent
        row = await self._fetchrow(
            f"""DELETE FROM {self.schema}.{TABLE_CARD_VERSION_TXNS}
                WHERE tenant=$1 AND project=$2 AND txn=$3 AND row_revision=$4 AND incarnation=$5
                  AND fence_token=$6
                RETURNING txn""",
            self.tenant, self.project, txn, expected, incarnation, self._write_fence("marker", (txn,)))
        if row is None:
            raise CardStorageError("card_version_marker_moved")
        self._observe("marker", (txn,), (0, None))


__all__ = ["ABSENT_POINTER", "MARKER_DOCUMENT_MAX_BYTES", "POINTER_DOCUMENT_MAX_BYTES", "PostgresCardRows",
           "SEQUENCE_CARD_ROW_FENCE",
           "TABLE_CARD_POINTERS", "TABLE_CARD_POINTER_AUTHORITY", "TABLE_CARD_VERSION_TXNS", "card_pointer_schema_sql"]
