# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The one question a person answers on the Hub's page: may this project use these accounts of mine?

A question belongs to one person, one project of one application. It lives a few minutes and is answered once, whatever the
answer. It is kept with the platform's session, which all sign-ins of one person can share: it tells persons apart, not browsers. It opens nothing: the page checks everything again when the answer comes.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Mapping, Sequence
from typing import Any

from .project_account_loan import ProjectAccountLoanError, checked_purpose, normalized_rights
from connection_hub.hub.authenticator_store import schema_for_scope

TTL_SECONDS = 10 * 60
MAX_ACCOUNTS = 20
_FIELDS = {"provider_id", "account_id", "incarnation", "rights", "expected_revision"}


def checked_accounts(value: Any) -> list[dict[str, Any]]:
    """Each account once, with the connection, rights and record revision the question was asked about."""
    if not isinstance(value, Sequence) or isinstance(value, str) or not 1 <= len(value) <= MAX_ACCOUNTS:
        raise ProjectAccountLoanError("project_account_question_invalid")
    accounts, seen = [], set()
    for row in value:
        if (not isinstance(row, Mapping) or set(row) - {"purpose"} != _FIELDS or type(row["expected_revision"]) is not int
                or row["expected_revision"] < 0
                or any(not isinstance(row[name], str) or not 0 < len(row[name]) <= 512
                       for name in ("provider_id", "account_id", "incarnation"))):
            raise ProjectAccountLoanError("project_account_question_invalid")
        # both who ask have checked them: an account's rights are few, a server may have many tools
        rights, place = normalized_rights(list(row["rights"]), most=None), (row["provider_id"], row["account_id"])
        if not rights or place in seen:
            raise ProjectAccountLoanError("project_account_question_invalid")
        seen.add(place)
        purpose = {"purpose": checked_purpose(row["purpose"])} if "purpose" in row else {}
        accounts.append({**row, "rights": list(rights), **purpose})
    return accounts


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class PostgresProjectAccountQuestions:
    def __init__(self, *, pool: Any, tenant: str, project: str, application: str) -> None:
        self._pool, self._application = pool, application
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_account_question"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    question_digest TEXT PRIMARY KEY, application TEXT NOT NULL, project_ref TEXT NOT NULL,
                    owner_subject TEXT NOT NULL, session_digest TEXT NOT NULL, accounts JSONB NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL
                )
            """)

    async def ask(self, *, project_ref: str, owner_subject: str, session: str, accounts: Any) -> str:
        """Keep a question and answer its secret name. The name goes to that person's browser and nowhere else."""
        rows = checked_accounts(accounts)
        if not project_ref or not owner_subject or not session:
            raise ProjectAccountLoanError("project_account_question_invalid")
        name = secrets.token_urlsafe(32)
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute(f"DELETE FROM {self._table} WHERE expires_at < NOW()")
            await connection.execute(
                f"""INSERT INTO {self._table} (question_digest, application, project_ref, owner_subject, session_digest,
                           accounts, expires_at)
                    VALUES ($1,$2,$3,$4,$5,($6::text)::jsonb, NOW() + make_interval(secs => $7))""",
                _digest(name), self._application, project_ref, owner_subject, _digest(session), json.dumps(rows),
                TTL_SECONDS)
        return name

    async def read(self, name: str, *, owner_subject: str, session: str) -> dict[str, Any] | None:
        """The question for its own person; None for anybody else, too late, or answered."""
        return await self._one(f"SELECT project_ref, accounts FROM {self._table}", name, owner_subject, session)

    async def take(self, name: str, *, owner_subject: str, session: str) -> dict[str, Any] | None:
        """The same, and it is gone: of two answers at once only one gets it."""
        return await self._one(f"DELETE FROM {self._table}", name, owner_subject, session,
                               "RETURNING project_ref, accounts")

    async def _one(self, start: str, name: str, owner_subject: str, session: str, end: str = "",
                   ) -> dict[str, Any] | None:
        if not all(isinstance(value, str) and value for value in (name, owner_subject, session)):
            return None
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                f"""{start} WHERE question_digest=$1 AND application=$2 AND owner_subject=$3 AND session_digest=$4
                    AND expires_at > NOW() {end}""", _digest(name), self._application, owner_subject, _digest(session))
        if row is None:
            return None
        accounts = json.loads(row["accounts"]) if isinstance(row["accounts"], str) else row["accounts"]
        return {"project_ref": row["project_ref"], "accounts": accounts}


__all__ = ["MAX_ACCOUNTS", "PostgresProjectAccountQuestions", "TTL_SECONDS", "checked_accounts"]
