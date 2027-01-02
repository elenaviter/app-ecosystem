# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One person's outside MCP server that a project may use: the record of it.

It is kept apart from the accounts a project may use (``project_account_loan``) and follows the same rules: the server
stays its person's own, a record that ended never opens again, and what counts now is never more than its lender said
yes to. A right here is one tool in the version the lender saw: its name with the fingerprint of its name, description
and both schemas. With ``own_agents`` the record is for the lender's own agents in the project and for nobody else's.
Such a row stands under a name of its own in ``application`` (``_OWN``): a version of this app from before knows nothing of
own agents, and so doesn't find it instead of taking it for one of the whole project.
``incarnation`` is the address with the sign-in the lender had at their yes.

One account at a time counts for a server in a project, unless the caller says ``several``. ``server_mark`` says which server a record is for without its
address, which may hold a key: a keyed hash (``ServerMarks``) that no view, log or answer carries. It holds for the
incarnation and the secret it was made with. A record without one, or with one that no longer holds, is marked again before
a yes (``mark``); until then there is no yes beside it.

This module keeps records. Who may open, change or end one is decided by its caller, and nothing here calls a server.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Collection, Mapping
from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope

from .application_rights import PostgresApplicationRights
from .project_account_loan import END_ACCOUNT, END_ADMIN, END_LENDER, END_REASONS, ProjectAccountLoanError, checked_purpose

# Of all servers together, once for those of the project and once for a person's own: an agent gets both in one list, and
# the gateway gives it no list at all above 512. 191 stay for what else its Card brings. A setting; HIGHEST_TOOLS is where
# both together would fill the list alone.
MOST_TOOLS, HIGHEST_TOOLS = 160, 255
MOST_ACCOUNTS = 8   # of one service, for each person in a project, where several stand side by side at all
MAX_SERVERS = 20   # a setting too, counted in the same two ways. Each is asked for its tools at most once a minute for all lists
_DIGEST = re.compile(r"[0-9a-f]{64}")
_COLUMNS = ("loan_id", "application", "project_ref", "lender_subject", "connector_id", "incarnation", "lender_term",
            "tools_allowed", "tools", "revision", "opened_at", "changed_at", "changed_by", "ended_at", "ended_by",
            "end_reason", "sign_in_refused_at", "purpose", "purpose_by", "purpose_at",
            "over_at", "access_allowed", "ways")
_SHOWN = ", ".join(_COLUMNS)   # never "*": a column added later would break a statement a connection still remembers
_OWN = "#own-agents"


def _counts_for_capacity(row: Mapping[str, Any], exclusions: Mapping[str, int] | None) -> bool:
    if exclusions is None:
        return row["over_at"] is None
    return exclusions.get(row["loan_id"]) != row["revision"]


def incarnation_of(connector: Any) -> str:
    """The server with the sign-in it has now. Another address or a new sign-in is another one."""
    return hashlib.sha256(json.dumps([connector.connector_id, connector.endpoint, connector.credential_mode,
                                      connector.credential_ref]).encode()).hexdigest()


def checked_tools(value: Any) -> dict[str, str]:
    """``{name: fingerprint}`` as the server names its tools; none at all is the level Off.

    A name that can't be shown exactly as it is called is refused: a person would allow something else than they read.
    How many there are of one server is no matter by itself: a yes counts them with those of the others.
    """
    if not isinstance(value, Mapping) or any(
            not isinstance(name, str) or not name.strip() or len(name) > 128 or not name.isprintable() or "`" in name
            or not isinstance(digest, str) or not _DIGEST.fullmatch(digest) for name, digest in value.items()):
        raise ProjectAccountLoanError("project_server_tools_invalid")
    if len(value) > HIGHEST_TOOLS:
        raise ProjectAccountLoanError("project_server_too_many_tools")
    return {name: value[name] for name in sorted(value)}


# another word when what counts as one service changes: then every open record gets its mark anew
_MARKS = "connection-hub.project-server.2"


