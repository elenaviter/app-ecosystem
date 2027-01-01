# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A connector upload uses its approval and each phase only once."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any, Mapping

from connection_hub.hub.authenticator_store import schema_for_scope

from .project_account_use import ProjectAccountRefused

FIRST = "first_allowed"
BYTES = "bytes_allowed"
COPY = "copy_claimed"
LAST = "last_allowed"
SENT = "sent"
FAILED = "failed"
UNKNOWN = "unknown"
_TERMINAL = (SENT, FAILED, UNKNOWN)
_NEXT = {FIRST: (BYTES, FAILED, UNKNOWN), BYTES: (COPY, FAILED), COPY: (LAST, SENT, FAILED, UNKNOWN), LAST: _TERMINAL}
_FIELDS = ("id, project_ref, loan_id, lender_subject, access_id, client_id, last_tool, binding, staged_ref, phase, receipt, until, "
           "site AS host, address_sha256, outcome, mode, waiting_id, dropped, sha256, size")


def _slot_scope(loan: Mapping[str, Any], id: str | None) -> str:
    # The existing slot ID stores the scope. IDs made before scoping cannot match this format.
    return json.dumps([id, loan["project_ref"], loan["connector_id"], loan["incarnation"]], separators=(",", ":"))


class PostgresUploadActs:
    """Stores the binding and reports, without the provider address, ID, or sign-in."""

    def __init__(self, *, pool: Any, tenant: str, project: str, application: str) -> None:
        self._pool, self._application = pool, application
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_upload_act"
        self._slots = f"{self._schema}.connection_hub_project_upload_slot"
        self._loans = f"{self._schema}.connection_hub_project_server_loan"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    application TEXT NOT NULL, id TEXT NOT NULL, project_ref TEXT NOT NULL, loan_id TEXT NOT NULL,
                    lender_subject TEXT NOT NULL, access_id TEXT NOT NULL, client_id TEXT NOT NULL,
                    binding TEXT NOT NULL, staged_ref TEXT NOT NULL, phase TEXT NOT NULL, receipt TEXT NOT NULL,
                    until TIMESTAMPTZ NOT NULL, site TEXT NOT NULL DEFAULT '', address_sha256 TEXT NOT NULL DEFAULT '',
                    outcome TEXT NOT NULL DEFAULT '', way TEXT NOT NULL DEFAULT 'address',
                    reference_from TEXT NOT NULL DEFAULT 'first_answer', reference_name TEXT NOT NULL DEFAULT '',
                    last_tool TEXT NOT NULL DEFAULT '', sha256 TEXT NOT NULL DEFAULT '', size BIGINT NOT NULL DEFAULT 0,
                    header_names JSONB NOT NULL DEFAULT '[]'::jsonb, form_names JSONB NOT NULL DEFAULT '[]'::jsonb,
                    mode TEXT NOT NULL, waiting_id TEXT NOT NULL DEFAULT '', copy_key TEXT NOT NULL,
                    dropped BOOLEAN NOT NULL DEFAULT FALSE, changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (application, access_id, id)
                )
            """)
            await connection.execute(f"""CREATE INDEX IF NOT EXISTS connection_hub_upload_file_expiry
                              ON {self._table} (application, until) WHERE NOT dropped""")

            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._slots} (
                    application TEXT NOT NULL, staged_ref TEXT NOT NULL, lender_subject TEXT NOT NULL,
                    access_id TEXT NOT NULL, client_id TEXT NOT NULL, loan_id TEXT NOT NULL, id TEXT NOT NULL,
                    filled BOOLEAN NOT NULL DEFAULT FALSE, until TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (application, staged_ref)
                )
            """)

    async def prune(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute(f"""
                DELETE FROM {self._slots} WHERE (application, staged_ref) IN (
                    SELECT application, staged_ref FROM {self._slots}
                    WHERE application=$1 AND until<=NOW() ORDER BY until LIMIT 50
                )
            """, self._application)
            await connection.execute(f"""
                DELETE FROM {self._table} WHERE (application, access_id, id) IN (
                    SELECT application, access_id, id FROM {self._table}
                    WHERE application=$1 AND dropped AND changed_at<NOW()-INTERVAL '24 hours'
                    ORDER BY changed_at LIMIT 50
                )
            """, self._application)

    async def slot(self, *, id: str | None, staged_ref: str, loan: Mapping[str, Any], access_id: str, client_id: str) -> None:
        scope = _slot_scope(loan, id)
        # Native places are filled by the provider. They cannot be claimed at the Hub's byte endpoint.
        async with self._pool.acquire() as connection, connection.transaction():
            await self._current_loan(connection, loan)
            created = await connection.fetchval(f"""
                INSERT INTO {self._slots} (application, staged_ref, lender_subject, access_id, client_id, loan_id, id, filled, until)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,NOW()+INTERVAL '24 hours')
                ON CONFLICT DO NOTHING RETURNING staged_ref
                """, self._application, staged_ref, loan["lender_subject"], access_id, client_id, loan["loan_id"], scope, id is None)
            if created is None:
                raise ProjectAccountRefused("waiting_call_file_gone")

    async def place(self, *, id: str, loan: Mapping[str, Any], access_id: str, client_id: str) -> dict[str, Any] | None:
        """The newest place this agent has under this name in this loan, and whether something came to it."""
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(f"""
                SELECT staged_ref, filled FROM {self._slots}
                WHERE application=$1 AND lender_subject=$2 AND access_id=$3 AND client_id=$4 AND loan_id=$5 AND id=$6 AND until>NOW()
                ORDER BY until DESC, staged_ref LIMIT 1
                """, self._application, loan["lender_subject"], access_id, client_id, loan["loan_id"], _slot_scope(loan, id))
        return dict(row) if row is not None else None

    async def copies(self, *, access_id: str) -> int:
        """How many places for a copy of a file beside a call this agent got in the last day; each of them stands here that long."""
        async with self._pool.acquire() as connection:
            return await connection.fetchval(f"""SELECT COUNT(*) FROM {self._slots}
                WHERE application=$1 AND access_id=$2 AND starts_with(id, '["beside:') AND until>NOW()""", self._application, access_id)

    async def claim_slot(self, *, lender_subject: str, staged_ref: str) -> bool:
        async with self._pool.acquire() as connection:
            return await connection.fetchval(f"""
                UPDATE {self._slots} SET filled=TRUE WHERE application=$1 AND staged_ref=$2 AND lender_subject=$3
                    AND NOT filled AND until>NOW() RETURNING staged_ref
                """, self._application, staged_ref, lender_subject) is not None

    async def owns_copy(self, *, id: str, staged_ref: str, loan: Mapping[str, Any], access_id: str, client_id: str) -> bool:
        return await self.owns_places(refs=(staged_ref,), loan=loan, access_id=access_id, client_id=client_id, id=id)

    async def owns_places(self, *, refs: Sequence[str], loan: Mapping[str, Any], access_id: str, client_id: str,
                          id: str | None = None, keep: bool = False) -> bool:
        refs = list(dict.fromkeys(refs))
        where = f"""slot.application=$1 AND slot.staged_ref=ANY($2::text[]) AND slot.lender_subject=$3
                    AND slot.access_id=$4 AND slot.client_id=$5 AND slot.loan_id=$6 AND slot.id=$7
                    AND slot.filled AND slot.until>NOW() AND EXISTS (
                        SELECT 1 FROM {self._loans} loan
                        WHERE loan.loan_id=slot.loan_id AND loan.lender_subject=slot.lender_subject
                            AND loan.project_ref=$8 AND loan.connector_id=$9 AND loan.incarnation=$10
                            AND loan.ended_at IS NULL
                    )"""
        if keep:
            query = f"""WITH kept AS (
                UPDATE {self._slots} slot SET until=NOW()+INTERVAL '24 hours'
                WHERE {where} RETURNING 1
            ) SELECT COUNT(*) FROM kept"""
        else:
            query = f"SELECT COUNT(*) FROM {self._slots} slot WHERE {where}"
        async with self._pool.acquire() as connection:
            count = await connection.fetchval(query, self._application, refs, loan["lender_subject"], access_id, client_id,
                                              loan["loan_id"], _slot_scope(loan, id), loan["project_ref"], loan["connector_id"],
                                              loan["incarnation"])
        return count == len(refs)

    async def _current_loan(self, connection: Any, loan: Mapping[str, Any]) -> None:
        # Keep the approval current until the phase transition is committed.
        row = await connection.fetchval(f"""SELECT 1 FROM {self._loans}
            WHERE loan_id=$1 AND project_ref=$2 AND lender_subject=$3 AND incarnation=$4 AND revision=$5 AND ended_at IS NULL
            FOR SHARE""", loan["loan_id"], loan["project_ref"], loan["lender_subject"], loan["incarnation"], loan["revision"])
        if row is None:
            raise ProjectAccountRefused("project_upload_permission_changed")

    async def begin(self, *, id: str, loan: Mapping[str, Any], access_id: str, client_id: str, binding: str,
                    staged_ref: str, receipt: str, until: datetime, mode: str, waiting_id: str, copy_key: str,
                    reference_name: str, last_tool: str, sha256: str, size: int,
                    consume_approval: Callable[[Any], Awaitable[Any]] | None = None) -> bool:
        """Records the first permit before it leaves. A retry never gets a second first permit."""
        async with self._pool.acquire() as connection, connection.transaction():
            created = await connection.fetchval(f"""
                INSERT INTO {self._table} (application, id, project_ref, loan_id, lender_subject, access_id, client_id,
                                           binding, staged_ref, phase, receipt, until, mode, waiting_id, copy_key, reference_name, last_tool, sha256, size)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,'{FIRST}',$10,$11,$12,$13,$14,$15,$16,$17,$18)
                ON CONFLICT DO NOTHING RETURNING id
            """, self._application, id, loan["project_ref"], loan["loan_id"], loan["lender_subject"], access_id, client_id,
                binding, staged_ref, receipt, until, mode, waiting_id, copy_key, reference_name, last_tool, sha256, size) is not None
            if created:
                if consume_approval is not None and not await consume_approval(connection):
                    raise ProjectAccountRefused("project_waiting_call_over")
                await self._current_loan(connection, loan)
            return created

    async def read(self, *, id: str, access_id: str, client_id: str) -> dict[str, Any] | None:
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(f"""SELECT {_FIELDS} FROM {self._table}
                WHERE application=$1 AND id=$2 AND access_id=$3 AND client_id=$4 AND until>NOW()
                """, self._application, id, access_id, client_id)
        return dict(row) if row is not None else None

    async def advance(self, *, id: str, access_id: str, client_id: str, binding: str, phase: str, receipt: str,
                      next_phase: str, next_receipt: str, host: str = "", outcome: str = "", copy_key: str = "", waiting_id: str = "",
                      address_sha256: str = "", consume_approval: Callable[[Any], Awaitable[Any]] | None = None,
                      loan: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        """Verifies the previous capability, then consumes it while moving to the next phase."""
        if next_phase not in _NEXT.get(phase, ()):
            raise ValueError("upload_phase_invalid")
        async with self._pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(f"""
                UPDATE {self._table}
                SET phase=$8, receipt=$9, site=COALESCE(NULLIF($10,''),site), outcome=$11,
                    address_sha256=COALESCE(NULLIF($14,''),address_sha256),
                    copy_key=CASE WHEN $8=ANY($15::text[]) THEN '' ELSE COALESCE(NULLIF($12,''),copy_key) END,
                    waiting_id=COALESCE(NULLIF($13,''),waiting_id), changed_at=NOW()
                WHERE application=$1 AND id=$2 AND access_id=$3 AND client_id=$4 AND binding=$5
                      AND phase=$6 AND receipt=$7 AND until>NOW()
                      AND (site='' OR $10='' OR site=$10)
                      AND (address_sha256='' OR $14='' OR address_sha256=$14)
                RETURNING {_FIELDS}
                """, self._application, id, access_id, client_id, binding, phase, receipt, next_phase, next_receipt, host, outcome, copy_key, waiting_id, address_sha256, _TERMINAL)
            if row is not None:
                if consume_approval is not None and not await consume_approval(connection):
                    raise ProjectAccountRefused("project_waiting_call_over")
                if loan is not None:
                    await self._current_loan(connection, loan)
        return dict(row) if row is not None else None

    async def pending_copy(self, *, lender_subject: str, staged_ref: str, copy_key: str) -> dict[str, Any] | None:
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(f"""SELECT {_FIELDS} FROM {self._table}
                WHERE application=$1 AND lender_subject=$2 AND staged_ref=$3 AND copy_key=$4
                  AND until>NOW() AND phase='{BYTES}'""", self._application, lender_subject, staged_ref, copy_key)
        return dict(row) if row is not None else None

    async def claim_copy(self, *, lender_subject: str, staged_ref: str, copy_key: str, loan: Mapping[str, Any]) -> bool:
        """The signed hosting link can fetch the checked copy only once."""
        async with self._pool.acquire() as connection, connection.transaction():
            claimed = await connection.fetchval(f"""
                UPDATE {self._table} SET phase='{COPY}', changed_at=NOW()
                WHERE application=$1 AND lender_subject=$2 AND staged_ref=$3 AND copy_key=$4 AND until>NOW()
                      AND phase='{BYTES}'
                RETURNING id
                """, self._application, lender_subject, staged_ref, copy_key) is not None
            if claimed:
                await self._current_loan(connection, loan)
            return claimed

    async def due(self) -> list[dict[str, Any]]:
        """Return file references due for cleanup. The same ref can safely be deleted by two workers."""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(f"""
                SELECT id, access_id, lender_subject, staged_ref FROM {self._table}
                WHERE application=$1 AND NOT dropped AND (until<=NOW() OR phase=ANY($2::text[]))
                ORDER BY until LIMIT 50
                """, self._application, _TERMINAL)
        return [dict(row) for row in rows]

    async def dropped(self, *, id: str, access_id: str) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(f"""UPDATE {self._table} SET dropped=TRUE
                WHERE application=$1 AND id=$2 AND access_id=$3 AND (until<=NOW() OR phase=ANY($4::text[]))
                """, self._application, id, access_id, (COPY, *_TERMINAL))
