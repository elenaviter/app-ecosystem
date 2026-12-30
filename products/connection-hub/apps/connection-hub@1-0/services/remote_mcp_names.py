"""The names a person gives their connections to outside servers.

A person may have several connections to one server: each has a name of its own (``label``), and they stand together under the
name of the service. That name is kept here for the service and not at each connection, so one word renames the group.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any, Iterable
from urllib.parse import urlsplit

from connection_hub.hub.authenticator_store import schema_for_scope
from connection_hub.remote_mcp import RemoteMCPConnectorConflict
from connection_hub.remote_mcp.models import RemoteMCPRecordError
from connection_hub.remote_mcp.store import owner_hash_for

from .project_server_use import same_service

MARK = "mark:"   # no address begins like this
MAX_NAME = 160


def address_of(endpoint: Any) -> str:
    """One address for the ways a person writes it: the host in small letters, and no slash at the end. Of one that could
    hold a key only what tells its service from others. Only to compare with, never in an answer."""
    text = same_service(str(endpoint or "").strip())
    try:
        parts = urlsplit(text)
        return parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower()).geturl().rstrip("/")
    except ValueError:
        return text.rstrip("/")


def checked_name(value: Any) -> str:
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not name or len(name) > MAX_NAME or not name.isprintable():
        raise RemoteMCPRecordError("connector_label_invalid")
    return name


def refuse_taken(connectors: Iterable[Any], *, endpoint: str, label: str, besides: str = "") -> None:
    """Two connections of a person to one server never have one name: nobody could tell which one a project uses."""
    for one in connectors:
        if (one.connector_id != besides and address_of(one.endpoint) == address_of(endpoint)
                and one.label.casefold() == label.casefold()):
            raise RemoteMCPConnectorConflict("connector_name_taken")


async def rename(service: Any, *, owner: str, connector_id: str, label: str, expected_revision: int) -> Any:
    """Another name for one connection. Its sign-in, its tools and what was allowed with it stay as they are."""
    current = await service.get(owner_subject=owner, connector_id=connector_id)
    refuse_taken(await service.list(owner_subject=owner), endpoint=current.endpoint, label=label, besides=current.connector_id)
    owner_hash = owner_hash_for(owner)
    # the package's own steps for a change of the record, as its set_enabled takes them
    async with service._critical_section(owner_hash=owner_hash, connector_id=current.connector_id):
        current = await service._expect_current(
            owner_subject=owner, connector_id=current.connector_id, expected_revision=expected_revision)
        updated = replace(current, revision=current.revision + 1, label=label, updated_at=int(time.time()))
        updated.verify()
        await service._commit(owner_hash=owner_hash, connector=updated)
        return updated


class NamesOf(dict):
    """One person's names by mark, asked by address."""

    def __init__(self, named: Mapping[str, str], mark: Callable[[str], str]) -> None:
        super().__init__(named)
        self._mark = mark

    def get(self, address: str, default: str = "") -> str:
        return super().get(self._mark(address), default)


class PostgresServiceNames:
    """A person's own names for services. ``owner`` comes from the session.

    The table holds no address: some hold a key, and not every one can be told. A row is found by a mark of the person and
    the address, made with a secret of this deployment. With another secret the names are lost, and nothing else.
    """

    def __init__(self, *, pool: Any, tenant: str, project: str, secret: Callable[[], Awaitable[str]]) -> None:
        self._pool = pool
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_remote_mcp_service_name"
        self._secret = secret

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    owner_subject TEXT NOT NULL, address TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY (owner_subject, address)
                )""")

    async def _marks(self, owner: str) -> Callable[[str], str]:
        secret = str(await self._secret() or "").strip()
        if not secret:
            raise RemoteMCPRecordError("service_names_not_set_up")

        def mark(address: str) -> str:
            said = json.dumps(["connection-hub.service-name", owner, address_of(address)])
            return MARK + hmac.new(secret.encode(), said.encode(), hashlib.sha256).hexdigest()
        return mark

    async def of(self, owner: str) -> NamesOf:
        mark = await self._marks(owner)
        async with self._pool.acquire() as connection:
            named = {row["address"]: row["name"] for row in await connection.fetch(
                f"SELECT address, name FROM {self._table} WHERE owner_subject=$1", owner)}
            whole = [address for address in named if not address.startswith(MARK)]
            if whole:   # from before there were marks: the address leaves the table here
                async with connection.transaction():
                    for address in whole:
                        name = named.pop(address)
                        named.setdefault(mark(address), name)
                        await connection.execute(
                            f"""INSERT INTO {self._table} (owner_subject, address, name) VALUES ($1,$2,$3)
                                ON CONFLICT (owner_subject, address) DO NOTHING""", owner, mark(address), name)
                        await connection.execute(
                            f"DELETE FROM {self._table} WHERE owner_subject=$1 AND address=$2", owner, address)
        return NamesOf(named, mark)

    async def keep(self, *, owner: str, endpoint: str, name: str) -> None:
        mark = await self._marks(owner)
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""INSERT INTO {self._table} (owner_subject, address, name) VALUES ($1,$2,$3)
                    ON CONFLICT (owner_subject, address) DO UPDATE SET name=EXCLUDED.name""", owner, mark(endpoint), name)

    async def forget(self, *, owner: str, endpoint: str) -> None:
        """After the last connection to it is gone."""
        mark = await self._marks(owner)
        async with self._pool.acquire() as connection:
            await connection.execute(f"DELETE FROM {self._table} WHERE owner_subject=$1 AND address=$2", owner, mark(endpoint))


__all__ = ["NamesOf", "PostgresServiceNames", "address_of", "checked_name", "refuse_taken", "rename"]