class ServerMarks:
    """The marks of one project's servers, made with a secret of this deployment."""

    def __init__(self, *, secret: str, project_ref: str) -> None:
        if not secret:
            raise ProjectAccountLoanError("project_servers_not_set_up")
        self._secret, self._project_ref = secret.encode(), project_ref
        self._by = self._hash("which secret")[:16]

    def _hash(self, *said: str) -> str:
        return hmac.new(self._secret, json.dumps([_MARKS, *said]).encode(), hashlib.sha256).hexdigest()

    def of(self, endpoint: str, incarnation: str) -> str:
        """The same server has the same end here, whoever's account it is. A slash at the end makes no other server."""
        return f"{self._start(incarnation)}{self._hash(self._project_ref, endpoint.rstrip('/'))}"

    def _start(self, incarnation: str) -> str:
        return f"{self._by}:{self._hash('incarnation', incarnation)[:16]}:"

    def holds(self, row: Mapping[str, Any]) -> bool:
        return (row["server_mark"] or "").startswith(self._start(row["incarnation"]))

    @staticmethod
    def same(one: str, other: str) -> bool:
        return hmac.compare_digest(_service(one), _service(other))


def _text(value: Any, reason: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 512 or not value.isprintable():
        raise ProjectAccountLoanError(reason)
    return value


class PostgresProjectServerLoans:
    """The records of one application's projects. At most one is open for a project and a server of a lender."""

    def __init__(self, *, pool: Any, tenant: str, project: str, application: str, services: int = MAX_SERVERS,
                 tools: int = MOST_TOOLS, rights: PostgresApplicationRights | None = None) -> None:
        self._pool, self._services, self._tools = pool, services, min(tools, HIGHEST_TOOLS)
        self._rights = rights
        self._application = _text(application, "application_invalid")
        if application.endswith(_OWN):
            raise ProjectAccountLoanError("application_invalid")
        self._names = [application, application + _OWN]   # the project's rows, and those for a lender's own agents
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_server_loan"

    async def _lock_rights(self, connection: Any) -> None:
        if self._rights is not None:
            await self._rights.lock_changes(connection, application=self._application)

    async def _lock_connector(self, connection: Any, owner: str, connector_id: str) -> None:
        await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                 json.dumps([self._table, owner, connector_id]))

    async def _withdraw(self, connection: Any, loan_ids: list[str]) -> None:
        if self._rights is not None and loan_ids:
            await self._rights.withdraw_accounts(connection, application=self._application, account_refs=loan_ids)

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
            # empty is allowed: a version of this app from before writes none
            await connection.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS server_mark TEXT")
            await connection.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT ''")
            # who wrote it last, and when: at a project's account also another admin may
            await connection.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS purpose_by TEXT")
            await connection.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS purpose_at TIMESTAMPTZ")
            # since when the application says that this yes no longer counts, so that it is known while it can't be asked
            await connection.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS over_at TIMESTAMPTZ")
            # by tool a server says itself: the access its yes was given for. Empty for a yes from before (``said_yeses``)
            await connection.execute(
                f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS access_allowed JSONB NOT NULL DEFAULT '{{}}'::jsonb")
            # by tool: whether its owner picked "each time" or "always" (``each_time``). NULL for a yes from before there was a pick
            await connection.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS ways JSONB")
            await connection.execute(
                f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS upload_sites JSONB NOT NULL DEFAULT '[]'::jsonb")
            await connection.execute(f"""
                CREATE UNIQUE INDEX IF NOT EXISTS connection_hub_project_server_loan_open ON {self._table}
                    (application, project_ref, lender_subject, connector_id) WHERE ended_at IS NULL""")
            await connection.execute(f"""
                CREATE INDEX IF NOT EXISTS connection_hub_project_server_loan_lender ON {self._table}
                    (lender_subject, connector_id) WHERE ended_at IS NULL""")

    async def allow(self, *, project_ref: str, lender_subject: str, connector_id: str, incarnation: str,
                    lender_term: str, tools: Any, marks: ServerMarks, endpoint: str, expected_revision: int = 0,
                    own_agents: bool = False, replaces: str = "", named: Collection[str] = (),
                    several: bool = False, purpose: str | None = None, access: Any = None,
                    ways: Mapping[str, Mapping[str, Any]] | None = None,
                    capacity_exclusions: Mapping[str, int] | None = None) -> dict[str, Any]:
        """The lender's own yes: opens the record, or sets the open one.

        ``expected_revision`` is the revision the lender saw, 0 when none was open. The yes replaces what they allowed
        before: exactly what it names is allowed, and counts now, for exactly those agents it was said for. A yes for the
        other kind of agents ends the record and opens a new one, so nobody finds the uses of one kind under the other.
        ``replaces``, a record of another server or account in this project, ends in the same step.

        One account at a time counts for a server: every other open record of it for the same agents ends too, all of them
        found here, under the lock. ``named`` are those the lender was told of; one more is a refusal
        (``project_servers_moved``), and so is one of which nobody can say which server it is for (``project_server_unmarked``).
        With ``several`` the accounts of one service stand side by side: none ends another. The caller says where that holds.
        ``purpose`` is what the lender writes about this account; None leaves what stands there, but words for
        a person's own agents never go over to the project by themselves. ``access`` is what each tool a server says itself
        asked for when the lender said yes. ``ways`` is the pick for each tool, "each time" or "always"; None: there was none.
        ``capacity_exclusions`` names the revisions whose standing the caller has just confirmed ended. A changed row counts.
        """
        wanted, access = checked_tools(tools), checked_tools(access or {})
        if not set(access) <= set(wanted):
            raise ProjectAccountLoanError("project_server_tools_invalid")
        if ways is not None and {name: one.get("digest") for name, one in ways.items()} != wanted:
            raise ProjectAccountLoanError("project_server_always_invalid")
        picked = None if ways is None else json.dumps(ways)
        purpose = checked_purpose(purpose) if purpose is not None else None
        if not wanted:
            raise ProjectAccountLoanError("project_server_tools_required")
        if type(own_agents) is not bool:
            raise ProjectAccountLoanError("project_server_invalid")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ProjectAccountLoanError("project_account_revision_invalid")
        key = (_text(project_ref, "project_ref_invalid"), _text(lender_subject, "lender_invalid"),
               _text(connector_id, "project_server_invalid"))
        _text(incarnation, "project_server_invalid"), _text(lender_term, "lender_term_required")
        application = self._names[own_agents]
        async with self._pool.acquire() as connection, connection.transaction():
            await self._lock_connector(connection, lender_subject, connector_id)
            await self._lock_rights(connection)
            # one lock for the project: two servers allowed at once are counted one after the other
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                     json.dumps([self._table, self._application, project_ref]))
            row = await connection.fetchrow(
                f"""SELECT {_SHOWN} FROM {self._table} WHERE project_ref=$1 AND lender_subject=$2 AND connector_id=$3
                        AND application=ANY($4) AND ended_at IS NULL ORDER BY application=$5 DESC LIMIT 1 FOR UPDATE""",
                *key, self._names, application)
            if expected_revision != (row["revision"] if row else 0):
                raise ProjectAccountLoanError("project_account_revision_conflict")
            mark = marks.of(endpoint, incarnation)
            twins = set() if several else await self._twins(
                connection, marks, mark, project_ref=project_ref, lender_subject=lender_subject,
                connector_id=connector_id, own_agents=own_agents, besides=(replaces,))
            if not twins <= {replaces, *named}:
                raise ProjectAccountLoanError("project_servers_moved")
            ends = sorted({replaces, *twins} - {"", row["loan_id"] if row else ""})
            withdrawn = []
            if ends:
                withdrawn = await connection.fetch(
                    f"""UPDATE {self._table} SET ended_at=NOW(), ended_by=$3, revision=revision+1,
                               end_reason=CASE WHEN lender_subject=$3 THEN $4 ELSE $5 END
                        WHERE project_ref=$1 AND loan_id=ANY($2::text[]) AND application=ANY($6) AND ended_at IS NULL
                        RETURNING loan_id""",
                    project_ref, ends, lender_subject, END_LENDER, END_ADMIN, self._names)
            beside = await self._beside(connection, project_ref=project_ref, lender_subject=lender_subject,
                                        connector_id=connector_id, own_agents=own_agents,
                                        capacity_exclusions=capacity_exclusions)
            if row is None or row["application"] != application or not _counts_for_capacity(row, capacity_exclusions):
                # what one agent finds at most: the project's services, and as many of its own person's
                if len(beside.keys() | {_service(mark)}) > self._services:
                    raise ProjectAccountLoanError("project_server_limit_reached")
                if several and await self._accounts(connection, mark, *key, capacity_exclusions) >= MOST_ACCOUNTS:
                    raise ProjectAccountLoanError("project_server_accounts_limit_reached")
            if _count(beside, _service(mark), wanted) > self._tools:
                raise ProjectAccountLoanError("project_server_too_many_tools")
            other_agents = await connection.fetch(
                f"""UPDATE {self._table} SET ended_at=NOW(), ended_by=$2, end_reason=$6, revision=revision+1
                    WHERE project_ref=$1 AND lender_subject=$2 AND connector_id=$3 AND application=ANY($4)
                      AND application<>$5 AND ended_at IS NULL RETURNING loan_id""", *key, self._names, application, END_LENDER)
            await self._withdraw(connection, [ended["loan_id"] for ended in (*withdrawn, *other_agents)])
            if row is None or row["application"] != application:
                said = purpose if purpose is not None else kept_purpose(row and _view(row), own_agents)
                return _view(await connection.fetchrow(
                    f"""INSERT INTO {self._table} (loan_id, project_ref, lender_subject, connector_id, incarnation,
                               tools_allowed, tools, changed_by, application, lender_term, server_mark, purpose,
                               purpose_by, purpose_at, access_allowed, ways)
                        VALUES ($1,$2,$3,$4,$5,($6::text)::jsonb,($6::text)::jsonb,$3,$7,$8,$9,$10,
                                CASE WHEN $10<>'' THEN $3 END, CASE WHEN $10<>'' THEN NOW() END, ($11::text)::jsonb,
                                ($12::text)::jsonb)
                        RETURNING {_SHOWN}""",
                    uuid.uuid4().hex, *key, incarnation, json.dumps(wanted), application, lender_term, mark, said,
                    json.dumps(access), picked))
            previous_ways = _ways(row["ways"]) or {}
            if (row["incarnation"] != incarnation or row["lender_term"] != lender_term
                    or not _tools(row["tools"]).items() <= wanted.items()
                    or _tools(row["access_allowed"]) != access
                    or any(one.get("always") is True and (ways or {}).get(name, {}).get("always") is not True
                           for name, one in previous_ways.items())):
                await self._withdraw(connection, [row["loan_id"]])
            return _view(await connection.fetchrow(
                f"""UPDATE {self._table} SET incarnation=$2, tools_allowed=($3::text)::jsonb, tools=($3::text)::jsonb,
                           revision=revision+1, changed_at=NOW(), changed_by=$4, lender_term=$5, sign_in_refused_at=NULL, over_at=NULL,
                           server_mark=$6, purpose=COALESCE($7,purpose), access_allowed=($8::text)::jsonb, ways=($9::text)::jsonb,
                           purpose_by=CASE WHEN COALESCE($7,purpose)<>purpose THEN $4 ELSE purpose_by END,
                           purpose_at=CASE WHEN COALESCE($7,purpose)<>purpose THEN NOW() ELSE purpose_at END
                    WHERE loan_id=$1 RETURNING {_SHOWN}""",
                row["loan_id"], incarnation, json.dumps(wanted), key[1], lender_term, mark, purpose,
                json.dumps(access), picked))

    async def _accounts(self, connection: Any, mark: str, project_ref: str, lender_subject: str, connector_id: str,
                        capacity_exclusions: Mapping[str, int] | None) -> int:
        """How many other accounts of this service the person has in this project, for whichever agents."""
        rows = await connection.fetch(
            f"""SELECT connector_id, server_mark, loan_id, revision, over_at FROM {self._table}
                    WHERE project_ref=$1 AND lender_subject=$2 AND connector_id<>$3 AND application=ANY($4) AND ended_at IS NULL""",
            project_ref, lender_subject, connector_id, self._names)
        return len({row["connector_id"] for row in rows if _counts_for_capacity(row, capacity_exclusions)
                    and ServerMarks.same(row["server_mark"] or "", mark)})

    async def _beside(self, connection: Any, *, project_ref: str, lender_subject: str, connector_id: str,
                      own_agents: bool, besides: Collection[str] = (),
                      capacity_exclusions: Mapping[str, int] | None = None) -> dict[str, set[str]]:
        """What the same agents find beside this record: each service with its tools, each once for all its accounts.

        What was allowed counts while set lower. The room display uses the last known standing. An admission supplies
        fresh standing for the marked rows because a reopened project can make an old yes count again.
        """
        rows = await connection.fetch(
            f"""SELECT loan_id, server_mark, tools_allowed, revision, over_at FROM {self._table}
                WHERE application=$1 AND project_ref=$2 AND ended_at IS NULL AND (NOT $3 OR lender_subject=$4)
                  AND NOT (lender_subject=$4 AND connector_id=$5) AND loan_id<>ALL($6::text[])""",
            self._names[own_agents], project_ref, own_agents, lender_subject, connector_id, list(besides))
        found: dict[str, set[str]] = {}
        for row in rows:
            if _counts_for_capacity(row, capacity_exclusions):
                found.setdefault(_service(row["server_mark"]) or row["loan_id"], set()).update(_tools(row["tools_allowed"]))
        return found

    async def fits(self, *, tools: Collection[str], marks: ServerMarks, endpoint: str, **about: Any) -> bool:
        """Whether a yes for these tools leaves an agent's list short enough. The yes counts again."""
        async with self._pool.acquire() as connection:
            beside = await self._beside(connection, **about)
        return _count(beside, _service(marks.of(endpoint, "")), tools) <= self._tools

    async def room(self, project_ref: str, *, own_of: str = "") -> dict[str, dict[str, int]]:
        """How many services and tools the project uses for everybody, or ``own_of`` for their own agents there, and how many
        there may be. Counted as a yes counts them."""
        async with self._pool.acquire() as connection:
            held = await self._beside(connection, project_ref=project_ref, lender_subject=own_of, connector_id="",
                                      own_agents=bool(own_of))
        return {"services": {"used": len(held), "most": self._services},
                "tools": {"used": sum(map(len, held.values())), "most": self._tools}}

    async def _twins(self, connection: Any, marks: ServerMarks, mark: str, *, project_ref: str, lender_subject: str,
                     connector_id: str, own_agents: bool, besides: Collection[str] = ()) -> set[str]:
        """The other open records of this server for the same agents: everybody's shared ones, or this person's own."""
        rows = await connection.fetch(
            f"""SELECT loan_id, incarnation, server_mark FROM {self._table}
                WHERE project_ref=$1 AND application=$2 AND ended_at IS NULL AND (NOT $3 OR lender_subject=$4)
                  AND NOT (lender_subject=$4 AND connector_id=$5) AND loan_id<>ALL($6::text[])""",
            project_ref, self._names[own_agents], own_agents, lender_subject, connector_id, list(besides))
        if not all(map(marks.holds, rows)):
            raise ProjectAccountLoanError("project_server_unmarked")
        return {row["loan_id"] for row in rows if marks.same(row["server_mark"], mark)}

    async def would_end(self, *, project_ref: str, lender_subject: str, connector_id: str, own_agents: bool,
                        marks: ServerMarks, endpoint: str, besides: Collection[str] = (), several: bool = False) -> set[str]:
        """What a yes for this server would end now, for the page. The yes looks again."""
        if several:
            return set()
        async with self._pool.acquire() as connection:
            return await self._twins(connection, marks, marks.of(endpoint, ""), project_ref=project_ref,
                                     lender_subject=lender_subject, connector_id=connector_id, own_agents=own_agents,
                                     besides=besides)

    async def unmarked(self, project_ref: str, marks: ServerMarks) -> list[dict[str, Any]]:
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"SELECT {_SHOWN}, server_mark FROM {self._table} WHERE application=ANY($1) AND project_ref=$2 AND ended_at IS NULL",
                self._names, project_ref)
        return [_view(row) for row in rows if not marks.holds(row)]

    async def mark(self, *, loan_id: str, incarnation: str, marks: ServerMarks, endpoint: str) -> None:
        """Say of an open record which server it is for, while it is still the same one. No change of it: no new revision."""
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""UPDATE {self._table} SET server_mark=$3
                    WHERE loan_id=$1 AND incarnation=$2 AND application=ANY($4) AND ended_at IS NULL""",
                loan_id, incarnation, marks.of(endpoint, incarnation), self._names)

    async def goes_over(self, loan: Mapping[str, Any], over: Mapping[str, str]) -> dict[str, Any] | None:
        """Bind the yes to these tools to their access too (``said_yeses``), where the record still holds the yes that was read
        and none of it is bound yet. No change of it: no new revision, no other date. None when it isn't the same record any more."""
        over = checked_tools(over)
        async with self._pool.acquire() as connection, connection.transaction():
            row = await self._row(connection, loan["project_ref"], loan["loan_id"], "FOR UPDATE")
            if row is None or row["ended_at"] is not None or row["incarnation"] != loan["incarnation"]:
                return None
            allowed, before = _tools(row["tools_allowed"]), loan["tools_allowed"]
            same = {tool: digest for tool, digest in over.items() if tool in allowed and allowed[tool] == before.get(tool)}
            return _view(await connection.fetchrow(
                f"""UPDATE {self._table} SET access_allowed=($2::text)::jsonb WHERE loan_id=$1 RETURNING {_SHOWN}""",
                loan["loan_id"], json.dumps({**same, **_tools(row["access_allowed"])})))

    async def set_tools(self, *, project_ref: str, loan_id: str, tools: Any, changed_by: str,
                        expected_revision: int) -> dict[str, Any]:
        """Set what counts now, within what the lender allowed. More than that needs the lender's own yes.

        The lender's own change is also the new limit, so nobody else brings back what they took out. It is written
        even when it changes nothing now: somebody else may have lowered it before them.
        """
        wanted = checked_tools(tools)
        _text(changed_by, "changed_by_invalid")
        async with self._pool.acquire() as connection, connection.transaction():
            await self._lock_rights(connection)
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
            if not _tools(row["tools"]).items() <= wanted.items():
                await self._withdraw(connection, [loan_id])
            return _view(await connection.fetchrow(
                f"""UPDATE {self._table} SET tools=($2::text)::jsonb, tools_allowed=($3::text)::jsonb,
                           revision=revision+1, changed_at=NOW(), changed_by=$4
                    WHERE loan_id=$1 RETURNING {_SHOWN}""", loan_id, json.dumps(wanted), json.dumps(allowed), changed_by))

    async def end(self, *, project_ref: str, loan_id: str, ended_by: str, reason: str) -> dict[str, Any]:
        """End one record. Ended already: the first end stays as it is."""
        if reason not in END_REASONS:
            raise ProjectAccountLoanError("project_account_end_reason_invalid")
        _text(ended_by, "ended_by_invalid")
        async with self._pool.acquire() as connection, connection.transaction():
            await self._lock_rights(connection)
            ended = await connection.fetchval(
                f"""UPDATE {self._table} SET ended_at=NOW(), ended_by=$3, end_reason=$4, revision=revision+1
                    WHERE project_ref=$1 AND loan_id=$2 AND application=ANY($5) AND ended_at IS NULL RETURNING loan_id""",
                project_ref, loan_id, ended_by, reason, self._names)
            if ended is not None:
                await self._withdraw(connection, [ended])
            row = await self._row(connection, project_ref, loan_id)
        if row is None:
            raise ProjectAccountLoanError("project_account_loan_not_found")
        return _view(row)

    async def describe(self, *, project_ref: str, loan_id: str, purpose: str, changed_by: str,
                       expected_revision: int) -> dict[str, Any]:
        """Set what is written about the account. No change of what is allowed: no new revision."""
        text = checked_purpose(purpose)
        _text(changed_by, "changed_by_invalid")
        async with self._pool.acquire() as connection, connection.transaction():
            saved = await connection.fetchrow(
                f"""UPDATE {self._table} SET purpose=$5, purpose_by=CASE WHEN purpose<>$5 THEN $6 ELSE purpose_by END,
                           purpose_at=CASE WHEN purpose<>$5 THEN NOW() ELSE purpose_at END
                    WHERE project_ref=$1 AND loan_id=$2 AND application=ANY($3) AND revision=$4 AND ended_at IS NULL
                    RETURNING {_SHOWN}""", project_ref, loan_id, self._names, expected_revision, text, changed_by)
        if saved is None:
            raise ProjectAccountLoanError("project_account_revision_conflict")
        return _view(saved)

    async def each_time_again(self, *, project_ref: str, loan_id: str, tools: Collection[str], changed_by: str,
                              expected_revision: int) -> dict[str, Any]:
        """These tools ask each time from now on, whatever was picked. Nothing brings the earlier pick back but another yes."""
        _text(changed_by, "changed_by_invalid")
        async with self._pool.acquire() as connection, connection.transaction():
            await self._lock_rights(connection)
            row = await self._row(connection, project_ref, loan_id, "FOR UPDATE")
            if row is None or row["ended_at"] is not None:
                raise ProjectAccountLoanError("project_account_loan_not_found")
            if row["revision"] != expected_revision:
                raise ProjectAccountLoanError("project_account_revision_conflict")
            previous = _ways(row["ways"]) or {}
            ways = {name: {**{key: value for key, value in one.items() if key != "tick"}, "always": False} if name in tools else one
                    for name, one in previous.items()}
            if any(previous[name].get("always") is True for name in previous.keys() & tools):
                await self._withdraw(connection, [loan_id])
            saved = await connection.fetchrow(
                f"""UPDATE {self._table} SET ways=($2::text)::jsonb, revision=revision+1, changed_at=NOW(), changed_by=$3
                    WHERE loan_id=$1 RETURNING {_SHOWN}""", loan_id, json.dumps(ways), changed_by)
        return _view(saved)

    async def say_over(self, loan: Mapping[str, Any], over: bool) -> None:
        """Keep what the application said of exactly this yes. Not a change of the record: no new revision."""
        if bool(loan.get("over_at")) is over:
            return
        async with self._pool.acquire() as connection, connection.transaction():
            await self._lock_rights(connection)
            changed = await connection.fetchval(
                f"""UPDATE {self._table} SET over_at=CASE WHEN $3 THEN NOW() END
                    WHERE loan_id=$1 AND lender_term=$2 AND application=ANY($4) AND ended_at IS NULL
                      AND (over_at IS NOT NULL) <> $3 RETURNING loan_id""",
                loan["loan_id"], loan["lender_term"], over, self._names)
            if over and changed is not None:
                await self._withdraw(connection, [changed])

    async def sign_in_refused(self, *, loan_id: str, incarnation: str, refused: bool) -> None:
        """Whether the server took the lender's sign-in when it was last asked. Not a change of the record: no new revision."""
        async with self._pool.acquire() as connection, connection.transaction():
            await self._lock_rights(connection)
            changed = await connection.fetchval(
                f"""UPDATE {self._table} SET sign_in_refused_at=CASE WHEN $3 THEN NOW() END
                    WHERE loan_id=$1 AND incarnation=$2 AND application=ANY($4) AND ended_at IS NULL
                      AND (sign_in_refused_at IS NOT NULL) <> $3 RETURNING loan_id""", loan_id, incarnation, refused, self._names)
            if refused and changed is not None:
                await self._withdraw(connection, [changed])

    async def end_server(self, *, lender_subject: str, connector_id: str, ended_by: str) -> int:
        """Its owner removes the server: its records end in every project of every application."""
        _text(ended_by, "ended_by_invalid")
        where = "lender_subject=$1 AND connector_id=$2 AND ended_at IS NULL"
        async with self._pool.acquire() as connection, connection.transaction():
            await self._lock_connector(connection, lender_subject, connector_id)
            query = f"""UPDATE {self._table} SET ended_at=NOW(), ended_by=$3, end_reason=$4, revision=revision+1
                         WHERE {where}"""
            if self._rights is None:
                return len(await connection.fetch(query + " RETURNING loan_id", lender_subject, connector_id,
                                                  ended_by, END_ACCOUNT))
            names = await connection.fetch(f"SELECT DISTINCT application FROM {self._table} WHERE {where}",
                                           lender_subject, connector_id)
            applications = {name["application"].removesuffix(_OWN) for name in names} | {self._application}
            ordered = sorted(applications)
            for application in ordered:
                await self._rights.lock_changes(connection, application=application)
            rows = await connection.fetch(
                query + " AND application=ANY($5) RETURNING loan_id, application",
                lender_subject, connector_id, ended_by, END_ACCOUNT,
                [name for application in ordered for name in (application, application + _OWN)])
            for application in ordered:
                own_ids = [row["loan_id"] for row in rows if row["application"].removesuffix(_OWN) == application]
                if own_ids:
                    await self._rights.withdraw_accounts(connection, application=application, account_refs=own_ids)
            return len(rows)

    async def read(self, *, project_ref: str, loan_id: str, connection: Any = None) -> dict[str, Any] | None:
        """One record of this project, optionally using the caller's authority transaction."""
        if connection is None:
            async with self._pool.acquire() as own:
                row = await self._row(own, project_ref, loan_id)
        else:
            row = await self._row(connection, project_ref, loan_id)
        return _view(row) if row is not None else None

    async def open_in_project(self, project_ref: str) -> list[dict[str, Any]]:
        return await self._open("application=ANY($1) AND project_ref=$2", self._names, project_ref)

    async def open_of_lender(self, lender_subject: str) -> list[dict[str, Any]]:
        """Every project that may use a server of this person, for their own list."""
        return await self._open("lender_subject=$1", lender_subject)

    async def _open(self, where: str, *values: Any) -> list[dict[str, Any]]:
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"SELECT {_SHOWN} FROM {self._table} WHERE {where} AND ended_at IS NULL ORDER BY opened_at, loan_id", *values)
        return [_view(row) for row in rows]

    async def _row(self, connection: Any, project_ref: str, loan_id: str, lock: str = "") -> Any:
        return await connection.fetchrow(
            f"SELECT {_SHOWN} FROM {self._table} WHERE project_ref=$1 AND loan_id=$2 AND application=ANY($3) {lock}",
            project_ref, loan_id, self._names)


