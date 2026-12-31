# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A call that waits for the account's owner: one row for the question, the answer and what became of it.

The row holds no argument of the call, only a checksum over all of them, made with this server's secret, and which files of the
store it names, so that they can be opened and deleted. The arguments stay on the agent's machine. The owner's page brings them from there, and this app says whether they are the ones that were asked about.

The owner's yes counts for exactly this call: this tool in this version, these arguments, this agent, once, for ten minutes. One
statement uses it up, right before the call goes out, so of two servers only one gets it. A call that began and of which nothing
more was heard reads as "unknown", never as something that may go out again.

Nothing runs by a clock. Whether a row is over is said when it is read, and old rows go with the same owner's next question.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope

from . import mail_question, post_question
from .call_permit import MakesCall
from .project_account_use import ProjectAccountRefused
from .staged_files import GONE, NONE, StagedFiles, beside_of, named_in, of_row, with_new_places, without_places

LOGGER = logging.getLogger("kdcube.connection_hub.waiting_calls")

WAITS_HOURS = 24        # a question without an answer
FILES_WAIT_HOURS = 22   # one that names files: they lie in the store for a day, and it should end before them
YES_MINUTES = 10        # a yes nobody used
KEPT_HOURS = 24         # an answered one: "denied" isn't asked again, and the owner reads what became of it
SENDING_SECONDS = 85    # longer than even a file-bearing call: after it nobody knows
UPLOAD_SENDING_SECONDS = 10 * 60
PER_AGENT, PER_OWNER = 5, 20   # waiting at once; the second for each project
LATELY = 20
MOST_IDS = 50

WAITING, APPROVED, SENDING, DENIED, OVER = "waiting", "approved", "sending", "denied", "over"
SENT, FAILED, UNKNOWN = "sent", "failed", "unknown"
_WORD = "connection-hub.waiting-call.v1"
_ID = re.compile(r"w_[A-Za-z0-9_-]{32,64}")


def is_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


class FileCallExpired(ProjectAccountRefused):
    def __init__(self) -> None:
        super().__init__("project_file_call_dispatch_too_late")


@dataclass(frozen=True)
class FileCallWindow:
    clock: asyncio.Timeout
    extended_until: float
    ordinary_until: float
    reply_reserve: float

    def check_deadline(self) -> float:
        current = self.clock.when() or self.ordinary_until
        return current - self.reply_reserve if current > self.ordinary_until else current

    def require_dispatch_time(self) -> None:
        if asyncio.get_running_loop().time() >= (self.clock.when() or self.ordinary_until):
            raise FileCallExpired()

    def extend_for_staged_files(self) -> None:
        if self.extended_until > self.ordinary_until:
            self.clock.reschedule(self.extended_until)


@dataclass(frozen=True)
class Kept:
    """What the agent's program says beside a call: that it keeps the call's arguments, under which id, or whose yes it brings."""

    keeps: bool = False
    candidate: str = ""
    waiting_id: str = ""
    makes_call: MakesCall = MakesCall()   # it can make the call itself (``call_permit``)
    invocation: str = ""
    arrived: Mapping[str, Any] = field(default_factory=dict)   # the arguments before this app changed anything in them
    beside: Any = None   # files the call is about and its tool doesn't take, as the program says it (``files_beside``)
    file_call_window: FileCallWindow | None = None  # server-owned time budget, never part of a saved question


class WaitsForOwner(ProjectAccountRefused):
    """The call didn't go out. Its owner is asked."""

    def __init__(self, row: Mapping[str, Any]) -> None:
        super().__init__("project_waits_for_owner")
        self.waiting = {"id": row["id"], "until": row["until"].isoformat(), "owner": row["lender_subject"]}


