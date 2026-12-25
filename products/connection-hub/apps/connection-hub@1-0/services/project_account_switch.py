"""Whether an agent uses the accounts its project may use: its owner's own word, kept beside the Card.

It isn't kept on the Card: what edits, renews or replaces a Card could lose it, and a lost "off" would read as "on".
An agent whose owner never said a word uses them. The word is for one agent, or for all of theirs in a project, also
later ones; the last word counts. An agent that takes over from another gets its Card without a person's
approval, so the choice of the earlier agent is written down first (``keep_for_successor``) and found through the
record of whom the new Card succeeds.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope

from .project_account_use import project_of


class PostgresProjectAccountSwitch:
    def __init__(self, *, pool: Any, tenant: str, project: str) -> None:
        self._pool = pool
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_account_switch"
        self._succession = f"{self._schema}.connection_hub_card_succession"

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

    async def keep_for_successor(self, card: Any) -> None:
        """Before another agent takes over from this Card: what holds for it now holds for that one."""
        chosen = await self.chosen(card)
        if chosen is not None:
            await self._write(card.grantor_subject, _given_by(card.access_id), chosen)

    async def chosen(self, card: Any) -> bool | None:
        """What the Card's owner chose, for this agent or for all theirs in the project; None when they never chose."""
        return (await self.chosen_of(owner=card.grantor_subject, cards=[
            (card.client_id, card.access_id, project_of(card))])).get(card.access_id)

    async def chosen_of(self, *, owner: str, cards: Iterable[tuple[str, str, str]]) -> dict[str, bool]:
        """The same for several Cards of one owner: ``(client id, access id, project)``, answered by access id."""
        wanted = list(cards)
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(f"SELECT subject, is_on, set_at FROM {self._table} WHERE owner_subject=$1", owner)
            said = {row["subject"]: (row["set_at"], not row["is_on"]) for row in rows}
            if not said:
                return {}
            # Also a succession whose approval was never confirmed: the Card may exist all the same.
            earlier = {row["access_id"]: row["predecessor"] for row in await connection.fetch(
                f"""SELECT succeeding->>'access_id' AS access_id, predecessor_access_id AS predecessor
                    FROM {self._succession} WHERE succeeding->>'access_id' = ANY($1::text[])""",
                [access_id for _client, access_id, _project_ref in wanted])}
        found = {}
        for client_id, access_id, project_ref in wanted:
            words = [said[name] for name in (_agent(client_id), _given_by(earlier.get(access_id, "")),
                                             _project(project_ref)) if name in said]
            if words:
                found[access_id] = not max(words)[1]   # the last word counts; of two at once, the no
        return found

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

    async def _write(self, owner: str, subject: str, on: bool) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""INSERT INTO {self._table} (owner_subject, subject, is_on) VALUES ($1,$2,$3)
                    ON CONFLICT (owner_subject, subject) DO UPDATE SET is_on=EXCLUDED.is_on, set_at=clock_timestamp()""",
                owner, subject, on)


def _agent(client_id: str) -> str:
    return f"agent:{client_id}"


def _project(project_ref: str) -> str:
    return f"project:{project_ref}"


def _given_by(access_id: str) -> str:
    return f"given-by:{access_id}"


__all__ = ["PostgresProjectAccountSwitch"]
