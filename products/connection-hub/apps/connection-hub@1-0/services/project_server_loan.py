# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One person's outside MCP server that a project may use: the record of it.

It is kept apart from the accounts a project may use (``project_account_loan``) and follows the same rules: the server
stays its person's own, a record that ended never opens again, and what counts now is never more than its lender said
yes to. A right here is one tool in the version the lender saw: its name with the fingerprint of its name, description
and both schemas. ``incarnation`` is the address with the sign-in the lender had at their yes.

This module keeps records. Who may open, change or end one is decided by its caller, and nothing here calls a server.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope

from .project_account_loan import END_ACCOUNT, END_REASONS, ProjectAccountLoanError

MAX_TOOLS = 60
MAX_SERVERS = 8   # each one is asked for its tools whenever an agent of the project lists its own
_DIGEST = re.compile(r"[0-9a-f]{64}")
_COLUMNS = ("loan_id", "application", "project_ref", "lender_subject", "connector_id", "incarnation", "lender_term",
            "tools_allowed", "tools", "revision", "opened_at", "changed_at", "changed_by", "ended_at", "ended_by",
            "end_reason", "sign_in_refused_at")


def incarnation_of(connector: Any) -> str:
    """The server with the sign-in it has now. Another address or a new sign-in is another one."""
    return hashlib.sha256(json.dumps([connector.connector_id, connector.endpoint, connector.credential_mode,
                                      connector.credential_ref]).encode()).hexdigest()


def checked_tools(value: Any) -> dict[str, str]:
    """``{name: fingerprint}`` as the server names its tools; none at all is the level Off.

    A name that can't be shown exactly as it is called is refused: a person would allow something else than they read.
    """
    if not isinstance(value, Mapping) or len(value) > MAX_TOOLS or any(
            not isinstance(name, str) or not name.strip() or len(name) > 128 or not name.isprintable() or "`" in name
            or not isinstance(digest, str) or not _DIGEST.fullmatch(digest) for name, digest in value.items()):
        raise ProjectAccountLoanError("project_server_tools_invalid")
    return {name: value[name] for name in sorted(value)}