def _plain(value: Any) -> Any:
    """A page writes 1.0 as 1: both are one number."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 2 ** 53:
        return int(value)
    if isinstance(value, Mapping):
        return {str(name): _plain(one) for name, one in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(one) for one in value]
    return value


def checksum(secret: str, *, loan_id: str, incarnation: str, tool: str, digest: str, arguments: Any,
             post: Mapping[str, Any] | None = None, upload: Mapping[str, Any] | None = None,
             beside: Iterable[Mapping[str, Any]] = ()) -> str:
    """Of the whole call, in one fixed form. With the secret, so that nobody finds a short text by trying. ``post``: what its owner
    is shown beside a post (``post_question``). ``beside``: the files named beside the call. Without them the form is the one from
    before there were any."""
    files = [{name: one[name] for name in ("filename", "size", "sha256", "sent_to") if name in one} for one in beside]
    if not str(secret or "").strip():
        raise ProjectAccountRefused("project_waiting_unavailable", retryable=True)
    try:
        text = json.dumps([_WORD, loan_id, incarnation, tool, digest, _plain(arguments), *([dict(post)] if post else []),
                           *([{"upload": dict(upload)}] if upload else []),
                           *([{"beside": files}] if files else [])], sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ProjectAccountRefused("project_call_can_not_be_shown") from None
    return hmac.new(str(secret).strip().encode(), text.encode(), hashlib.sha256).hexdigest()


# As the row counts now. ``approved``: whether its owner ever said yes.
_AT = f"""COALESCE(ended_at, CASE WHEN state IN ('{WAITING}', '{APPROVED}') AND until <= NOW() THEN until END,
                     used_at, answered_at, asked_at)"""


_QUESTION_EXPIRED = f"state IN ('{WAITING}', '{APPROVED}') AND until <= NOW()"


def _sending_expired(seconds: int) -> str:
    return f"state = '{SENDING}' AND ended_at IS NULL AND used_at < NOW() - INTERVAL '{seconds} seconds'"


_UPLOAD_ENDED = (f"state IN ('{DENIED}', '{OVER}', '{SENT}', '{FAILED}', '{UNKNOWN}') "
                 f"OR ({_QUESTION_EXPIRED}) OR ({_sending_expired(UPLOAD_SENDING_SECONDS)})")


def _shown(upload: bool) -> str:
    # The deadline also applies to what can be read between sweeps.
    payload = f"CASE WHEN {_UPLOAD_ENDED} THEN '' ELSE upload END AS upload" if upload else "'' AS upload"
    sending = UPLOAD_SENDING_SECONDS if upload else SENDING_SECONDS
    state = f"""CASE WHEN {_QUESTION_EXPIRED} THEN '{OVER}'
                    WHEN {_sending_expired(sending)} THEN '{UNKNOWN}' ELSE state END"""
    return f"""id, project_ref, loan_id, incarnation, lender_subject, access_id, client_id, machine_id, session_id, service, account,
               tool, title, digest, checksum, has_read, was_always, from_before, staged, post, {payload},
               asked_at, until, approved, {state} AS state, {_AT} AS at"""


class PostgresWaitingCalls:
    """The rows of one application. Every change of a state is one statement that names the state before."""

    def __init__(self, *, pool: Any, tenant: str, project: str, application: str) -> None:
        self._pool, self._application = pool, application
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_waiting_call"
        self._uploads = f"{self._schema}.connection_hub_project_waiting_upload"
        self._acts = f"{self._schema}.connection_hub_project_upload_act"
        self._loans = f"{self._schema}.connection_hub_project_server_loan"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            for table, index, extra in (
                (self._table, "connection_hub_project_waiting_call", ""),
                (self._uploads, "connection_hub_project_waiting_upload", "upload TEXT NOT NULL DEFAULT '',"),
            ):
                await connection.execute(f"""
                    CREATE TABLE IF NOT EXISTS {table} (
                        id TEXT PRIMARY KEY, application TEXT NOT NULL, project_ref TEXT NOT NULL, loan_id TEXT NOT NULL,
                        incarnation TEXT NOT NULL, lender_subject TEXT NOT NULL, access_id TEXT NOT NULL, client_id TEXT NOT NULL,
                        machine_id TEXT NOT NULL, session_id TEXT NOT NULL, service TEXT NOT NULL, account TEXT NOT NULL,
                        tool TEXT NOT NULL, title TEXT NOT NULL, digest TEXT NOT NULL, checksum TEXT NOT NULL,
                        has_read BOOLEAN NOT NULL, state TEXT NOT NULL, approved BOOLEAN NOT NULL DEFAULT FALSE,
                        {extra}
                        asked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), until TIMESTAMPTZ NOT NULL,
                        answered_at TIMESTAMPTZ, used_at TIMESTAMPTZ, ended_at TIMESTAMPTZ
                    )
                """)
                await connection.execute(f"""
                    ALTER TABLE {table} ADD COLUMN IF NOT EXISTS was_always BOOLEAN NOT NULL DEFAULT FALSE,
                        ADD COLUMN IF NOT EXISTS from_before BOOLEAN NOT NULL DEFAULT FALSE,
                        ADD COLUMN IF NOT EXISTS staged TEXT NOT NULL DEFAULT '{NONE}',
                        ADD COLUMN IF NOT EXISTS post TEXT NOT NULL DEFAULT '',
                        ADD COLUMN IF NOT EXISTS mail TEXT NOT NULL DEFAULT ''
                """)
                await connection.execute(f"""CREATE INDEX IF NOT EXISTS {index}_owner
                                             ON {table} (application, lender_subject, project_ref)""")
                await connection.execute(f"""CREATE INDEX IF NOT EXISTS {index}_agent
                                             ON {table} (application, project_ref, machine_id, session_id)""")

    def _both(self, where: str) -> str:
        return (f"SELECT {_shown(False)} FROM {self._table} WHERE {where} UNION ALL "
                f"SELECT {_shown(True)} FROM {self._uploads} WHERE {where}")

    async def _question_table(self, connection: Any, name: str) -> tuple[str, bool]:
        upload = await connection.fetchval(f"SELECT 1 FROM {self._uploads} WHERE id=$1 AND application=$2", name, self._application)
        return (self._uploads, True) if upload else (self._table, False)

    async def expired_uploads(self) -> list[dict[str, Any]]:
        """Close ended upload questions and return the staged copies due for removal."""
        async with self._pool.acquire() as connection, connection.transaction():
            # A copy can already be dropped when its machine goes away. The linked question still ends.
            await connection.execute(f"""
                WITH due AS (
                    SELECT question.id, act.phase, act.until
                    FROM {self._uploads} question JOIN {self._acts} act
                        ON act.application=question.application AND act.waiting_id=question.id
                        AND act.project_ref=question.project_ref AND act.loan_id=question.loan_id
                        AND act.lender_subject=question.lender_subject AND act.access_id=question.access_id
                        AND act.client_id=question.client_id
                    WHERE question.application=$1 AND question.state IN ('{WAITING}','{APPROVED}','{SENDING}')
                        AND (act.until<=NOW() OR act.phase IN ('{SENT}','{FAILED}','{UNKNOWN}'))
                    ORDER BY act.until LIMIT 50
                )
                UPDATE {self._uploads} question SET upload='', ended_at=LEAST(NOW(),due.until),
                    state=CASE WHEN question.state<>'{SENDING}' THEN '{OVER}'
                               WHEN due.phase IN ('{SENT}','{FAILED}','{UNKNOWN}') THEN due.phase ELSE '{UNKNOWN}' END
                FROM due WHERE question.id=due.id AND question.application=$1
                    AND question.state IN ('{WAITING}','{APPROVED}','{SENDING}')
                """, self._application)
            # Forget expired questions even if storage is unavailable or they have no copy.
            await connection.execute(f"""
                UPDATE {self._uploads} SET upload='' WHERE application=$1
                    AND upload<>'' AND ({_UPLOAD_ENDED}) AND id IN (
                        SELECT id FROM {self._uploads} WHERE application=$1 AND upload<>'' AND ({_UPLOAD_ENDED})
                        ORDER BY until LIMIT 50
                    )
                """, self._application)
            rows = await connection.fetch(f"""
                SELECT id, lender_subject, staged FROM {self._uploads}
                WHERE application=$1 AND staged<>'{NONE}' AND until<=NOW()
                    AND state IN ('{WAITING}','{APPROVED}','{DENIED}','{OVER}')
                ORDER BY until LIMIT 50
                """, self._application)
        return [dict(row) for row in rows]

    async def upload_files_dropped(self, name: str, staged: str) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(f"""UPDATE {self._uploads} SET staged='{NONE}' WHERE id=$1 AND application=$2
                AND staged=$3 AND until<=NOW()""", name, self._application, staged)

    async def upload_site_allowed(self, *, loan: Mapping[str, Any], host: str) -> bool:
        async with self._pool.acquire() as connection:
            return await connection.fetchval(f"""SELECT 1 FROM {self._loans}
                WHERE project_ref=$1 AND loan_id=$2 AND incarnation=$3 AND lender_subject=$4
                  AND revision=$6 AND ended_at IS NULL
                  AND upload_sites @> jsonb_build_array(jsonb_build_object('incarnation', $3::text, 'site', $5::text, 'revision', $6::int))
                """, loan["project_ref"], loan["loan_id"], loan["incarnation"], loan["lender_subject"], host, loan["revision"]) is not None

    async def ask(self, call: Mapping[str, Any], *, candidate: str) -> tuple[dict[str, Any], bool]:
        """The row that waits for this call, and whether it is a new one. The same call of the same agent waits once.

        One owner's questions stand in line here, so two at once can't both be the last one there is room for."""
        upload = bool(call.get("upload"))
        table, others = (self._uploads, self._table) if upload else (self._table, self._uploads)
        shown = _shown(upload)
        same = (self._application, call["lender_subject"], call["project_ref"], call["machine_id"], call["session_id"])
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                     f"{self._table}:{self._application}:{call['lender_subject']}")
            await connection.execute(
                f"DELETE FROM {table} WHERE application=$1 AND lender_subject=$2 AND {_AT} < NOW() - INTERVAL '{KEPT_HOURS} hours'", *same[:2])
            await connection.execute(
                f"UPDATE {table} SET mail='' WHERE application=$1 AND lender_subject=$2 AND mail<>'' AND until <= NOW()", *same[:2])
            rows = await connection.fetch(
                f"""SELECT {shown} FROM {table} WHERE application=$1 AND lender_subject=$2 AND project_ref=$3
                    AND machine_id=$4 AND session_id=$5 AND checksum=$6 ORDER BY asked_at DESC""", *same, call["checksum"])
            for row in rows:
                if row["state"] in (WAITING, APPROVED) and row["access_id"] == call["access_id"]:
                    if (staged := with_new_places(row["staged"], call.get("staged"))) != row["staged"]:
                        row = await connection.fetchrow(f"UPDATE {table} SET staged=$2 WHERE id=$1 RETURNING {shown}", row["id"], staged)
                    return dict(row), False
            if any(row["state"] == DENIED for row in rows):
                raise ProjectAccountRefused("project_owner_said_no")
            if call.get("post") and any(row["state"] in (SENDING, UNKNOWN) for row in rows):   # it may stand there already
                raise ProjectAccountRefused(post_question.NOT_KNOWN)
            waiting = await connection.fetchrow(
                f"""SELECT COUNT(*) FILTER (WHERE machine_id=$4 AND session_id=$5) AS agent, COUNT(*) AS every FROM (
                        SELECT machine_id, session_id FROM {table}
                          WHERE application=$1 AND lender_subject=$2 AND project_ref=$3 AND state='{WAITING}' AND until>NOW()
                        UNION ALL
                        SELECT machine_id, session_id FROM {others}
                          WHERE application=$1 AND lender_subject=$2 AND project_ref=$3 AND state='{WAITING}' AND until>NOW()
                    ) active""", *same)
            if waiting["agent"] >= PER_AGENT or waiting["every"] >= PER_OWNER:
                raise ProjectAccountRefused("project_too_many_waiting")
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                     f"{self._table}:{candidate}")
            if await connection.fetchval(f"SELECT 1 FROM {others} WHERE id=$1", candidate) is not None:
                raise ProjectAccountRefused("project_waiting_id_used")
            upload_field = ", upload" if upload else ""
            upload_value = ", $24" if upload else ""
            row = await connection.fetchrow(
                f"""INSERT INTO {table} (id, application, project_ref, loan_id, incarnation, lender_subject, access_id,
                        client_id, machine_id, session_id, service, account, tool, title, digest, checksum, has_read, was_always,
                        from_before, staged, post, mail, state, until{upload_field})
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,'{WAITING}',
                            LEAST($23::timestamptz, NOW() + CASE WHEN $20 = '{NONE}' THEN INTERVAL '{WAITS_HOURS} hours' ELSE INTERVAL '{FILES_WAIT_HOURS} hours' END){upload_value})
                    ON CONFLICT (id) DO NOTHING RETURNING {shown}""",
                candidate, self._application, *(call[name] for name in (
                    "project_ref", "loan_id", "incarnation", "lender_subject", "access_id", "client_id", "machine_id", "session_id",
                    "service", "account", "tool", "title", "digest", "checksum", "has_read", "was_always",
                    "from_before")), call.get("staged") or NONE, json.dumps(call["post"]) if call.get("post") else "",
                mail_question.ASKING if call.get("mail") else "", call.get("upload_expires"),
                *([json.dumps(call["upload"])] if upload else []))
            if row is None:
                raise ProjectAccountRefused("project_waiting_id_used")
            return dict(row), True

    async def use(self, name: str, call: Mapping[str, Any]) -> dict[str, Any] | None:
        """Uses up the owner's yes for this very call, once. None: there is none, or not for this call."""
        async with self._pool.acquire() as connection:
            return await self.use_on(connection, name, call)

    async def use_on(self, connection: Any, name: str, call: Mapping[str, Any]) -> dict[str, Any] | None:
        upload = bool(call.get("upload"))
        table = self._uploads if upload else self._table
        row = await connection.fetchrow(
            f"""UPDATE {table} SET state='{SENDING}', used_at=NOW()
                WHERE id=$1 AND application=$2 AND state='{APPROVED}' AND until > NOW() AND project_ref=$3 AND loan_id=$4
                  AND incarnation=$5 AND lender_subject=$6 AND access_id=$7 AND client_id=$8 AND machine_id=$9
                  AND session_id=$10 AND tool=$11 AND digest=$12 AND checksum=$13 RETURNING {_shown(upload)}""",
            name, self._application, *(call[key] for key in (
                "project_ref", "loan_id", "incarnation", "lender_subject", "access_id", "client_id", "machine_id", "session_id",
                "tool", "digest", "checksum")))
        return dict(row) if row is not None else None

    async def approved(self, name: str, call: Mapping[str, Any]) -> dict[str, Any] | None:
        """The owner's yes that still counts for this loan, agent and tool; it is not used up. What the call says is not compared:
        only ``use`` lets it go."""
        upload = bool(call.get("upload"))
        table = self._uploads if upload else self._table
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                f"""SELECT {_shown(upload)} FROM {table}
                    WHERE id=$1 AND application=$2 AND state='{APPROVED}' AND until > NOW() AND project_ref=$3 AND loan_id=$4
                      AND incarnation=$5 AND lender_subject=$6 AND access_id=$7 AND client_id=$8 AND machine_id=$9
                      AND session_id=$10 AND tool=$11 AND digest=$12""",
                name, self._application, *(call[key] for key in (
                    "project_ref", "loan_id", "incarnation", "lender_subject", "access_id", "client_id", "machine_id", "session_id",
                    "tool", "digest")))
        return dict(row) if row is not None else None

    async def end(self, name: str, state: str) -> None:
        """What became of a call that began."""
        if state not in (SENT, FAILED, UNKNOWN):
            raise ValueError("waiting_call_state_invalid")
        async with self._pool.acquire() as connection:
            table, upload = await self._question_table(connection, name)
            clear_upload = ", upload=''" if upload else ""
            await connection.execute(f"""UPDATE {table} SET state=$3, ended_at=NOW(){clear_upload}
                                         WHERE id=$1 AND application=$2 AND state='{SENDING}'""", name, self._application, state)

    async def of_agent(self, *, project_ref: str, access_id: str, machine_id: str, session_id: str,
                       ids: list[str] | None) -> list[dict[str, Any]]:
        where = ("application=$1 AND project_ref=$2 AND access_id=$3 AND machine_id=$4 AND session_id=$5 "
                 "AND ($6::text[] IS NULL OR id=ANY($6::text[]))")
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(f"{self._both(where)} ORDER BY asked_at DESC LIMIT {MOST_IDS}",
                                          self._application, project_ref, access_id, machine_id, session_id, ids)
        return [dict(row) for row in rows]

    async def of_owner(self, owner: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        where = "application=$1 AND lender_subject=$2"
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT * FROM ({self._both(where)}) one
                    WHERE state='{WAITING}' OR at > NOW() - INTERVAL '{KEPT_HOURS} hours' ORDER BY at DESC""",
                self._application, owner)
        waiting = [dict(row) for row in rows if row["state"] == WAITING]
        lately = [dict(row) for row in rows if row["state"] != WAITING]
        return waiting[::-1], lately[:LATELY]

    async def read(self, name: str, *, owner: str) -> dict[str, Any] | None:
        where = "id=$1 AND application=$2 AND lender_subject=$3"
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(self._both(where), name, self._application, owner)
        return dict(row) if row is not None else None

    async def keep_mail(self, name: str, said: str) -> None:
        """Which mail a question means, once it was read. A question that is over meanwhile keeps nothing."""
        async with self._pool.acquire() as connection:
            await connection.execute(f"""UPDATE {self._table} SET mail=$3 WHERE id=$1 AND application=$2 AND state='{WAITING}'
                                         AND until > NOW() AND mail='{mail_question.ASKING}'""", name, self._application, said)

    async def mails(self, owner: str) -> dict[str, dict[str, Any]]:
        """For this person's page: question -> the field ``mail``, of those that wait. What is over is forgotten here too."""
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"UPDATE {self._table} SET mail='' WHERE application=$1 AND lender_subject=$2 AND mail<>'' AND until <= NOW()", self._application, owner)
            rows = await connection.fetch(
                f"""SELECT id, mail, EXTRACT(EPOCH FROM NOW() - asked_at)::float8 AS seconds FROM {self._table}
                    WHERE application=$1 AND lender_subject=$2 AND mail<>'' AND state='{WAITING}' AND until > NOW()""", self._application, owner)
        return {row["id"]: mail_question.for_owner(row["mail"], seconds=row["seconds"]) for row in rows}

    async def stop_waiting(self, name: str, *, owner: str) -> dict[str, Any] | None:
        """The question is over without an answer. None: it doesn't wait any more."""
        async with self._pool.acquire() as connection:
            table, upload = await self._question_table(connection, name)
            clear_upload = ", upload=''" if upload else ""
            row = await connection.fetchrow(
                f"""UPDATE {table} SET until=NOW(), mail=''{clear_upload}
                    WHERE id=$1 AND application=$2 AND lender_subject=$3 AND state='{WAITING}' AND until > NOW() RETURNING {_shown(upload)}""",
                name, self._application, owner)
        return dict(row) if row is not None else None

    async def take_back(self, name: str, *, project_ref: str, access_id: str, machine_id: str, session_id: str) -> dict[str, Any] | None:
        """The agent that asked needs no answer any more. None: it isn't its own question, or it doesn't wait any more."""
        async with self._pool.acquire() as connection:
            table, upload = await self._question_table(connection, name)
            clear_upload = ", upload=''" if upload else ""
            row = await connection.fetchrow(
                f"""UPDATE {table} SET until=NOW(), mail=''{clear_upload}
                    WHERE id=$1 AND application=$2 AND project_ref=$3 AND access_id=$4 AND machine_id=$5 AND session_id=$6
                      AND state='{WAITING}' AND until > NOW() RETURNING {_shown(upload)}""",
                name, self._application, project_ref, access_id, machine_id, session_id)
        return dict(row) if row is not None else None

    async def answer(self, name: str, *, owner: str, approve: bool, checksum: str = "",
                     remember_upload: bool = False) -> dict[str, Any] | None:
        """The owner's answer, the first one only. A yes names the checksum it is for."""
        async with self._pool.acquire() as connection, connection.transaction():
            table, upload = await self._question_table(connection, name)
            clear_upload = ", upload=''" if upload and not approve else ""
            row = await connection.fetchrow(
                f"""UPDATE {table} SET state=$4, approved=$5, answered_at=NOW(), mail=''{clear_upload},
                        until=CASE WHEN NOT $5 THEN until WHEN $7 THEN LEAST(until, NOW() + INTERVAL '{YES_MINUTES} minutes')
                                   ELSE NOW() + INTERVAL '{YES_MINUTES} minutes' END
                    WHERE id=$1 AND application=$2 AND lender_subject=$3 AND state='{WAITING}' AND until > NOW()
                      AND (NOT $5 OR checksum=$6) RETURNING {_shown(upload)}""",
                name, self._application, owner, APPROVED if approve else DENIED, approve, checksum, upload)
            if approve and remember_upload and row is not None and row["was_always"] and (details := upload_of(row)) and details.get("new_host") is True:
                revision = details.get("revision")
                if type(revision) is int:
                    await connection.execute(f"""UPDATE {self._loans} SET upload_sites=(
                        SELECT COALESCE(jsonb_agg(entry), '[]'::jsonb) FROM jsonb_array_elements(upload_sites) AS remembered(entry)
                          WHERE entry->>'incarnation'=$3::text AND entry->'revision'=to_jsonb($6::int)
                        ) || jsonb_build_array(jsonb_build_object('incarnation', $3::text, 'site', $5::text, 'revision', $6::int))
                        WHERE project_ref=$1 AND loan_id=$2 AND incarnation=$3 AND lender_subject=$4
                          AND revision=$6 AND ended_at IS NULL
                          AND NOT upload_sites @> jsonb_build_array(
                              jsonb_build_object('incarnation', $3::text, 'site', $5::text, 'revision', $6::int))
                        """, row["project_ref"], row["loan_id"], row["incarnation"], row["lender_subject"], details["site"], revision)
        return dict(row) if row is not None else None


