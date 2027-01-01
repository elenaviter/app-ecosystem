# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The bytes of a tool call that runs through this server because the account's owner chose that, and the receipt for them.

Only for added services, and only with that choice (``server_only`` in the application's answer). Without it nothing here is
used: no request is wrapped, no table is read or written, no receipt goes out.

- **Counted** is what travels between this server and the service for one tool call, all its requests together: the bodies, as
  they are sent and as they arrive, without headers. Reading a list of tools and renewing a sign-in don't count.
- **Two differences to what the service itself would count are meant so.** An answer that is cut off, because it is over the
  limit or takes too long, counts as far as it had arrived. The text of an answer that is an error, such as a 404, isn't read by
  the client, so it isn't counted.
- **A receipt** goes to the application after each call of which bytes left, also a failed one, beside the agent's answer and
  never before it. It is kept until the application has said that it has it. One that wasn't heard goes again with the next such
  call: never by a clock. When this server stops in the middle of a call there is none; nothing is guessed.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from connection_hub.hub.authenticator_store import schema_for_scope

from .project_account_use import ProjectAccountRefused

LOGGER = logging.getLogger("kdcube.connection_hub.server_traffic")

USED_UP = "project_server_traffic_used_up"
NOT_KNOWN = "project_server_traffic_not_known"
NOT_COUNTED = "project_server_traffic_not_counted"

KEEP_DAYS = 7      # the application takes no older receipt
AGAIN_SECONDS = 60   # so long one sender has a receipt for itself
AGAIN_AT_ONCE = 20   # how many that weren't heard go again with one call


@dataclass
class Traffic:
    """Of one tool call."""

    sent: int = 0
    received: int = 0
    id: str = field(default_factory=lambda: uuid.uuid4().hex)


_COUNTS = ContextVar[Traffic | None]("server_traffic_of_this_call", default=None)


@contextmanager
def counted(traffic: Traffic | None) -> Iterator[None]:
    """The tool call made in here counts into ``traffic``; with None it goes as ever."""
    token = _COUNTS.set(traffic)
    try:
        yield
    finally:
        _COUNTS.reset(token)


def _watched(inner: Any, traffic: Traffic) -> Any:
    """The same connection, whose bodies are counted while they pass."""
    import httpx2

    class _Body(httpx2.AsyncByteStream):
        def __init__(self, stream: Any, count: Callable[[int], None]) -> None:
            self._stream, self._count = stream, count

        async def __aiter__(self):
            async for part in self._stream:
                self._count(len(part))
                yield part

        async def aclose(self) -> None:
            if (close := getattr(self._stream, "aclose", None)) is not None:
                await close()

    def sent(size: int) -> None:
        traffic.sent += size

    def received(size: int) -> None:
        traffic.received += size

    class _Transport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: Any) -> Any:
            request.stream = _Body(request.stream, sent)
            answer = await inner.handle_async_request(request)
            return httpx2.Response(answer.status_code, headers=answer.headers, stream=_Body(answer.stream, received),
                                   extensions=answer.extensions)

        async def aclose(self) -> None:
            await inner.aclose()

    return _Transport()


class _Counts:
    """The platform's connection to outside services, with a tool call counted where somebody asked for it.

    The platform's ``_guarded_transport`` allows only public addresses, and its ``_http_transport`` puts the size limit around
    that. The first is called as it is and only what it gives back is wrapped, so both rules stay. Each counted call has a copy of
    the connection for itself: several run at once, and none may count into another's. Both names are the platform's own. Where one
    is missing, or the second doesn't use the first any more, the call is refused before anything goes out: never made uncounted.
    """

    def __init__(self, transport: Any) -> None:
        self._transport = transport

    def __getattr__(self, name: str) -> Any:
        return getattr(self._transport, name)

    def can_count(self) -> bool:
        return all(callable(getattr(self._transport, name, None)) for name in ("_guarded_transport", "_http_transport"))

    async def call_tool(self, **given: Any) -> Any:
        traffic = _COUNTS.get()
        if traffic is None:
            return await self._transport.call_tool(**given)
        if not self.can_count():
            raise ProjectAccountRefused(NOT_COUNTED)
        mine = copy.copy(self._transport)
        guarded, limited, watches = mine._guarded_transport, mine._http_transport, []

        def guarded_and_counted() -> Any:
            watches.append(True)
            return _watched(guarded(), traffic)

        def limited_and_counted() -> Any:
            watches.clear()
            made = limited()
            if not watches:
                raise ProjectAccountRefused(NOT_COUNTED)
            return made

        mine._guarded_transport, mine._http_transport = guarded_and_counted, limited_and_counted
        return await mine.call_tool(**given)


