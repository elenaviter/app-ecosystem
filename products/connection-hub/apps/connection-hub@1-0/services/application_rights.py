# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Durable holders and withdrawals for access bound to an application connection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from connection_hub.delegated_credentials.admission import (
    DEFAULT_MAX_CLOCK_SKEW_SECONDS, AdmissionRequest, ServiceProof, verify_admission_request,
)
from connection_hub.hub.authenticator_store import schema_for_scope
from .files_beside import checked as checked_files
from .project_account_use import ProjectAccountRefused

OPERATION = "application_rights_changed"
PEER_CALLERS_CONFIG = "connections.project_accounts.rights_change_peer_callers"
PROTOCOL = "connection-hub.application-rights-changed.v1"
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
_MISSING_REPORTS = "reports_may_be_missing"
_MISSING_REPORTS_PREFIX = "missing:"
LOGGER = logging.getLogger("kdcube.connection_hub.application_rights")
LATE_REPORT_DAYS = 30
TOO_EARLY = "project_permit_calls_report_too_early"
EMPTY_OUTCOME_WAIT_SECONDS = 180   # Covers the Core's 153-second continuity recovery.


def _admission_request(bundle_id: str, request: Mapping[str, Any]) -> AdmissionRequest:
    text = json.dumps(dict(request), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return AdmissionRequest(
        resource=bundle_id, operation=OPERATION, invocation_id=request["request_id"],
        request_digest=hashlib.sha256(text.encode()).hexdigest(), approval_context={"protocol": PROTOCOL},
    )


async def receive_changes(
    payload: Mapping[str, Any], *, store: PostgresApplicationRights, application: str,
    signer_id: str, bundle_id: str, tenant: str, project: str, secret: str | bytes, now: int | None = None,
    claim_nonce: Callable[..., Awaitable[bool]],
) -> dict[str, Any]:
    """Verify a configured application's notice before acknowledging its durable rows."""
    request, proof = payload.get("request"), payload.get("service_proof")
    if not application or not signer_id or not secret or not isinstance(proof, Mapping) or proof.get("service_id") != signer_id:
        return {"ok": False, "error": {"code": "application_rights_proof_invalid"}}
    if (
        not isinstance(request, Mapping)
        or set(request) != {"request_id", "tenant", "project", "changes"}
        or request["tenant"] != tenant
        or request["project"] != project
        or not isinstance(request["request_id"], str)
        or not _REQUEST_ID.fullmatch(request["request_id"])
    ):
        return {"ok": False, "error": {"code": "application_rights_request_invalid"}}
    try:
        changes, refused = _read_changes(request["changes"])
    except ValueError:
        return {"ok": False, "error": {"code": "application_rights_changes_invalid"}}
    fields = ("service_id", "nonce", "signature")
    timestamp = proof.get("timestamp")
    if any(not isinstance(proof.get(field), str) for field in fields) or type(timestamp) not in (int, str):
        return {"ok": False, "error": {"code": "application_rights_proof_invalid"}}
    checked = verify_admission_request(
        secret=secret, proof=ServiceProof(timestamp=str(timestamp), **{field: proof[field] for field in fields}), now=now,
        delegated_token=f"{PROTOCOL}:{request['request_id']}", request=_admission_request(bundle_id, request),
    )
    if not checked.allowed:
        return {"ok": False, "error": {"code": "application_rights_proof_invalid"}}
    # A proof can first arrive at the early edge of its clock window.
    if not await claim_nonce(service_id=signer_id, nonce=proof["nonce"], ttl_seconds=2 * DEFAULT_MAX_CLOCK_SKEW_SECONDS + 1):
        return {"ok": False, "error": {"code": "application_rights_proof_replayed"}}
    confirmed = await store.announce(application=application, changes=changes) if changes else []
    return {"ok": True, "confirmed": confirmed, **({"refused": refused} if refused else {})}


@dataclass(frozen=True)
class RightChange:
    id: str
    scope_ref: str
    subject: str


def _read_changes(raw: Any) -> tuple[list[RightChange], list[str]]:
    """Validate a whole batch before acknowledging any of its rows."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 200:
        raise ValueError("application_rights_changes_invalid")
    changes, refused = [], []
    for row in raw:
        if not isinstance(row, dict) or set(row) != {"id", "scope_ref", "subject"}:
            raise ValueError("application_rights_change_invalid")
        for value in row.values():
            if not isinstance(value, str) or len(value) > 512 or (
                value and (value.strip() != value or not value.isprintable())
            ):
                raise ValueError("application_rights_change_invalid")
        if not row["id"]:
            raise ValueError("application_rights_change_invalid")
        if row["scope_ref"] or row["subject"]:
            changes.append(RightChange(**row))
        else:
            refused.append(row["id"])
    return changes, refused


@dataclass(frozen=True)
class RightGrant:
    right: str
    number: int


@dataclass(frozen=True)
class IssuanceSettings:
    generation: int
    owner: bool
    teammates: bool

    @classmethod
    def read(cls, value: Any) -> IssuanceSettings | None:
        if (
            not isinstance(value, Mapping) or type(value.get("generation")) is not int
            or not 0 < value["generation"] <= 2**63 - 1
            or type(value.get("owner")) is not bool or type(value.get("teammates")) is not bool
        ):
            return None
        return cls(value["generation"], value["owner"], value["teammates"])


@dataclass(frozen=True)
class CallUse:
    call: str
    tool: str
    at: datetime
    became: str
    status: int
    files: Sequence[Mapping[str, Any]] = ()


def read_calls(said: Any) -> tuple[str, str, list[CallUse]]:
    """What a machine reports. Without ``report`` it is a late one: the machine started anew and has only what lay on its disk, the
    calls that name files."""
    error = "project_permit_calls_report_invalid"
    if not isinstance(said, Mapping) or set(said) not in ({"id", "report", "calls"}, {"id", "calls"}):
        raise ValueError(error)
    if not all(isinstance(said[key], str) and 0 < len(said[key]) <= 128 for key in ("id", "report") if key in said):
        raise ValueError(error)
    if not isinstance(said["calls"], list) or not 1 <= len(said["calls"]) <= 100:
        raise ValueError(error)
    calls = []
    for row in said["calls"]:
        if (
            not isinstance(row, dict) or set(row) - {"files"} != {"call", "tool", "at", "became", "status"}
            or ("report" not in said and not row.get("files"))
            or not all(isinstance(row[key], str) and 0 < len(row[key]) <= 128 for key in ("call", "tool", "at"))
            or row["call"].startswith(_MISSING_REPORTS_PREFIX)
            or row["became"] not in ("done", "said_no", "not_sent", "unknown")
            or type(row["status"]) is not int or row["status"] not in (0, 401, 403)
        ):
            raise ValueError(error)
        at = datetime.fromisoformat(row["at"])
        if at.tzinfo is None:
            raise ValueError(error)
        try:
            files = checked_files(row.get("files"))
        except ProjectAccountRefused:
            raise ValueError(error) from None
        calls.append(CallUse(**{**row, "at": at, "files": files}))
    return said["id"], said.get("report", ""), calls


class PostgresApplicationRights:
    """Order grants and withdrawals in the same store as application account policy."""

    def __init__(self, *, pool: Any, tenant: str, project: str, new_change: Callable[..., Any] | None = None) -> None:
        self._pool = pool
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._rights = f"{self._schema}.connection_hub_application_right"
        self._holders = f"{self._schema}.connection_hub_application_right_holder"
        self._changes = f"{self._schema}.connection_hub_application_right_change"
        self._receipts = f"{self._schema}.connection_hub_application_right_receipt"
        self._file_changes = f"{self._schema}.connection_hub_application_account_change"
        self._settings = f"{self._schema}.connection_hub_application_right_setting"
        self._usage = f"{self._schema}.connection_hub_application_right_usage"
        self._number = f"{self._schema}.connection_hub_application_right_number"
        self._channel = "hub_rights_" + hashlib.sha256(self._schema.encode()).hexdigest()[:32]
        self._new_change = new_change

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._rights)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE SEQUENCE IF NOT EXISTS {self._number} AS BIGINT CACHE 1 NO CYCLE;
                CREATE TABLE IF NOT EXISTS {self._rights} (
                    id TEXT PRIMARY KEY, application TEXT NOT NULL, scope_ref TEXT NOT NULL,
                    account_ref TEXT NOT NULL, connector_id TEXT NOT NULL, agent_ref TEXT NOT NULL, subject TEXT NOT NULL,
                    owner_subject TEXT NOT NULL, withdrawn_through BIGINT NOT NULL DEFAULT 0,
                    UNIQUE (application, scope_ref, account_ref, agent_ref, subject, owner_subject)
                );
                CREATE TABLE IF NOT EXISTS {self._holders} (
                    number BIGINT PRIMARY KEY, right_id TEXT NOT NULL REFERENCES {self._rights}(id),
                    card TEXT NOT NULL CHECK (card <> ''), expires_at TIMESTAMPTZ NOT NULL, given BOOLEAN,
                    issued_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    permit_id TEXT UNIQUE, report_digest TEXT, policy JSONB
                );
                CREATE INDEX IF NOT EXISTS connection_hub_application_right_holder_right
                    ON {self._holders} (right_id, number);
                CREATE INDEX IF NOT EXISTS connection_hub_application_right_holder_expiry
                    ON {self._holders} (expires_at);
                CREATE TABLE IF NOT EXISTS {self._changes} (
                    number BIGINT PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    deliveries JSONB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS {self._receipts} (
                    application TEXT NOT NULL, change_id TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    PRIMARY KEY (application, change_id)
                );
                CREATE TABLE IF NOT EXISTS {self._file_changes} (
                    application TEXT NOT NULL, owner_subject TEXT NOT NULL, connector_id TEXT NOT NULL,
                    marker TEXT NOT NULL, started_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    PRIMARY KEY (application, owner_subject, connector_id)
                );
                CREATE TABLE IF NOT EXISTS {self._settings} (
                    application TEXT PRIMARY KEY, generation BIGINT NOT NULL,
                    owner BOOLEAN NOT NULL, teammates BOOLEAN NOT NULL
                );
                CREATE TABLE IF NOT EXISTS {self._usage} (
                    card TEXT NOT NULL, call TEXT NOT NULL, permit_id TEXT NOT NULL,
                    right_id TEXT NOT NULL REFERENCES {self._rights}(id),
                    tool TEXT NOT NULL, called_at TIMESTAMPTZ NOT NULL, reported_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    became TEXT NOT NULL, status SMALLINT NOT NULL, refused BOOLEAN NOT NULL, counted BOOLEAN NOT NULL,
                    PRIMARY KEY (card, call)
                );
                ALTER TABLE {self._usage} ADD COLUMN IF NOT EXISTS files TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS late BOOLEAN NOT NULL DEFAULT FALSE;
                CREATE INDEX IF NOT EXISTS connection_hub_application_right_usage_permit
                    ON {self._usage} (permit_id, called_at);
            """)

    async def record_holder(
        self, *, application: str, scope_ref: str, account_ref: str, connector_id: str, agent_ref: str,
        subject: str, owner_subject: str, card: str, expires_at: datetime,
    ) -> RightGrant:
        """Commit a holder and its number before a second policy read."""
        async with self._pool.acquire() as connection, connection.transaction():
            await self._lock_application(connection, application, shared=True)
            await connection.execute(
                f"""DELETE FROM {self._holders} WHERE number IN (
                    SELECT number FROM {self._holders} WHERE permit_id IS NULL
                    AND expires_at < clock_timestamp() - INTERVAL '1 hour'
                    ORDER BY expires_at LIMIT 20 FOR UPDATE SKIP LOCKED)"""
            )
            right = await connection.fetchval(
                f"""INSERT INTO {self._rights} AS existing
                       (id, application, scope_ref, account_ref, connector_id, agent_ref, subject, owner_subject)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                    ON CONFLICT (application, scope_ref, account_ref, agent_ref, subject, owner_subject)
                    DO UPDATE SET id = existing.id WHERE existing.connector_id = EXCLUDED.connector_id
                    RETURNING id""",
                uuid.uuid4().hex, application, scope_ref, account_ref, connector_id, agent_ref, subject, owner_subject,
            )
            if right is None:
                raise ValueError("application_right_holder_changed")
            number = await connection.fetchval(
                f"""INSERT INTO {self._holders} (number, right_id, card, expires_at)
                    VALUES (nextval($1::regclass), $2, $3, $4) RETURNING number""",
                self._number, right, card, expires_at,
            )
        return RightGrant(right=right, number=number)

    async def confirm(
        self, *, application: str, grant: RightGrant, has_live_line: bool,
        still_allowed: Callable[[Any], Awaitable[bool]], permit_id: str | None = None,
        report_digest: str | None = None, policy: Mapping[str, Any] | None = None,
    ) -> bool:
        """Reread current policy using the writer connection while the right is locked."""
        async with self._pool.acquire() as connection, connection.transaction():
            await self._lock_application(connection, application, shared=True)
            right = await connection.fetchrow(
                f"""SELECT withdrawn_through, owner_subject, connector_id, subject<>owner_subject AS teammate FROM {self._rights}
                    WHERE application=$1 AND id=$2 FOR SHARE""",
                application, grant.right,
            )
            if right is None:
                return False
            holder = await connection.fetchrow(
                f"""SELECT given, expires_at > clock_timestamp() AS current FROM {self._holders}
                    WHERE number=$1 AND right_id=$2 FOR UPDATE""",
                grant.number, grant.right,
            )
            if holder is None or holder["given"] is not None:
                return False
            allowed = holder["current"] and has_live_line and grant.number > right["withdrawn_through"]
            if allowed:
                enabled = await connection.fetchval(
                    f"SELECT CASE WHEN $2 THEN teammates ELSE owner END FROM {self._settings} WHERE application=$1",
                    application, right["teammate"],
                )
                marker = await connection.fetchval(
                    f"""SELECT marker FROM {self._file_changes}
                        WHERE application=$1 AND owner_subject=$2 AND connector_id=$3""",
                    application, right["owner_subject"], right["connector_id"],
                )
                allowed = enabled is True and marker is None and await still_allowed(connection)
            return bool(await connection.fetchval(
                f"""UPDATE {self._holders} SET given=$2 AND expires_at > clock_timestamp(),
                        permit_id=$3, report_digest=$4, policy=($5::text)::jsonb
                    WHERE number=$1 RETURNING given""",
                grant.number, bool(allowed), permit_id if allowed else None, report_digest if allowed else None,
                json.dumps(dict(policy)) if allowed and policy is not None else None,
            ))

    async def set_issuance(self, *, application: str, settings: IssuanceSettings | None) -> bool:
        """Publish newer settings and withdraw affected access in the same writer transaction."""
        async with self._pool.acquire() as connection, connection.transaction():
            await self.lock_changes(connection, application=application)
            before = await connection.fetchrow(
                f"SELECT generation, owner, teammates FROM {self._settings} WHERE application=$1 FOR UPDATE", application,
            )
            if settings is None or (before is not None and settings.generation <= before["generation"]):
                matched = settings is not None and (
                    settings.generation, settings.owner, settings.teammates
                ) == (before["generation"], before["owner"], before["teammates"])
                if matched:
                    return True
                if before is not None and (before["owner"] or before["teammates"]):
                    open_count = await connection.fetchval(
                        f"""SELECT count(*) FROM {self._holders} holder
                            JOIN {self._rights} right_row ON right_row.id=holder.right_id
                            WHERE right_row.application=$1 AND holder.given IS DISTINCT FROM FALSE
                                AND holder.expires_at > clock_timestamp() AND holder.number > right_row.withdrawn_through""",
                        application,
                    )
                    LOGGER.error(
                        "[connection-hub.application-rights] missing, stale or conflicting issuance settings; "
                        "%d holders are still open. Switch off with a higher generation.", open_count,
                    )
                return False
            await connection.execute(
                f"""INSERT INTO {self._settings} (application, generation, owner, teammates) VALUES ($1, $2, $3, $4)
                    ON CONFLICT (application) DO UPDATE SET generation=EXCLUDED.generation,
                        owner=EXCLUDED.owner, teammates=EXCLUDED.teammates""",
                application, settings.generation, settings.owner, settings.teammates,
            )
            owner_off = before is not None and before["owner"] and not settings.owner
            teammates_off = before is not None and before["teammates"] and not settings.teammates
            if owner_off or teammates_off:
                matching = await connection.fetch(
                    f"""SELECT id FROM {self._rights} WHERE application=$1
                        AND (CASE WHEN subject=owner_subject THEN $2::boolean ELSE $3::boolean END)
                        ORDER BY id FOR UPDATE""",
                    application, owner_off, teammates_off,
                )
                await self._withdraw(
                    connection, [row["id"] for row in matching], all_rights=not settings.owner and not settings.teammates,
                )
            return True

    async def issuance_enabled(self, *, application: str, teammate: bool) -> bool:
        async with self._pool.acquire() as connection:
            return await connection.fetchval(
                f"SELECT CASE WHEN $2 THEN teammates ELSE owner END FROM {self._settings} WHERE application=$1",
                application, teammate,
            ) is True

    async def report_calls(
        self, *, card: str, permit_id: str, report_digest: str | None, calls: Sequence[CallUse],
        count_reported: Callable[..., Awaitable[int]] | None = None,
    ) -> dict[str, Any] | None:
        """Record authenticated reports once, including attempts outside the permit's tool policy.

        ``report_digest``: None for a late report. The Card proves then whose it is, for as long as ``LATE_REPORT_DAYS``. The first line
        of a call stands, so a late one is taken only when no report with its word can come any more. It names only
        some of the calls, so its lines are marked and never say that nothing is missing before them."""
        async with self._pool.acquire() as connection, connection.transaction():
            holder = await connection.fetchrow(
                f"""SELECT holder.right_id, holder.issued_at, holder.expires_at, holder.policy::text AS policy,
                           right_row.owner_subject, right_row.connector_id, right_row.scope_ref,
                           holder.expires_at > clock_timestamp() - INTERVAL '1 hour' AS still_reports
                    FROM {self._holders} holder JOIN {self._rights} right_row ON right_row.id=holder.right_id
                    WHERE holder.card=$1 AND holder.permit_id=$2 AND holder.given IS TRUE
                        AND CASE WHEN $3::text IS NULL THEN holder.expires_at > clock_timestamp() - INTERVAL '{LATE_REPORT_DAYS} days'
                            ELSE holder.report_digest=$3 AND holder.expires_at > clock_timestamp() - INTERVAL '1 hour' END
                    FOR UPDATE OF holder""",
                card, permit_id, report_digest,
            )
            if holder is None or holder["policy"] is None:
                return None
            if report_digest is None and holder["still_reports"]:
                raise ProjectAccountRefused(TOO_EARLY, retryable=True)
            policy = json.loads(holder["policy"])
            tools = {tool["name"]: tool for tool in policy["tools"]}
            reported_at = await connection.fetchval("SELECT clock_timestamp()")
            any_refused = False
            for call in calls:
                tool = tools.get(call.tool)
                refused = tool is None or not (
                    holder["issued_at"] - timedelta(seconds=5)
                    <= call.at <= min(reported_at + timedelta(seconds=5), holder["expires_at"] + timedelta(seconds=60))
                )
                any_refused |= refused
                files = call.files or (policy.get("first_files") if call.call == policy.get("first_call") else ())
                await connection.execute(
                    f"""INSERT INTO {self._usage}
                            (card, call, permit_id, right_id, tool, called_at, became, status, refused, counted, files, late)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) ON CONFLICT (card, call) DO NOTHING""",
                    card, call.call, permit_id, holder["right_id"], call.tool if tool is not None else "", call.at, call.became,
                    call.status, refused,
                    not refused and call.became != "not_sent" and tool.get("counted") is True,
                    json.dumps([dict(one) for one in files]) if files else "", report_digest is None,
                )
            counted = policy.get("counted")
            answer: dict[str, Any] = {"ok": not any_refused}
            if any_refused:
                answer["error"] = {"code": "project_permit_call_not_allowed"}
            if counted:
                used = await connection.fetchval(
                    f"SELECT count(*) FROM {self._usage} WHERE permit_id=$1 AND counted", permit_id,
                )
                answer["counted"] = {"left": max(0, counted["left"] - used), "until": counted["until"]}
                recorded = await connection.fetch(
                    f"""SELECT call, called_at FROM {self._usage} WHERE permit_id=$1 AND card=$2 AND counted
                        AND call=ANY($3::text[]) AND call<>$4""",
                    permit_id, card, [call.call for call in calls], policy.get("first_counted", ""),
                )
        if counted and count_reported is not None:
            remaining = await count_reported(
                owner=holder["owner_subject"], connector=holder["connector_id"], scope=holder["scope_ref"],
                card=card, limits=policy["limits"], recorded=recorded,
            )
            answer["counted"]["left"] = min(answer["counted"]["left"], remaining)
        return answer

    async def ending_accounts(self, *, application: str, owner: str, project_ref: str) -> list[dict[str, Any]]:
        """List the lender's accounts with a withdrawal still in delivery."""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT DISTINCT r.account_ref AS loan_id, r.scope_ref AS project_ref, r.connector_id
                    FROM {self._rights} r JOIN {self._holders} h ON h.right_id=r.id
                    JOIN {self._changes} c ON h.number<c.number AND c.number<=r.withdrawn_through
                    CROSS JOIN LATERAL jsonb_array_elements(c.deliveries) target
                    WHERE r.application=$1 AND r.owner_subject=$2 AND ($3='' OR r.scope_ref=$3)
                        AND h.given IS DISTINCT FROM FALSE AND target->>'card'=h.card
                        AND target->>'settled' IS DISTINCT FROM 'true'
                        AND (COALESCE(target->'right_ids', target->'change'->'rights') ? r.id
                            OR (NOT (target ? 'right_ids') AND target->'change'->>'rights'='all'))
                    ORDER BY r.scope_ref, r.account_ref""",
                application, owner, project_ref,
            )
        return [{**dict(row), "ending_on_machines": True} for row in rows]

    async def read_uses(self, *, application: str, owner: str, project_ref: str, loan_id: str) -> list[dict[str, Any]]:
        """Read reported calls and bounded periods for which no final report is known."""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"""WITH held AS (
                        SELECT h.*, r.subject, r.agent_ref FROM {self._rights} r
                        JOIN {self._holders} h ON h.right_id=r.id AND h.permit_id IS NOT NULL
                        WHERE r.application=$1 AND r.owner_subject=$2 AND r.scope_ref=$3 AND r.account_ref=$4
                    ), use_rows AS (
                        SELECT h.card AS access_id, h.policy->>'client_id' AS client_id, h.subject AS person,
                            h.agent_ref AS agent, h.policy->>'machine' AS machine, u.tool AS operation,
                            CASE WHEN u.counted THEN 'outside_server_tool_unasked' ELSE 'outside_server_tool' END AS right_name,
                            CASE WHEN u.refused THEN 'project_permit_call_not_allowed' ELSE '' END AS refused,
                            u.became, u.called_at AS at, u.status, NULL::timestamptz AS since,
                            CASE WHEN u.call=h.policy->>'first_call' AND NOT u.refused THEN h.permit_id END AS replaces, u.files
                        FROM held h JOIN {self._usage} u USING (permit_id)
                        WHERE u.became<>$5
                    ), gaps AS (
                        SELECT h.card AS access_id, h.policy->>'client_id' AS client_id, h.subject AS person,
                            h.agent_ref AS agent, h.policy->>'machine' AS machine, '' AS operation,
                            '' AS right_name, '' AS refused, $5 AS became,
                            COALESCE(marker.called_at, h.expires_at) AS at, 0 AS status,
                            COALESCE((SELECT max(u.called_at) FROM {self._usage} u
                                WHERE u.permit_id=h.permit_id AND u.became<>$5 AND NOT u.refused AND NOT u.late
                                    AND u.called_at<=COALESCE(marker.called_at, h.expires_at)), h.issued_at) AS since,
                            NULL::text AS replaces, '' AS files
                        FROM held h LEFT JOIN {self._usage} marker
                            ON marker.permit_id=h.permit_id AND marker.became=$5
                        WHERE marker.called_at IS NOT NULL OR h.expires_at<=clock_timestamp()
                    )
                    SELECT * FROM use_rows
                    UNION ALL SELECT * FROM gaps WHERE since<at
                    ORDER BY at DESC LIMIT 100""",
                application, owner, project_ref, loan_id, _MISSING_REPORTS,
            )
        return [{name: json.loads(value) if name == "files" else value for name, value in dict(row).items()
                 if name != "files" or value} for row in rows]

    async def announce(self, *, application: str, changes: Sequence[RightChange]) -> list[str]:
        """Record each authenticated application's change in the withdrawal transaction."""
        for change in changes:
            if not (change.scope_ref or change.subject):
                raise ValueError("application_rights_change_invalid")
            async with self._pool.acquire() as connection, connection.transaction():
                await self.lock_changes(connection, application=application)
                first = await connection.fetchval(
                    f"""INSERT INTO {self._receipts} (application, change_id) VALUES ($1, $2)
                        ON CONFLICT DO NOTHING RETURNING TRUE""",
                    application, change.id,
                )
                if not first:
                    continue
                matching = await connection.fetch(
                    f"""SELECT id FROM {self._rights} WHERE application=$1
                        AND ($2='' OR scope_ref=$2)
                        AND ($3='' OR subject=$3 OR owner_subject=$3)
                        ORDER BY id FOR UPDATE""",
                    application, change.scope_ref, change.subject,
                )
                await self._withdraw(connection, [row["id"] for row in matching])
        return [change.id for change in changes]

    async def lock_changes(self, connection: Any, *, application: str) -> None:
        """Take this before the account store locks any rows in the mutation transaction."""
        await self._lock_application(connection, application, shared=False)

    async def withdraw_accounts(
        self, connection: Any, *, application: str, account_refs: Sequence[str],
    ) -> None:
        """Withdraw only the named loan IDs, in the same transaction that changes them."""
        matching = await connection.fetch(
            f"""SELECT id FROM {self._rights} WHERE application=$1 AND account_ref=ANY($2::text[])
                ORDER BY id FOR UPDATE""",
            application, list(account_refs),
        )
        if matching:
            await self._withdraw(connection, [row["id"] for row in matching])

    async def withdraw_connector(
        self, connection: Any, *, application: str, owner_subject: str, connector_id: str,
    ) -> None:
        """Withdraw rights across scopes when their underlying connector changes."""
        matching = await connection.fetch(
            f"""SELECT id FROM {self._rights} WHERE application=$1 AND owner_subject=$2 AND connector_id=$3
                ORDER BY id FOR UPDATE""",
            application, owner_subject, connector_id,
        )
        if matching:
            await self._withdraw(connection, [row["id"] for row in matching])

    async def _withdraw(self, connection: Any, right_ids: list[str], *, all_rights: bool = False) -> None:
        number = await connection.fetchval("SELECT nextval($1::regclass)", self._number)
        await connection.execute(
            f"UPDATE {self._rights} SET withdrawn_through=$2 WHERE id=ANY($1::text[])", right_ids, number,
        )
        holders = await connection.fetch(
            f"""SELECT card, array_agg(DISTINCT right_id ORDER BY right_id) AS rights
                FROM {self._holders} WHERE right_id=ANY($1::text[]) AND number < $2
                    AND given IS DISTINCT FROM FALSE AND expires_at > clock_timestamp()
                GROUP BY card ORDER BY card""",
            right_ids, number,
        )
        deliveries = []
        for row in holders:
            groups = ["all"] if all_rights else [row["rights"][offset:offset + 100] for offset in range(0, len(row["rights"]), 100)]
            for group in groups:
                record = self._new_change(group, number).record() if self._new_change is not None else {
                    "id": uuid.uuid4().hex, "number": number, "rights": group,
                }
                deliveries.append({
                    "card": row["card"], "change": record,
                    **({"right_ids": row["rights"]} if group == "all" else {}),
                })
        if deliveries:
            await connection.execute(
                f"INSERT INTO {self._changes} (number, deliveries) VALUES ($1, ($2::text)::jsonb)", number, json.dumps(deliveries),
            )
            await connection.execute("SELECT pg_notify($1, '')", self._channel)

    @asynccontextmanager
    async def _reader(self, connection: Any):
        if connection is not None:
            yield connection
        else:
            async with self._pool.acquire() as acquired:
                yield acquired

    async def pending(self, *, limit: int = 100, after: int = 0, connection: Any = None) -> list[int]:
        async with self._reader(connection) as connection:
            rows = await connection.fetch(
                f"SELECT number FROM {self._changes} WHERE number>$1 ORDER BY number LIMIT $2", after, limit,
            )
        return [row["number"] for row in rows]

    async def delivery(self, number: int, *, connection: Any = None) -> tuple[datetime, list[dict[str, Any]]] | None:
        """Read the exact Card targets and event IDs persisted with the withdrawal."""
        async with self._reader(connection) as connection:
            row = await connection.fetchrow(
                f"SELECT created_at, deliveries::text FROM {self._changes} WHERE number=$1", number,
            )
        return (row["created_at"], json.loads(row["deliveries"])) if row is not None else None

    async def dispatched(self, number: int, *, connection: Any = None) -> None:
        """Remove an announcement once its deliveries have all been resolved."""
        async with self._reader(connection) as connection:
            await connection.execute(f"DELETE FROM {self._changes} WHERE number=$1", number)

    async def set_empty_since(self, number: int, slot: int, at: datetime | None, *, connection: Any = None) -> None:
        """Record when the first repeated announcement returned no registrations."""
        async with self._reader(connection) as connection:
            await connection.execute(
                f"UPDATE {self._changes} SET deliveries=jsonb_set(deliveries, $2::text[], ($3::text)::jsonb) WHERE number=$1",
                number, [str(slot), "empty_since"], json.dumps(at.isoformat() if at is not None else None),
            )

    async def settle_delivery(
        self, number: int, slot: int, *, card: str, rights: str | list[str], closed: datetime | None, connection: Any = None,
    ) -> None:
        """Keep the known end of an unconfirmed line with the audit before settling delivery."""
        async with self._reader(connection) as connection, connection.transaction():
            if closed is not None:
                await connection.execute(
                    f"""INSERT INTO {self._usage} AS prior (card, call, permit_id, right_id, tool, called_at, became, status, refused, counted)
                        SELECT h.card, $5 || h.permit_id, h.permit_id, h.right_id, '', LEAST($4, h.expires_at), $6, 0, FALSE, FALSE
                        FROM {self._holders} h JOIN {self._rights} r ON r.id=h.right_id
                        WHERE h.card=$1 AND h.number<$2 AND r.withdrawn_through>=$2 AND h.permit_id IS NOT NULL
                            AND ($3::text[] IS NULL OR h.right_id=ANY($3))
                        ON CONFLICT (card, call) DO UPDATE SET called_at=LEAST(EXCLUDED.called_at, prior.called_at)""",
                    card, number, None if rights == "all" else rights, closed, _MISSING_REPORTS_PREFIX, _MISSING_REPORTS,
                )
            await connection.execute(
                f"UPDATE {self._changes} SET deliveries=jsonb_set(deliveries, $2::text[], 'true') WHERE number=$1",
                number, [str(slot), "settled"],
            )

    async def watch_deliveries(self, *, publisher: Any, change_from_record: Callable[..., Any], maximum_silence: int,
                               empty_outcome_wait: int = EMPTY_OUTCOME_WAIT_SECONDS,
                               recover: Callable[[], Awaitable[None]] | None = None) -> None:
        """Drain on startup, committed writes, and bounded retries of outstanding work."""
        while True:
            try:
                async with self._pool.acquire() as connection:
                    notified = asyncio.Event()

                    def wake(*_: Any) -> None:
                        notified.set()

                    await connection.add_listener(self._channel, wake)
                    connection.add_termination_listener(wake)
                    try:
                        after = 0
                        while not connection.is_closed():
                            notified.clear()
                            if recover is not None:
                                await recover()
                            after = await deliver_withdrawals(
                                store=self, publisher=publisher, change_from_record=change_from_record,
                                maximum_silence=maximum_silence, empty_outcome_wait=empty_outcome_wait,
                                connection=connection, after=after,
                            )
                            outstanding = await self.pending(limit=1, connection=connection)
                            if outstanding or recover is not None:
                                try:
                                    await asyncio.wait_for(notified.wait(), timeout=1 if outstanding else 60)
                                except TimeoutError:
                                    pass
                            else:
                                await notified.wait()
                    finally:
                        if not connection.is_closed():
                            connection.remove_termination_listener(wake)
                            await connection.remove_listener(self._channel, wake)
            except Exception as exc:  # noqa: BLE001 - committed rows survive listener and transport failure
                LOGGER.warning("[connection-hub.application-rights] dispatcher retry: %s", type(exc).__name__)
            await asyncio.sleep(5)

    async def _lock_application(self, connection: Any, application: str, *, shared: bool) -> None:
        # A scoped withdrawal must also fence the first grant of a previously unseen right.
        key = json.dumps([self._rights, application])
        lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
        await connection.execute(f"SELECT {lock}(hashtextextended($1, 0))", key)