async def _never_off(_row: Mapping[str, Any]) -> bool:
    return False


async def _nobody_says(_row: Mapping[str, Any]) -> tuple[str, ...] | None:
    return None


async def _opens_nothing(_row: Mapping[str, Any], _arguments: Mapping[str, Any]) -> dict[str, str]:
    return {}


async def _no_limit(_row: Mapping[str, Any], _arguments: Mapping[str, Any]) -> list[str]:
    return []


class WaitingCallsForPeople:
    """The page of the account's owner. Who asks is a person in their browser: the app's operations see to that."""

    def __init__(self, *, calls: Any, secret: Any, tell: Any, outside: Any, off: Any = _never_off,
                 files: Any = _nobody_says, limited: Any = _no_limit, staged: Any = None,
                 opens: Any = _opens_nothing) -> None:
        """``outside(row, arguments)``: the addresses in them that the mailbox's owner hasn't listed. ``off(row)``: whether the call
        would be refused now, yes or no; without an answer it raises, and the call goes on waiting. ``files(row)``: which of its
        arguments hold files, as the tool itself says; the page opens those and no other. ``limited(row, arguments)``: the
        addresses in them that a yes can't open, because the owner's list has others. ``opens(row, arguments)``: argument ->
        the address of what is changed, made by this app, for the page to open."""
        self._calls, self._secret, self._tell, self._outside, self._off = calls, secret, tell, outside, off
        self._files, self._limited, self._staged, self._opens = files, limited, staged or StagedFiles(), opens

    async def list(self, *, owner: str) -> dict[str, Any]:
        """``always``: its owner had picked "Always", and it asks because the agent has read what others wrote, or because
        (``from_before``) it runs since before "Always" was opened here."""
        waiting, lately = await self._calls.of_owner(owner)
        mails = await self._mails(owner)
        return {"ok": True, "waiting": [{**_for_owner(row), "since": row["asked_at"].isoformat(), "until": row["until"].isoformat(),
                                         "has_read": row["has_read"], **({"always": True} if row["was_always"] else {}),
                                         **({"from_before": True} if row["from_before"] else {}), **_post_shown(row),
                                         **mails.get(row["id"], {})} for row in waiting],
                "lately": [{**_for_owner(row), "state": row["state"], "at": row["at"].isoformat(),
                            **({"approved": True} if row["approved"] else {}), **_post_shown(row)} for row in lately]}

    async def _mails(self, owner: str) -> dict[str, dict[str, Any]]:
        """Which mails the questions mean. Without it a page still shows each question, as before there was any."""
        try:
            return await self._calls.mails(owner)
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.waiting-calls] which mails the questions mean can't be read: %s", type(exc).__name__)
            return {}

    async def look(self, *, owner: str, name: str, arguments: Any) -> dict[str, Any]:
        """Whether these are the arguments that were asked about. Only then there is a mark, and without it no yes."""
        row = await self._mine(owner, name)
        if row["state"] != WAITING:
            raise ProjectAccountRefused("project_waiting_call_over")
        if await self._off(row):   # only said: the call goes on waiting, and counts again if it is switched on
            return {"ok": True, "same": False, "mark": "", "may_allow": [], "outside": [], "off": True}
        if not await self._same(row, arguments):
            return {"ok": True, "same": False, "mark": "", "may_allow": [], "outside": []}
        upload = upload_of(row)
        if upload:
            try:
                await self._staged.read(owner, of_row(row))
            except ProjectAccountRefused as refusal:
                if refusal.retryable:
                    raise
                return {"ok": True, "same": False, "mark": "", "may_allow": [], "outside": [], "off": True}
        files = ("files",) if upload else await self._files(row)
        opens = await self._opens(row, arguments)
        beside = [{name: one[name] for name in ("staged_ref", "filename", "size", "sha256", "sent_to") if name in one}
                  for one in beside_of(row)]
        outside = await self._outside(row, arguments)   # None: its owner has no list of channels, so each post asks
        # A list names every field with files, also when it is empty. Without it nobody said whether there is one.
        return {"ok": True, "same": True, "mark": row["checksum"], "may_allow": [], "has_read": row["has_read"], **_post_shown(row), **(await self._mails(owner)).get(name, {}),
                "outside": outside or [], **({"post_asks_each_time": True} if outside is None else {}),
                **({} if files is None else {"shown_files": list(files)}),
                **({"opens": opens} if opens else {}), **({"upload": upload} if upload else {}),
                **({"files_beside": beside} if beside else {})}

    async def answer(self, *, owner: str, name: str, answer: Any, mark: Any, arguments: Any,
                     remember_upload: bool = False) -> dict[str, Any]:
        if answer not in ("approve", "deny"):
            raise ProjectAccountRefused("project_waiting_answer_invalid")
        row = await self._mine(owner, name)
        if answer == "approve":
            if not isinstance(mark, str) or not hmac.compare_digest(mark.encode(), row["checksum"].encode()):
                return {"ok": True, "state": "changed"}
            if not await self._same(row, arguments):
                return {"ok": True, "state": "changed"}
            if row["state"] == WAITING and await self._off(row):   # no yes is left that could count later
                if (gone := await self._calls.stop_waiting(name, owner=owner)) is not None:
                    await self._staged.drop(owner, of_row(row))
                    await self._tell(gone)
                    return {"ok": True, "state": "off"}
            # taken off the list since the question came: the yes would be kept and nothing would go. It waits on, for a new list or a no
            if row["state"] == WAITING:   # a yes to a file that is gone would come to nothing
                files = of_row(row)
                if files and not upload_of(row):
                    files = named_in(arguments, tuple(await self._files(row) or ())) + beside_of(row)
                await self._staged.read(owner, files)
            if row["state"] == WAITING and await self._limited(row, arguments):
                raise ProjectAccountRefused(post_question.NOT_LISTED if channel_of(row)[0] else "project_mail_recipient_not_allowed")
        elif row["state"] == WAITING and await self._staged.gone(owner, of_row(row)):
            # nobody could decide any more: it is over, and no "no" keeps the agent from asking with the file laid down anew
            if (over := await self._calls.stop_waiting(name, owner=owner)) is not None:
                await self._staged.drop(owner, of_row(row))
                await self._tell(over)
                return {"ok": True, "state": OVER}
        remember = remember_upload and row["was_always"] and bool((upload_of(row) or {}).get("new_host"))
        done = await self._calls.answer(name, owner=owner, approve=answer == "approve", checksum=row["checksum"],
                                        **({"remember_upload": True} if remember else {}))
        if done is None:   # answered before: a second press hears the same as the first, and never that nothing was done
            now = await self._mine(owner, name)
            same = now["approved"] and now["state"] != OVER if answer == "approve" else now["state"] == DENIED
            return {"ok": True, "state": (APPROVED if answer == "approve" else DENIED) if same else OVER}
        if answer == "deny":
            await self._staged.drop(owner, of_row(row))
        await self._tell(done)
        return {"ok": True, "state": done["state"]}

    async def file(self, *, owner: str, name: str, mark: Any, staged_ref: Any) -> dict[str, Any]:
        """One file of a call that waits for this person, compared with what the call says of it before a byte is given out."""
        row = await self._mine(owner, name)
        if row["state"] != WAITING:
            raise ProjectAccountRefused("project_waiting_call_over")
        one = next((one for one in of_row(row) if one["staged_ref"] == staged_ref), None)
        if one is None or not isinstance(mark, str) or not hmac.compare_digest(mark.encode(), row["checksum"].encode()):
            raise ProjectAccountRefused(GONE)
        [data] = await self._staged.read(owner, [one])
        return {"ok": True, "filename": one["filename"], "size": one["size"], "sha256": one["sha256"],
                "content_base64": base64.b64encode(data).decode()}

    async def _mine(self, owner: str, name: str) -> dict[str, Any]:
        row = await self._calls.read(name, owner=owner) if is_id(name) else None
        if row is None:
            raise ProjectAccountRefused("project_waiting_call_not_found")
        return row

    async def _same(self, row: Mapping[str, Any], arguments: Any) -> bool:
        if not isinstance(arguments, Mapping):
            return False
        try:
            upload = upload_of(row)
            fields = (("files",) if upload else tuple(await self._files(row) or ())) if of_row(row) else ()
            found = checksum(await self._secret(), arguments=arguments if upload else without_places(arguments, fields), post=_post(row), upload=upload,
                             beside=beside_of(row),
                             **{key: row[key] for key in ("loan_id", "incarnation", "tool", "digest")})
        except ProjectAccountRefused as refusal:
            if refusal.retryable:
                raise
            return False
        return hmac.compare_digest(found, row["checksum"])