def _text(value: Any, reason: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 512 or not value.isprintable():
        raise ProjectAccountLoanError(reason)
    return value


class PostgresProjectServerLoans:
    """The records of one application's projects. At most one is open for a project and a server of a lender."""

    def __init__(self, *, pool: Any, tenant: str, project: str, application: str) -> None:
        self._pool = pool
        self._application = _text(application, "application_invalid")
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_server_loan"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    loan_id TEXT PRIMARY KEY, application TEXT NOT NULL, project_ref TEXT NOT NULL, lender_subject TEXT NOT NULL,
                    connector_id TEXT NOT NULL, incarnation TEXT NOT NULL, lender_term TEXT NOT NULL,
                    tools_allowed JSONB NOT NULL, tools JSONB NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                    opened_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    changed_by TEXT NOT NULL, ended_at TIMESTAMPTZ, ended_by TEXT, end_reason TEXT
                )
            """)
            await connection.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS sign_in_refused_at TIMESTAMPTZ")
            await connection.execute(f"""
                CREATE UNIQUE INDEX IF NOT EXISTS connection_hub_project_server_loan_open ON {self._table}
                    (application, project_ref, lender_subject, connector_id) WHERE ended_at IS NULL""")
            await connection.execute(f"""
                CREATE INDEX IF NOT EXISTS connection_hub_project_server_loan_lender ON {self._table}
                    (lender_subject, connector_id) WHERE ended_at IS NULL""")

    async def allow(self, *, project_ref: str, lender_subject: str, connector_id: str, incarnation: str,
                    lender_term: str, tools: Any, expected_revision: int = 0) -> dict[str, Any]:
        """The lender's own yes: opens the record, or sets the open one.

        ``expected_revision`` is the revision the lender saw, 0 when none was open. The yes replaces what they allowed
        before: exactly what it names is allowed, and counts now.
        """
        wanted = checked_tools(tools)
        if not wanted:
            raise ProjectAccountLoanError("project_server_tools_required")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ProjectAccountLoanError("project_account_revision_invalid")
        key = (_text(project_ref, "project_ref_invalid"), _text(lender_subject, "lender_invalid"),
               _text(connector_id, "project_server_invalid"))
        _text(incarnation, "project_server_invalid"), _text(lender_term, "lender_term_required")
        async with self._pool.acquire() as connection, connection.transaction():
            # one lock for the project: two servers allowed at once are counted one after the other
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                     json.dumps([self._table, self._application, project_ref]))
            row = await connection.fetchrow(
                f"""SELECT * FROM {self._table} WHERE project_ref=$1 AND lender_subject=$2 AND connector_id=$3
                        AND application=$4 AND ended_at IS NULL FOR UPDATE""", *key, self._application)
            if expected_revision != (row["revision"] if row else 0):
                raise ProjectAccountLoanError("project_account_revision_conflict")
            if row is None:
                held = await connection.fetchval(
                    f"SELECT COUNT(*) FROM {self._table} WHERE application=$1 AND project_ref=$2 AND ended_at IS NULL",
                    self._application, project_ref)
                if held >= MAX_SERVERS:
                    raise ProjectAccountLoanError("project_server_limit_reached")
                return _view(await connection.fetchrow(
                    f"""INSERT INTO {self._table} (loan_id, project_ref, lender_subject, connector_id, incarnation,
                               tools_allowed, tools, changed_by, application, lender_term)
                        VALUES ($1,$2,$3,$4,$5,($6::text)::jsonb,($6::text)::jsonb,$3,$7,$8) RETURNING *""",
                    uuid.uuid4().hex, *key, incarnation, json.dumps(wanted), self._application, lender_term))
            return _view(await connection.fetchrow(
                f"""UPDATE {self._table} SET incarnation=$2, tools_allowed=($3::text)::jsonb, tools=($3::text)::jsonb,
                           revision=revision+1, changed_at=NOW(), changed_by=$4, lender_term=$5, sign_in_refused_at=NULL
                    WHERE loan_id=$1 RETURNING *""",
                row["loan_id"], incarnation, json.dumps(wanted), key[1], lender_term))

    async def set_tools(self, *, project_ref: str, loan_id: str, tools: Any, changed_by: str,
                        expected_revision: int) -> dict[str, Any]:
        """Set what counts now, within what the lender allowed. More than that needs the lender's own yes.

        The lender's own change is also the new limit, so nobody else brings back what they took out. It is written
        even when it changes nothing now: somebody else may have lowered it before them.
        """
        wanted = checked_tools(tools)
        _text(changed_by, "changed_by_invalid")
        async with self._pool.acquire() as connection, connection.transaction():
            row = await self._row(connection, project_ref, loan_id, "FOR UPDATE")
            if row is None:
                raise ProjectAccountLoanError("project_account_loan_not_found")
            if row["ended_at"] is not None:
                raise ProjectAccountLoanError("project_account_loan_ended")
            if row["revision"] != expected_revision:
                raise ProjectAccountLoanError("project_account_revision_conflict")
            if not wanted.items() <= _tools(row["tools_allowed"]).items():
                raise ProjectAccountLoanError("lender_must_allow")
            allowed = wanted if changed_by == row["lender_subject"] else _tools(row["tools_allowed"])
            return _view(await connection.fetchrow(
                f"""UPDATE {self._table} SET tools=($2::text)::jsonb, tools_allowed=($3::text)::jsonb,
                           revision=revision+1, changed_at=NOW(), changed_by=$4
                    WHERE loan_id=$1 RETURNING *""", loan_id, json.dumps(wanted), json.dumps(allowed), changed_by))

    async def end(self, *, project_ref: str, loan_id: str, ended_by: str, reason: str) -> dict[str, Any]:
        """End one record. Ended already: the first end stays as it is."""
        if reason not in END_REASONS:
            raise ProjectAccountLoanError("project_account_end_reason_invalid")
        _text(ended_by, "ended_by_invalid")
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute(
                f"""UPDATE {self._table} SET ended_at=NOW(), ended_by=$3, end_reason=$4, revision=revision+1
                    WHERE project_ref=$1 AND loan_id=$2 AND application=$5 AND ended_at IS NULL""",
                project_ref, loan_id, ended_by, reason, self._application)
            row = await self._row(connection, project_ref, loan_id)
        if row is None:
            raise ProjectAccountLoanError("project_account_loan_not_found")
        return _view(row)

    async def sign_in_refused(self, *, loan_id: str, incarnation: str, refused: bool) -> None:
        """Whether the server took the lender's sign-in when it was last asked. Not a change of the record: no new revision."""
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""UPDATE {self._table} SET sign_in_refused_at=CASE WHEN $3 THEN NOW() END
                    WHERE loan_id=$1 AND incarnation=$2 AND application=$4 AND ended_at IS NULL
                      AND (sign_in_refused_at IS NOT NULL) <> $3""", loan_id, incarnation, refused, self._application)

    async def end_server(self, *, lender_subject: str, connector_id: str, ended_by: str) -> int:
        """Its owner removes the server or signs in to it anew: its records end in every project of every application."""
        async with self._pool.acquire() as connection:
            return len(await connection.fetch(
                f"""UPDATE {self._table} SET ended_at=NOW(), ended_by=$3, end_reason=$4, revision=revision+1
                    WHERE lender_subject=$1 AND connector_id=$2 AND ended_at IS NULL RETURNING loan_id""",
                lender_subject, connector_id, _text(ended_by, "ended_by_invalid"), END_ACCOUNT))

    async def read(self, *, project_ref: str, loan_id: str) -> dict[str, Any] | None:
        """One record of exactly this project, open or ended. Another project's is not found."""
        async with self._pool.acquire() as connection:
            row = await self._row(connection, project_ref, loan_id)
        return _view(row) if row is not None else None

    async def open_in_project(self, project_ref: str) -> list[dict[str, Any]]:
        return await self._open("application=$1 AND project_ref=$2", self._application, project_ref)

    async def open_of_lender(self, lender_subject: str) -> list[dict[str, Any]]:
        """Every project that may use a server of this person, for their own list."""
        return await self._open("lender_subject=$1", lender_subject)

    async def _open(self, where: str, *values: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"SELECT * FROM {self._table} WHERE {where} AND ended_at IS NULL ORDER BY opened_at, loan_id", *values)
        return [_view(row) for row in rows]

    async def _row(self, connection: Any, project_ref: str, loan_id: str, lock: str = "") -> Any:
        return await connection.fetchrow(
            f"SELECT * FROM {self._table} WHERE project_ref=$1 AND loan_id=$2 AND application=$3 {lock}",
            project_ref, loan_id, self._application)


def _tools(value: Any) -> dict[str, str]:
    return dict(json.loads(value) if isinstance(value, str) else value)


def _view(row: Mapping[str, Any]) -> dict[str, Any]:
    view = {name: row[name] for name in _COLUMNS}
    view["tools_allowed"], view["tools"] = _tools(row["tools_allowed"]), _tools(row["tools"])
    return view


__all__ = ["MAX_SERVERS", "MAX_TOOLS", "PostgresProjectServerLoans", "checked_tools", "incarnation_of"]
