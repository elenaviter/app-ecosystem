"""One person's data in Connection Hub outside its tables: Cards, connectors, links between identities, and the hold.

The platform's deletion (``kdcube_ai_app.ops.person_data``) calls these before it deletes the rows. A Card is ended
first, the way its owner would end it, so that whoever uses it is told; only then do its files go. Each step can be
repeated after a break.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.cards.composition import DECISION_SCHEMA
from connection_hub.delegated_credentials.cards.holds import hold_grantor, lift_grantor
from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.hub.edge_cache import ConnectionEdgeRuntimeCache
from connection_hub.hub.edges import ConnectionEdgeStore, edge_actor, edge_target
from kdcube_ai_app.ops.person_data import PersonIdentities
from kdcube_ai_app.ops.person_data.part import Part, PersonDataContext

from .person_places import CONNECTION_HUB

SOURCE = "person-deletion"
_GOING = ".going-"   # a folder on its way out; no reader of the store takes it for a person's
_OWNERS = (("invocation-policies", "v1", "grantors"), ("remote-mcp-connectors", "v1", "owners"),
           ("remote-a2a-connectors", "v1", "owners"))


class SecretsLeft(RuntimeError):
    """A Card's secret could not be removed. Its row stays, because only the row still leads to it."""


def _ids(person: PersonIdentities) -> tuple[str, ...]:
    return (person.subject, *person.agents)


@dataclass(frozen=True)
class CardHold:
    """None of their Cards answers a call from here on, and no cache or restart lets one through."""

    cache: DelegatedCardRuntimeCache
    store: Any

    async def hold(self, person: PersonIdentities) -> None:
        await hold_grantor(self.cache, self.store, subjects=_ids(person), source=SOURCE)

    async def lift(self, person: PersonIdentities) -> None:
        await lift_grantor(self.cache, self.store, subjects=_ids(person), source=SOURCE)


@dataclass(frozen=True)
class CardSecrets:
    """The secrets of their Cards, which carry no name: only the Cards' rows lead to them, so they go before the rows.

    A Card that nobody changed since the rows came has only its files. It gets its row here, the way its next change
    would make it: else its secret and its other rows would stay, and after the files nothing would lead to them.

    ``clean`` is the Hub's own cleaning of ended Cards; it may clean others' as well, as it does every few minutes.
    """

    persistence: Any
    connection: Any
    schema: str
    clean: Callable[[], Awaitable[Any]]
    name: str = "connection_hub_card_secrets"
    why: str = "the secrets of their Cards"

    async def count(self, person: PersonIdentities) -> int:
        hashes = [subject_hash_for(one) for one in _ids(person)]
        filed = [card for one in hashes for card in await self.persistence.card_store.list_card_ids(subject_hash=one)]
        total = 0
        for table, column in (("handle_metadata", "resident_access_secret_ref"), ("retired_resident_secrets", "secret_ref"),
                              ("prepared_resident_secrets", "secret_ref")):
            total += int(await self.connection.fetchval(
                f'SELECT count(*) FROM "{self.schema}".connection_hub_card_{table} s '
                f"WHERE coalesce(s.{column}, '') <> '' AND (s.access_id = ANY($2::text[]) OR s.access_id IN (SELECT "
                f'access_id FROM "{self.schema}".connection_hub_card_pointers WHERE subject_hash = ANY($1::text[])))',
                hashes, filed) or 0)
        return total

    async def remove(self, person: PersonIdentities) -> int:
        before = await self.count(person)
        store = self.persistence.card_store
        root = store.root / "grantors"
        for subject_hash in (subject_hash_for(one) for one in _ids(person)):
            if await asyncio.to_thread((root / subject_hash).is_dir):   # else an earlier run ended them already
                for access_id in await store.list_card_ids(subject_hash=subject_hash):
                    async with self.persistence.card_service._critical_section(
                            subject_hash=subject_hash, access_id=access_id):
                        await store.read_pointer_document(subject_hash=subject_hash, access_id=access_id)
                for card in await self.persistence.list_current(subject_hash=subject_hash):
                    await self.persistence.forget(card, subject_hash=subject_hash)
        if before:
            await self.clean()
        if left := await self.count(person):
            raise SecretsLeft(f"{left} secrets of their Cards could not be removed")
        return before


