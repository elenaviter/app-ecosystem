"""Whether an agent uses the accounts its project may use: its owner's own word, kept beside the Card.

An agent whose owner never said a word uses them. The word is for one agent, or for all of theirs in a project, also
later ones; the last word counts. An agent that takes over from another gets a new Card without anybody's approval, so
the owner's no to the earlier one is written down for it first (``keep_no``). Only a no goes over: a wrong name can take
something away and never give it.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope

from .project_account_use import project_of


class PostgresProjectAccountSwitch:
    def __init__(self, *, pool: Any, tenant: str, project: str) -> None:
        self._pool = pool
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_account_switch"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    owner_subject TEXT NOT NULL, subject TEXT NOT NULL, is_on BOOLEAN NOT NULL,
                    set_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY (owner_subject, subject)
                )
            """)

    async def choose(self, *, owner: str, client_id: str, on: bool) -> None:
        """The owner's word for one agent. ``owner`` comes from the session, so nobody sets it for somebody else."""
        await self._write(owner, _agent(client_id), on)

    async def choose_for_project(self, *, owner: str, project_ref: str, on: bool) -> None:
        """The owner's word for all their agents in one project, also those they add later."""
        await self._write(owner, _project(project_ref), on)

    async def said_no(self, *, owner: str) -> bool:
        """Whether they ever took out one single agent, and left it out."""
        return await self._last_no(owner) is not None

    async def keep_no(self, *, owner: str, earlier: Any, client_id: str) -> None:
        """Before the agent ``client_id`` takes over from the one of the Card ``earlier``: the owner's no holds for it too.

        Only the word to that one agent goes over; what they said about all of theirs in a project reaches the new one by
        itself. ``earlier`` is None when that Card is gone. Whom a no was for can't be said then, so any no to one agent
        counts. It is written with the time of the word it repeats: what the owner says in this moment is the later one.
        """
        since = await self._last_no(owner, _agent(earlier.client_id) if earlier is not None else "")
        if since is not None:
            await self._write(owner, _agent(client_id), False, since)

    async def _last_no(self, owner: str, subject: str = "") -> datetime | None:
        async with self._pool.acquire() as connection:
            return await connection.fetchval(
                f"""SELECT MAX(set_at) FROM {self._table} WHERE owner_subject=$1 AND NOT is_on
                    AND CASE WHEN $2 = '' THEN subject LIKE 'agent:%' ELSE subject = $2 END""", owner, subject)

    async def chosen(self, card: Any) -> bool | None:
        """What the Card's owner chose, for this agent or for all theirs in the project; None when they never chose."""
        return (await self.chosen_of(owner=card.grantor_subject, cards=[
            (card.client_id, card.access_id, project_of(card))])).get(card.access_id)

    async def chosen_of(self, *, owner: str, cards: Iterable[tuple[str, str, str]]) -> dict[str, bool]:
        """The same for several Cards of one owner: ``(client id, access id, project)``, answered by access id."""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(f"SELECT subject, is_on, set_at FROM {self._table} WHERE owner_subject=$1", owner)
        said = {row["subject"]: (row["set_at"], not row["is_on"]) for row in rows}
        found = {}
        for client_id, access_id, project_ref in cards:
            words = [said[name] for name in (_agent(client_id), _project(project_ref)) if name in said]
            if words:
                found[access_id] = not max(words)[1]   # the last word counts; of two at once, the no
        return found

    async def said_about(self, *, owner: str, client_id: str) -> dict[str, Any]:
        """For the approval of one agent, before it is in a project: ``on`` as it is anywhere else, and the projects where
        the owner's later word about all their agents says the opposite."""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(f"SELECT subject, is_on, set_at FROM {self._table} WHERE owner_subject=$1", owner)
        own = next((row for row in rows if row["subject"] == _agent(client_id)), None)
        on = own is None or own["is_on"]
        # The last word counts; of two at once, the no: the same rule as in ``chosen_of``.
        return {"on": on, "opposite_in": sorted(
            row["subject"].removeprefix(_project("")) for row in rows
            if row["subject"].startswith(_project("")) and row["is_on"] != on
            and (own is None or row["set_at"] > own["set_at"] or (row["set_at"] == own["set_at"] and on)))}

    async def of_project(self, *, owner: str, project_ref: str) -> bool:
        """Whether the owner left all their agents in this project in, so far as they said something about all."""
        async with self._pool.acquire() as connection:
            return await connection.fetchval(f"SELECT is_on FROM {self._table} WHERE owner_subject=$1 AND subject=$2",
                                             owner, _project(project_ref)) is not False

    async def took_agents_out(self, *, owner: str) -> bool:
        """Whether they took their agents out of any project: a new agent's approval then starts with off."""
        async with self._pool.acquire() as connection:
            return await connection.fetchval(
                f"""SELECT EXISTS (SELECT 1 FROM {self._table}
                    WHERE owner_subject=$1 AND subject LIKE 'project:%' AND NOT is_on)""", owner)

    async def _write(self, owner: str, subject: str, on: bool, at: datetime | None = None) -> None:
        """``at`` repeats an earlier word; it never takes the place of a later one."""
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""INSERT INTO {self._table} AS held (owner_subject, subject, is_on, set_at)
                    VALUES ($1, $2, $3, COALESCE($4::timestamptz, clock_timestamp()))
                    ON CONFLICT (owner_subject, subject) DO UPDATE SET is_on=EXCLUDED.is_on, set_at=EXCLUDED.set_at
                    WHERE $4::timestamptz IS NULL OR held.set_at < EXCLUDED.set_at""",
                owner, subject, on, at)


def _agent(client_id: str) -> str:
    return f"agent:{client_id}"


def _project(project_ref: str) -> str:
    return f"project:{project_ref}"


__all__ = ["PostgresProjectAccountSwitch"]
