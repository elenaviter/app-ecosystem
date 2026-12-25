# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A person's bounded consent for what a project's coordinator does with their agents: launch them, hand its role over,
replace one that works in several projects."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope


_MACHINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}")
_RUNTIMES = frozenset({"claude-code", "codex"})
# The coordinator role goes to another of the person's agents. It is kept in a column of its own, never in the stored
# scope: an older version refuses a scope with an action it doesn't know, for this person and for everyone read beside
# them (``read_live``). It never reads the column, so going back only switches this action off.
HAND_OVER = "hand_over"
# An agent that works in several projects is replaced in this one too: the new agent gets a Card here, no wider than the
# old agent's (``card_succession``). A permission for launches doesn't cover it. In a column of its own, as above.
ROTATE_SHARED = "rotate_shared"
_OWN_COLUMN = (HAND_OVER, ROTATE_SHARED)
_ACTIONS = frozenset({"run", "approve", "link", *_OWN_COLUMN})
_MAX_CHOICES = 100
_TICKS_PER_MINUTE = 9999


class AgentLaunchConsentError(ValueError):
    """The proposed grant is invalid or its expected revision is stale."""


@dataclass(frozen=True)
class AgentLaunchScope:
    machines: tuple[str, ...]
    accounts: tuple[tuple[str, str], ...]
    actions: tuple[str, ...]
    capacity: int
    expires_at: datetime | None = None

    @classmethod
    def from_input(cls, value: Any) -> AgentLaunchScope:
        if not isinstance(value, Mapping) or set(value) - {"machines", "accounts", "actions", "capacity", "expires_at"}:
            raise AgentLaunchConsentError("agent_launch_consent_invalid")
        machines = value.get("machines")
        accounts = value.get("accounts")
        actions = value.get("actions")
        capacity = value.get("capacity")
        expires_at = value.get("expires_at")
        if not isinstance(machines, list) or not 1 <= len(machines) <= _MAX_CHOICES or any(
            not isinstance(machine, str) or not _MACHINE.fullmatch(machine) for machine in machines
        ):
            raise AgentLaunchConsentError("agent_launch_consent_machines_invalid")
        if not isinstance(accounts, list) or not 1 <= len(accounts) <= _MAX_CHOICES:
            raise AgentLaunchConsentError("agent_launch_consent_accounts_invalid")
        approved_accounts = set()
        for account in accounts:
            if not isinstance(account, Mapping) or set(account) != {"runtime", "account"}:
                raise AgentLaunchConsentError("agent_launch_consent_accounts_invalid")
            runtime, name = account["runtime"], account["account"]
            if (not isinstance(runtime, str) or runtime not in _RUNTIMES or not isinstance(name, str)
                    or not name or len(name) > 256 or name != name.strip() or not name.isprintable()):
                raise AgentLaunchConsentError("agent_launch_consent_accounts_invalid")
            approved_accounts.add((runtime, name.casefold()))
        if (not isinstance(actions, list) or not actions
                or any(not isinstance(action, str) or action not in _ACTIONS for action in actions)):
            raise AgentLaunchConsentError("agent_launch_consent_actions_invalid")
        if set(actions) <= set(_OWN_COLUMN):   # they go with a launch action: the stored scope is never without one
            raise AgentLaunchConsentError("agent_launch_consent_launch_action_required")
        if type(capacity) is not int or not 1 <= capacity <= 2_147_483_647:
            raise AgentLaunchConsentError("agent_launch_consent_capacity_invalid")
        if expires_at is not None:
            try:
                expires_at = datetime.fromisoformat(expires_at)
                if expires_at.utcoffset() is None:
                    raise ValueError
            except (TypeError, ValueError):
                raise AgentLaunchConsentError("agent_launch_consent_expiry_invalid") from None
        return cls(tuple(sorted(set(machines))), tuple(sorted(approved_accounts)), tuple(sorted(set(actions))),
                   capacity, expires_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "machines": list(self.machines),
            "accounts": [{"runtime": runtime, "account": name} for runtime, name in self.accounts],
            "actions": list(self.actions),
            "capacity": self.capacity,
            "expires_at": self.expires_at.isoformat() if self.expires_at is not None else None,
        }

    def permits(self, *, machine: str, runtime: str, account: str, action: str, now: datetime) -> bool:
        return self.permits_fingerprint(machine=machine, runtime=runtime, account_fingerprint=fingerprint_account(account),
                                        action=action, now=now)

    def permits_fingerprint(
        self, *, machine: str, runtime: str, account_fingerprint: str, action: str, now: datetime,
    ) -> bool:
        return (
            (self.expires_at is None or now < self.expires_at)
            and machine in self.machines
            and action in self.actions
            and any(kind == runtime and fingerprint_account(name) == account_fingerprint for kind, name in self.accounts)
        )


def fingerprint_account(account: str) -> str:
    return hashlib.sha256(account.casefold().encode()).hexdigest()