def counts_calls(service: Any) -> Any:
    """The same service of people's outside accounts, able to count a call."""
    service._transport = _Counts(service._transport)
    return service


def can_count(service: Any) -> bool:
    transport = getattr(service, "_transport", None)
    return isinstance(transport, _Counts) and transport.can_count()


class PostgresReceipts:
    """The receipts the application hasn't acknowledged. One it has is removed, so the table is empty as a rule."""

    def __init__(self, *, pool: Any, tenant: str, project: str, application: str) -> None:
        self._pool, self._application = pool, application
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_server_traffic_receipt"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    id TEXT PRIMARY KEY, application TEXT NOT NULL, project_ref TEXT NOT NULL, owner TEXT NOT NULL,
                    executed_at TIMESTAMPTZ NOT NULL, bytes_sent BIGINT NOT NULL, bytes_received BIGINT NOT NULL,
                    due_at TIMESTAMPTZ NOT NULL
                )
            """)

    async def keep(self, row: Mapping[str, Any]) -> None:
        """Before it is sent the first time. Until ``due_at`` nobody else sends it."""
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""INSERT INTO {self._table} (id, application, project_ref, owner, executed_at, bytes_sent, bytes_received, due_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, NOW() + make_interval(secs => {AGAIN_SECONDS})) ON CONFLICT (id) DO NOTHING""",
                row["id"], self._application, row["project_ref"], row["owner"], row["executed_at"], row["bytes_sent"],
                row["bytes_received"])

    async def not_heard(self) -> list[dict[str, Any]]:
        """Some that weren't acknowledged, for this sender alone; the ones the application takes no more go."""
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"DELETE FROM {self._table} WHERE application=$1 AND executed_at < NOW() - make_interval(days => {KEEP_DAYS})",
                self._application)
            rows = await connection.fetch(
                f"""UPDATE {self._table} SET due_at = NOW() + make_interval(secs => {AGAIN_SECONDS})
                    WHERE id IN (SELECT id FROM {self._table} WHERE application=$1 AND due_at <= NOW()
                                 ORDER BY due_at, id LIMIT {AGAIN_AT_ONCE} FOR UPDATE SKIP LOCKED)
                    RETURNING id, project_ref, owner, executed_at, bytes_sent, bytes_received""", self._application)
        return [dict(row) for row in rows]

    async def heard(self, name: str) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(f"DELETE FROM {self._table} WHERE id=$1", name)


class Receipts:
    """Sends the receipt of a call beside the agent's answer. ``send`` says whether the application has it."""

    def __init__(self, *, store: Any, send: Callable[[Mapping[str, Any]], Awaitable[bool]]) -> None:
        self._store, self._send = store, send

    def of_call(self, *, project_ref: str, owner: str, traffic: Traffic) -> None:
        if traffic.sent <= 0:   # it reached nobody
            return
        row = {"id": traffic.id, "project_ref": project_ref, "owner": owner, "bytes_sent": traffic.sent,
               "bytes_received": traffic.received, "executed_at": datetime.fromtimestamp(int(time.time()), timezone.utc)}
        going = asyncio.create_task(self._goes(row))
        _GOING.add(going)
        going.add_done_callback(_GOING.discard)

    async def _goes(self, row: Mapping[str, Any]) -> None:
        try:
            await self._store.keep(row)
        except Exception as exc:  # noqa: BLE001 - its kind only; it is sent all the same
            LOGGER.warning("[connection-hub.server-traffic] a receipt isn't kept: %s", type(exc).__name__)
        try:
            if await self._told(row):   # an application that is away isn't asked twenty times more
                for one in await self._store.not_heard():
                    if not await self._told(one):
                        break
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.server-traffic] earlier receipts wait on: %s", type(exc).__name__)

    async def _told(self, row: Mapping[str, Any]) -> bool:
        try:
            if not await self._send(row):
                raise RuntimeError("receipt_not_acknowledged")
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.server-traffic] a receipt wasn't heard: %s", type(exc).__name__)
            return False
        await self._store.heard(row["id"])
        return True


_GOING: set[asyncio.Task[None]] = set()   # held until they are done: the loop alone keeps no task


__all__ = ["NOT_COUNTED", "NOT_KNOWN", "USED_UP", "PostgresReceipts", "Receipts", "Traffic", "can_count", "counted", "counts_calls"]