@dataclass(frozen=True)
class HubFiles:
    """Their folders, and their lines in the two files that everybody shares."""

    root: Path
    cards_root: Path
    edges: ConnectionEdgeRuntimeCache
    name: str = "connection_hub_files"
    why: str = "their Cards, connectors and linked sign-ins"
    mentioned_why: str = "closed records of changes: other people's Cards still lean on them"

    def _folders(self, person: PersonIdentities) -> list[Path]:
        places = [self.cards_root / "grantors", self.cards_root / "grantees",
                  *(self.root.joinpath(*parts) for parts in _OWNERS)]
        return [place / subject_hash_for(one) for place in places for one in _ids(person)]

    def _lines(self, person: PersonIdentities) -> tuple[dict, dict, list[str], list[str]]:
        store, ids = ConnectionEdgeStore(self.root), set(_ids(person))
        edges, challenges = store._read(), store._read_challenges()
        mine = [key for key, edge in edges["edges"].items()
                if str(edge_target(edge).get("user_id") or "") in ids
                or f"{edge_actor(edge).get('provider')}:{edge_actor(edge).get('subject')}" in ids]
        asked = [key for key, row in challenges["challenges"].items() if ids & set(_strings(row))]
        return edges, challenges, mine, asked

    async def count(self, person: PersonIdentities) -> int:
        def counted() -> int:
            _, _, mine, asked = self._lines(person)
            return sum(_files(one) for folder in self._folders(person) for one in (folder, _going(folder))) + len(
                mine) + len(asked)
        return await asyncio.to_thread(counted)

    async def remove(self, person: PersonIdentities) -> int:
        async with self.edges.mutation_lock():
            edges, challenges, mine, asked = await asyncio.to_thread(self._lines, person)
            gone = [edges["edges"].pop(key) for key in mine]
            for key in asked:
                del challenges["challenges"][key]
            store = ConnectionEdgeStore(self.root)
            if mine:
                store._advance_revision(edges)
                await asyncio.to_thread(store._write, edges)
            if asked:
                await asyncio.to_thread(store._write_challenges, challenges)
            for edge in gone:
                await self.edges.remove(authority_id=str(edge_actor(edge).get("authority_id") or ""),
                                        subject=str(edge_actor(edge).get("subject") or ""))
        return len(mine) + len(asked) + await asyncio.to_thread(
            lambda: sum(_take_away(folder) for folder in self._folders(person)))

    async def mentioned(self, person: PersonIdentities) -> int:
        """Files of everybody's that still name them: closed records of changes, which other people's Cards lean on."""
        needles = [one.encode("utf-8") for one in person.needles()]
        skip = {str(one) for folder in self._folders(person) for one in (folder, _going(folder))}

        def found() -> int:
            number = 0
            for place, folders, names in os.walk(self.root, onerror=_raise):
                folders[:] = [one for one in folders if os.path.join(place, one) not in skip]
                number += sum(any(one in name.encode("utf-8") for one in needles)
                              or _holds(Path(place, name), needles) for name in names)
            return number
        return await asyncio.to_thread(found)


def part(context: PersonDataContext, *, persistence: Any, secrets: Any, root: Path,
         edges: ConnectionEdgeRuntimeCache) -> Part:
    """What Connection Hub hands in. Its connectors' own secrets lie under the person's id, so the platform finds them."""
    store = persistence.card_store

    async def clean() -> None:
        for one in (secrets.cleanup_retired_secrets, secrets.cleanup_prepared_secrets, secrets.cleanup_terminal_secrets):
            while (await one()).completed:
                pass

    return Part(
        CONNECTION_HUB, more_schemas=(DECISION_SCHEMA,),
        holds=(CardHold(DelegatedCardRuntimeCache(context.redis, tenant=context.tenant, project=context.project), store),),
        stores=(CardSecrets(persistence, context.pool, context.schema, clean), HubFiles(Path(root), store.root, edges)))


def _raise(error: OSError) -> None:
    raise error


def _holds(path: Path, needles: list[bytes]) -> bool:
    try:
        text = path.read_bytes()
    except FileNotFoundError:
        return False
    return any(one in text for one in needles)


def _going(folder: Path) -> Path:
    return folder.with_name(_GOING + folder.name)


def _files(folder: Path) -> int:
    return sum(len(names) for _, _, names in os.walk(folder, onerror=_raise)) if folder.is_dir() else 0


def _take_away(folder: Path) -> int:
    """The whole folder leaves its place in one step, so that a break never leaves half a Card for a reader."""
    number, going = 0, _going(folder)
    for _ in range(2):   # first what an earlier run had moved aside
        number += _files(going)
        if going.is_dir():
            shutil.rmtree(going)
        if folder.is_dir():
            os.replace(folder, going)
    return number


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


__all__ = ["CardHold", "CardSecrets", "HubFiles", "SOURCE", "SecretsLeft", "part"]