class PostgresAgentLaunchConsent:
    """Keep immutable grant revisions and serialize decisions for one owner and project."""

    def __init__(self, *, pool: Any, tenant: str, project: str) -> None:
        self._pool = pool
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_agent_launch_consent"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    project_ref TEXT NOT NULL, owner_subject TEXT NOT NULL, revision INTEGER NOT NULL,
                    grant_id TEXT NOT NULL UNIQUE, scope JSONB, recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    version_tick BIGINT NOT NULL,
                    PRIMARY KEY (project_ref, owner_subject, revision)
                )
            """)
            await connection.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS approval_profile JSONB")
            for action in _OWN_COLUMN:
                await connection.execute(
                    f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS {action} BOOLEAN NOT NULL DEFAULT FALSE")

    async def read(self, *, project_ref: str, owner_subject: str,
                   include_approval_profile: bool = False) -> dict[str, Any] | None:
        async with self._pool.acquire() as connection:
            row = await self._latest(connection, project_ref, owner_subject)
        if row is None:
            return None
        consent = _grant_view(row)
        if include_approval_profile:
            profile = row["approval_profile"]
            consent["approval_profile"] = json.loads(profile) if isinstance(profile, str) else profile
        return consent

    async def read_live(self, *, project_ref: str, owner_subjects: list[str]) -> dict[str, dict[str, Any]]:
        """The consents these people have in force on this project now, by person. One revoked or expired is left out."""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT DISTINCT ON (owner_subject) owner_subject, grant_id, revision, scope, recorded_at, version_tick,
                           hand_over, rotate_shared
                    FROM {self._table} WHERE project_ref=$1 AND owner_subject = ANY($2::text[])
                    ORDER BY owner_subject, revision DESC""", project_ref, owner_subjects,
            )
        now, live = datetime.now(timezone.utc), {}
        for row in rows:
            consent = _grant_view(row)
            if consent["scope"] is None:
                continue
            scope = AgentLaunchScope.from_input(consent["scope"])
            if scope.expires_at is None or now < scope.expires_at:
                live[row["owner_subject"]] = consent
        return live

    async def save(
        self, *, project_ref: str, owner_subject: str, scope: AgentLaunchScope | None, expected_revision: int,
        approval_profile: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if type(expected_revision) is not int or expected_revision < 0:
            raise AgentLaunchConsentError("agent_launch_consent_revision_invalid")
        fence = json.dumps([self._table, project_ref, owner_subject], separators=(",", ":"))
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", fence)
            latest = await self._latest(connection, project_ref, owner_subject)
            if expected_revision != (latest["revision"] if latest else 0):
                raise AgentLaunchConsentError("agent_launch_consent_revision_conflict")
            moment = await connection.fetchval("SELECT clock_timestamp()")
            if scope is not None and scope.expires_at is not None and scope.expires_at <= moment:
                raise AgentLaunchConsentError("agent_launch_consent_expiry_invalid")
            grant_id = f"launch-grant-{uuid.uuid4().hex}"
            revision = expected_revision + 1
            raw = scope.to_dict() if scope is not None else None
            own = [scope is not None and action in scope.actions for action in _OWN_COLUMN]
            if raw is not None:
                raw["actions"] = [action for action in raw["actions"] if action not in _OWN_COLUMN]
            tick = max(int(moment.timestamp() // 60) * _TICKS_PER_MINUTE, (latest["version_tick"] if latest else 0) + 1)
            row = await connection.fetchrow(
                f"""INSERT INTO {self._table}
                       (project_ref, owner_subject, revision, grant_id, scope, recorded_at, version_tick, approval_profile,
                        hand_over, rotate_shared)
                    VALUES ($1,$2,$3,$4,($5::text)::jsonb,$6,$7,($8::text)::jsonb,$9,$10)
                    RETURNING grant_id, revision, scope, recorded_at, version_tick, hand_over, rotate_shared""",
                project_ref, owner_subject, revision, grant_id, json.dumps(raw) if raw is not None else None, moment, tick,
                json.dumps(approval_profile) if approval_profile is not None else None, *own,
            )
        return _grant_view(row)

    async def _latest(self, connection: Any, project_ref: str, owner_subject: str) -> dict[str, Any] | None:
        return await connection.fetchrow(
            f"""SELECT grant_id, revision, scope, recorded_at, version_tick, approval_profile, hand_over,
                       rotate_shared
                FROM {self._table}
                WHERE project_ref=$1 AND owner_subject=$2 ORDER BY revision DESC LIMIT 1""", project_ref, owner_subject,
        )


def _grant_view(row: Mapping[str, Any]) -> dict[str, Any]:
    scope = json.loads(row["scope"]) if isinstance(row["scope"], str) else row["scope"]
    if scope is not None:
        scope = {**scope, "actions": sorted({*scope["actions"], *(one for one in _OWN_COLUMN if row[one])})}
    minute, offset = divmod(row["version_tick"], _TICKS_PER_MINUTE)
    utc = datetime.fromtimestamp(minute * 60, timezone.utc)
    return {"grant_id": row["grant_id"], "revision": row["revision"], "scope": scope,
            "recorded_at": row["recorded_at"].isoformat(), "version": f"{utc:%Y.%m.%d.%H%M}.{offset + 1:04d}"}
