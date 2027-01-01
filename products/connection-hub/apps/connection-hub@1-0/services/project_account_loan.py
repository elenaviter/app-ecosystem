# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One person's connected account that a project may use: the record of it.

The account stays its person's own. A record names the application and its project, the lender, the account with its
present connection, and two sets of rights: ``rights_allowed`` is the lender's latest word, whether a yes or a level they
set themselves; ``rights`` is what counts now and is never more, so what a lender took back no other admin gives again. ``lender_term`` is the application's mark of the lender's role at their yes: another
mark later means the role was written in between. It holds no key and no address. A record that ended never opens again; the same
account chosen once more gets a new record.

This module keeps records. Who may open, change or end one is decided by its caller, and nothing here opens an account.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope

# In a call the record stands where an account id stands. No connected account has an id of this form, so a version that
# doesn't know these records finds no such account and refuses.
CALL_PREFIX = "pa_"
_LOAN_ID = re.compile(r"[0-9a-f]{32}")
_RIGHT = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}(?::[a-z0-9][a-z0-9_.-]{0,63}){1,3}")
_MAX_RIGHTS = 64
_MAX_TEXT = 512

END_LENDER = "ended_by_lender"
END_ADMIN = "ended_by_admin"
END_ACCOUNT = "account_disconnected"
END_ROLE = "lender_no_longer_admin"
END_PROJECT = "project_deleted"
END_OVER = "service_took_over"   # the project uses this through one of its services now (``old_yeses``)
END_REASONS = frozenset({END_LENDER, END_ADMIN, END_ACCOUNT, END_ROLE, END_PROJECT, END_OVER})

_COLUMNS = ("loan_id", "application", "project_ref", "lender_subject", "provider_id", "account_id", "incarnation",
            "lender_term", "rights_allowed", "rights", "revision", "opened_at", "changed_at", "changed_by", "ended_at",
            "ended_by", "end_reason")


class ProjectAccountLoanError(ValueError):
    """The change is not possible; the reason is the message."""


def call_name(loan_id: str) -> str:
    """How a call names the account of this record."""
    return f"{CALL_PREFIX}{loan_id}"


def loan_id_of(account_id: Any) -> str:
    """The record a call names, or "" when it names an ordinary account."""
    text = str(account_id or "")
    if not text.startswith(CALL_PREFIX):
        return ""
    loan_id = text[len(CALL_PREFIX):]
    if not _LOAN_ID.fullmatch(loan_id):
        raise ProjectAccountLoanError("project_account_loan_invalid")
    return loan_id


def normalized_rights(value: Any, *, most: int | None = _MAX_RIGHTS) -> tuple[str, ...]:
    """The rights as the catalog names them, sorted, each once. An empty list is the level Off.

    ``most`` is ``None`` only where whoever asks has checked how many there are."""
    if not isinstance(value, (list, tuple)) or (most is not None and len(value) > most) or any(
            not isinstance(right, str) or not _RIGHT.fullmatch(right) for right in value):
        raise ProjectAccountLoanError("project_account_rights_invalid")
    return tuple(sorted(set(value)))