async def deliver_withdrawals(
    *, store: PostgresApplicationRights, publisher: Any, change_from_record: Callable[..., Any],
    maximum_silence: int, empty_outcome_wait: int = EMPTY_OUTCOME_WAIT_SECONDS,
    now: datetime | None = None, connection: Any = None, after: int = 0,
) -> int:
    """Keep ambiguous deliveries queued and reuse the exact persisted event on retry."""
    empty_outcome_wait = max(empty_outcome_wait, EMPTY_OUTCOME_WAIT_SECONDS)
    numbers = await store.pending(connection=connection, after=after)
    if not numbers and after:
        numbers = await store.pending(connection=connection)
    for number in numbers:
        delivery = await store.delivery(number, connection=connection)
        if delivery is None:
            continue
        _, targets = delivery
        done = True
        for slot, target in enumerate(targets):
            if target.get("settled") is True:
                continue
            card, record = target["card"], target["change"]
            right_ids = target.get("right_ids", record["rights"])
            try:
                outcomes = await publisher.outcomes(card=card, change_id=record["id"])
                if not outcomes:
                    await publisher.announce(card=card, change=change_from_record(**record))
                    outcomes = await publisher.outcomes(card=card, change_id=record["id"])
            except Exception as exc:  # noqa: BLE001 - retry this delivery without blocking others
                LOGGER.warning("[connection-hub.application-rights] withdrawal delivery unavailable: %s", type(exc).__name__)
                outcomes = None
            observed_at = now if now is not None else datetime.now(timezone.utc)
            empty_since = target.get("empty_since")
            if outcomes == {}:
                if empty_since is None:
                    await store.set_empty_since(number, slot, observed_at, connection=connection)
                if empty_since is None or observed_at < datetime.fromisoformat(empty_since) + timedelta(seconds=empty_outcome_wait):
                    done = False
                else:
                    await store.settle_delivery(number, slot, card=card, rights=right_ids, closed=None, connection=connection)
                    LOGGER.info("[connection-hub.application-rights] withdrawal %s finished after an empty registration window", number)
                continue
            if empty_since is not None:
                await store.set_empty_since(number, slot, None, connection=connection)
            if outcomes is None or any(not _outcome_done(outcome, observed_at, maximum_silence) for outcome in outcomes.values()):
                done = False
            else:
                closed = max((_closed_at(outcome) for outcome in outcomes.values() if outcome.get("status") == "closed"), default=None)
                await store.settle_delivery(number, slot, card=card, rights=right_ids, closed=closed, connection=connection)
        if done:
            await store.dispatched(number, connection=connection)
    return numbers[-1] if numbers else 0


def _outcome_done(outcome: dict[str, Any] | None, now: datetime, max_silence: int) -> bool:
    if outcome is None:
        return False
    if outcome.get("status") == "confirmed":
        return True
    closed = _closed_at(outcome)
    return closed is not None and now >= closed + timedelta(seconds=max_silence)


def _closed_at(outcome: Mapping[str, Any]) -> datetime | None:
    if outcome.get("status") != "closed":
        return None
    try:
        closed = datetime.fromisoformat(outcome["at"])
    except (KeyError, TypeError, ValueError):
        return None
    return closed if closed.tzinfo is not None else None