def kept_purpose(before: Mapping[str, Any] | None, own_agents: bool) -> str:
    """What stands there after a yes that says nothing of it. A person wrote it for their own agents: others don't get it."""
    return before["purpose"] if before and (own_agents or not before["own_agents"]) else ""


def _service(mark: str | None) -> str:
    """The part of a mark that is the same for every account of one service. "" for a record without one."""
    return (mark or "").rsplit(":", 1)[-1]


def _count(beside: Mapping[str, set[str]], service: str, tools: Collection[str]) -> int:
    """How many tools an agent finds with these of one service beside the others."""
    return sum(len(held) for name, held in beside.items() if name != service) + len(beside.get(service, set()) | set(tools))


def _tools(value: Any) -> dict[str, str]:
    return dict(json.loads(value) if isinstance(value, str) else value)


def _ways(value: Any) -> dict[str, dict[str, Any]] | None:
    """What can't be read is no pick, so it asks."""
    if value is None:
        return None
    found = json.loads(value) if isinstance(value, str) else value
    return {name: dict(one) for name, one in found.items() if isinstance(one, Mapping)} if isinstance(found, Mapping) else {}


def _view(row: Mapping[str, Any]) -> dict[str, Any]:
    view = {name: row[name] for name in _COLUMNS}
    view["tools_allowed"], view["tools"] = _tools(row["tools_allowed"]), _tools(row["tools"])
    view["access_allowed"], view["ways"] = _tools(row["access_allowed"]), _ways(row["ways"])
    view["application"], view["own_agents"] = row["application"].removesuffix(_OWN), row["application"].endswith(_OWN)
    return view


__all__ = ["HIGHEST_TOOLS", "MAX_SERVERS", "MOST_ACCOUNTS", "MOST_TOOLS", "PostgresProjectServerLoans", "ServerMarks", "checked_tools", "incarnation_of",
           "kept_purpose"]