def _text(value: Any, reason: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > _MAX_TEXT \
            or not value.isprintable():
        raise ProjectAccountLoanError(reason)
    return value


def checked_purpose(value: Any) -> str:
    """A person's optional one-line description of a loan."""
    if not isinstance(value, str) or len(value) > 200 or (value and not value.isprintable()):
        raise ProjectAccountLoanError("project_service_purpose_invalid")
    return value.strip()


def _checked_yes(*, project_ref: str, lender_subject: str, provider_id: str, account_id: str, incarnation: str,
                 lender_term: str, rights: Any, expected_revision: int = 0) -> dict[str, Any]:
    wanted = normalized_rights(rights)
    if not wanted:
        raise ProjectAccountLoanError("project_account_rights_required")
    if type(expected_revision) is not int or expected_revision < 0:
        raise ProjectAccountLoanError("project_account_revision_invalid")
    return {"key": (_text(project_ref, "project_ref_invalid"), _text(lender_subject, "lender_invalid"),
                    _text(provider_id, "provider_invalid"), _text(account_id, "account_invalid")),
            "incarnation": _text(incarnation, "account_connection_required"),
            "lender_term": _text(lender_term, "lender_term_required"), "wanted": wanted,
            "expected_revision": expected_revision}


class PostgresProjectAccountLoans:
    """The records of one application's projects. At most one is open for a project and an account of a lender."""

    def __init__(self, *, pool: Any, tenant: str, project: str, application: str) -> None:
        self._pool = pool
        self._application = _text(application, "application_invalid")
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_account_loan"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    loan_id TEXT PRIMARY KEY, application TEXT NOT NULL, project_ref TEXT NOT NULL, lender_subject TEXT NOT NULL,
                    provider_id TEXT NOT NULL, account_id TEXT NOT NULL, incarnation TEXT NOT NULL,
                    lender_term TEXT NOT NULL,
                    rights_allowed JSONB NOT NULL, rights JSONB NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                    opened_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    changed_by TEXT NOT NULL, ended_at TIMESTAMPTZ, ended_by TEXT, end_reason TEXT
                )
            """)
            await connection.execute(f"""
                CREATE UNIQUE INDEX IF NOT EXISTS connection_hub_project_account_loan_open ON {self._table}
                    (application, project_ref, lender_subject, provider_id, account_id) WHERE ended_at IS NULL""")
            await connection.execute(f"""
                CREATE INDEX IF NOT EXISTS connection_hub_project_account_loan_lender ON {self._table}
                    (lender_subject, provider_id, account_id) WHERE ended_at IS NULL""")

    async def allow(self, **yes: Any) -> dict[str, Any]:
        """The lender's own yes to one account; see ``allow_all``."""
        return (await self.allow_all([yes]))[0]

    async def allow_all(self, answers: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """The lender's own yes to several accounts at once: all are saved or none.

        Each opens its record or sets the open one. ``expected_revision`` is the revision the lender saw, 0 when none was
        open. Allowed is exactly what this yes names: an earlier yes, perhaps of another term, brings nothing back.
        """
        rows = sorted((_checked_yes(**yes) for yes in answers), key=lambda row: row["key"])   # one order for the locks
        async with self._pool.acquire() as connection, connection.transaction():
            return [_view(await self._allow(connection, **row)) for row in rows]

    async def _allow(self, connection: Any, *, key: tuple[str, ...], incarnation: str, lender_term: str,
                     wanted: tuple[str, ...], expected_revision: int) -> Any:
        await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                 json.dumps([self._table, self._application, *key], separators=(",", ":")))
        row = await connection.fetchrow(
            f"""SELECT * FROM {self._table} WHERE project_ref=$1 AND lender_subject=$2 AND provider_id=$3
                    AND account_id=$4 AND application=$5 AND ended_at IS NULL FOR UPDATE""", *key, self._application)
        if expected_revision != (row["revision"] if row else 0):
            raise ProjectAccountLoanError("project_account_revision_conflict")
        if row is None:
            return await connection.fetchrow(
                f"""INSERT INTO {self._table} (loan_id, project_ref, lender_subject, provider_id, account_id,
                           incarnation, rights_allowed, rights, changed_by, application, lender_term)
                    VALUES ($1,$2,$3,$4,$5,$6,($7::text)::jsonb,($7::text)::jsonb,$3,$8,$9) RETURNING *""",
                uuid.uuid4().hex, *key, incarnation, json.dumps(wanted), self._application, lender_term)
        return await connection.fetchrow(
            f"""UPDATE {self._table} SET incarnation=$2, rights_allowed=($3::text)::jsonb, rights=($3::text)::jsonb,
                       revision=revision+1, changed_at=NOW(), changed_by=$4, lender_term=$5
                WHERE loan_id=$1 RETURNING *""", row["loan_id"], incarnation, json.dumps(wanted), key[1], lender_term)

    async def set_rights(self, *, project_ref: str, loan_id: str, rights: Any, changed_by: str,
                         expected_revision: int, revoke_except: frozenset[str] | None = None) -> dict[str, Any]:
        """Set what counts now, within what the lender allowed. More than that needs the lender's own yes.

        Set by the lender it is also the new limit, even when nothing else changes: another admin may have lowered first."""
        wanted = normalized_rights(rights)
        _text(changed_by, "changed_by_invalid")
        async with self._pool.acquire() as connection, connection.transaction():
            row = await self._open_row(connection, project_ref, loan_id)
            if row["revision"] != expected_revision:
                raise ProjectAccountLoanError("project_account_revision_conflict")
            if not set(wanted) <= set(_rights(row["rights_allowed"])):
                raise ProjectAccountLoanError("lender_must_allow")
            allowed = wanted if changed_by == row["lender_subject"] else _rights(row["rights_allowed"])
            if revoke_except is not None:
                allowed = tuple(right for right in allowed if right in revoke_except)
                wanted = tuple(right for right in wanted if right in revoke_except)
            if (wanted, allowed) == (_rights(row["rights"]), _rights(row["rights_allowed"])):
                return _view(row)
            saved = await connection.fetchrow(
                f"""UPDATE {self._table} SET rights=($2::text)::jsonb, rights_allowed=($4::text)::jsonb,
                           revision=revision+1, changed_at=NOW(), changed_by=$3 WHERE loan_id=$1 RETURNING *""",
                loan_id, json.dumps(wanted), changed_by, json.dumps(allowed))
        return _view(saved)

    async def taken_over(self, *, project_ref: str, loan_id: str, right: str, changed_by: str,
                         expected_revision: int | None = None) -> dict[str, Any]:
        """A service of the project took this right over: nobody can set it back here. The last one ends the record.

        With ``expected_revision`` only as the record was read: what somebody changed meanwhile is a refusal."""
        async with self._pool.acquire() as connection, connection.transaction():
            row = await self._row(connection, project_ref, loan_id, "FOR UPDATE")
            if row is None:
                raise ProjectAccountLoanError("project_account_loan_not_found")
            if expected_revision is not None and row["revision"] != expected_revision:
                raise ProjectAccountLoanError("project_account_revision_conflict")
            allowed, rights = (tuple(one for one in _rights(row[name]) if one != right) for name in ("rights_allowed", "rights"))
            if row["ended_at"] is not None or allowed == _rights(row["rights_allowed"]):
                return _view(row)
            return _view(await connection.fetchrow(
                f"""UPDATE {self._table} SET rights=($2::text)::jsonb, rights_allowed=($3::text)::jsonb, revision=revision+1,
                           changed_at=NOW(), changed_by=$4,
                           ended_at=CASE WHEN $5 THEN NOW() END, ended_by=CASE WHEN $5 THEN $4 END,
                           end_reason=CASE WHEN $5 THEN $6 END
                    WHERE loan_id=$1 RETURNING *""",
                loan_id, json.dumps(rights), json.dumps(allowed), changed_by, not allowed, END_OVER))

    async def end(self, *, project_ref: str, loan_id: str, ended_by: str, reason: str) -> dict[str, Any]:
        """End one record. Ended already: the first end stays as it is."""
        _reason(reason)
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

    async def end_account(self, *, lender_subject: str, provider_id: str, account_id: str, ended_by: str,
                          connection: Any = None) -> int:
        """The account was disconnected: its records end in every project of every application. With ``connection`` in that transaction."""
        return await self._end_many("lender_subject=$1 AND provider_id=$2 AND account_id=$3",
                                    (lender_subject, provider_id, account_id), ended_by, END_ACCOUNT, connection)

    async def end_lender(self, *, project_ref: str, lender_subject: str, ended_by: str) -> int:
        """The lender left the project or is no longer its owner or admin."""
        return await self._end_many("application=$1 AND project_ref=$2 AND lender_subject=$3",
                                    (self._application, project_ref, lender_subject), ended_by, END_ROLE)

    async def end_project(self, *, project_ref: str, ended_by: str) -> int:
        return await self._end_many("application=$1 AND project_ref=$2", (self._application, project_ref), ended_by,
                                    END_PROJECT)

    async def _end_many(self, where: str, values: tuple[str, ...], ended_by: str, reason: str,
                        connection: Any = None) -> int:
        _text(ended_by, "ended_by_invalid")
        by = len(values) + 1
        query = f"""UPDATE {self._table} SET ended_at=NOW(), ended_by=${by}, end_reason=${by + 1}, revision=revision+1
                    WHERE {where} AND ended_at IS NULL RETURNING loan_id"""
        if connection is not None:
            return len(await connection.fetch(query, *values, ended_by, reason))
        async with self._pool.acquire() as own:
            return len(await own.fetch(query, *values, ended_by, reason))

    async def read(self, *, project_ref: str, loan_id: str, connection: Any = None) -> dict[str, Any] | None:
        """One record of this project, optionally using the caller's authority transaction."""
        if connection is None:
            async with self._pool.acquire() as own:
                row = await self._row(own, project_ref, loan_id)
        else:
            row = await self._row(connection, project_ref, loan_id)
        return _view(row) if row is not None else None

    async def open_in_project(self, project_ref: str) -> list[dict[str, Any]]:
        return await self._open("application=$1 AND project_ref=$2", self._application, project_ref)

    async def open_of_lender(self, lender_subject: str) -> list[dict[str, Any]]:
        """Every project that may use an account of this person, for their own list of accounts."""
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

    async def _open_row(self, connection: Any, project_ref: str, loan_id: str) -> Any:
        row = await self._row(connection, project_ref, loan_id, "FOR UPDATE")
        if row is None:
            raise ProjectAccountLoanError("project_account_loan_not_found")
        if row["ended_at"] is not None:
            raise ProjectAccountLoanError("project_account_loan_ended")
        return row


def _reason(reason: str) -> None:
    if reason not in END_REASONS:
        raise ProjectAccountLoanError("project_account_end_reason_invalid")


def _rights(value: Any) -> tuple[str, ...]:
    return tuple(json.loads(value) if isinstance(value, str) else value)


def _view(row: Mapping[str, Any]) -> dict[str, Any]:
    view = {name: row[name] for name in _COLUMNS}
    view["rights_allowed"], view["rights"] = _rights(row["rights_allowed"]), _rights(row["rights"])
    return view


def covers(loan: Mapping[str, Any], needed: Iterable[str]) -> bool:
    """Whether an open record allows every one of these rights now. Nothing needed is not a yes."""
    wanted = set(needed)
    return loan.get("ended_at") is None and bool(wanted) and wanted <= set(loan.get("rights") or ())


__all__ = [
    "CALL_PREFIX", "END_ACCOUNT", "END_ADMIN", "END_LENDER", "END_OVER", "END_PROJECT", "END_REASONS", "END_ROLE",
    "PostgresProjectAccountLoans", "ProjectAccountLoanError", "call_name", "covers", "loan_id_of", "normalized_rights",
]