def upload_of(row: Mapping[str, Any]) -> dict[str, Any] | None:
    said = row.get("upload")
    return (json.loads(said) if isinstance(said, str) else dict(said)) if said else None


def _post(row: Mapping[str, Any]) -> dict[str, Any] | None:
    said = row.get("post")
    return (json.loads(said) if isinstance(said, str) else dict(said)) if said else None


def _post_shown(row: Mapping[str, Any]) -> dict[str, Any]:
    post = _post(row)
    return {"post": post_question.for_owner(post)} if post else {}


def channel_of(row: Mapping[str, Any]) -> tuple[str, str]:
    """The id and the name of the channel a waiting post would go to."""
    post = _post(row) or {}
    return str(post.get(post_question.CHANNEL_ID) or ""), str(post.get("channel") or "")


def _for_owner(row: Mapping[str, Any]) -> dict[str, Any]:
    return {name: row[name] for name in ("id", "project_ref", "machine_id", "session_id", "service", "account", "tool", "title")}


def for_agent(row: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "state": row["state"], "until": row["until"].isoformat(), "at": row["at"].isoformat(),
            "owner": row["lender_subject"]}


def checked_ids(value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, Iterable) or isinstance(value, (str, Mapping)):
        raise ProjectAccountRefused("project_waiting_ids_invalid")
    ids = list(value)
    if len(ids) > MOST_IDS or not all(map(is_id, ids)):
        raise ProjectAccountRefused("project_waiting_ids_invalid")
    return ids


__all__ = ["Kept", "PostgresWaitingCalls", "WaitingCallsForPeople", "WaitsForOwner", "channel_of", "checked_ids", "checksum", "for_agent", "is_id"]
