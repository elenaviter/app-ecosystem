# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What an outside server offers, kept for a minute, so many agents that read their lists together ask it once.

Kept is only the server's own list, by the server, its sign-in and the version of the person's record of it. Who may see it
is never kept: ``ProjectServerDoor`` decides that anew each time, before it looks here. A call never uses a kept list.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from connection_hub.remote_mcp.models import RemoteMCPDiscovery

LOGGER = logging.getLogger("kdcube.connection_hub.project_server_lists")

KEPT_SECONDS = 60        # so old a list may be that an agent reads; a call asks the server again
REFUSED_SECONDS = 5      # those who waited for one answer hear its refusal, and don't ask again one after another
ANSWER_SECONDS = 5.5     # for the server's answer; less than a reader waits, so that the reader hears it
ASKING_SECONDS = 15      # covers admission and the answer; whoever asks and dies stops nobody for good
WAIT = 0.1
LONGEST = 2_000_000      # characters; a longer list isn't kept

PrepareList = Callable[[], AbstractAsyncContextManager[Callable[[], Awaitable[Any]]]]


class NotOffered(Exception):
    """The one who asked got no list. ``reason`` is the word for it, or "" when the server was only away."""

    def __init__(self, reason: str) -> None:
        super().__init__("project_server_not_offered")
        self.reason = reason


class KeptLists:
    def __init__(self, redis: Any, *, prefix: str, why: Callable[[Exception], str],
                 answer_seconds: float = ANSWER_SECONDS) -> None:
        self._redis, self._prefix, self._why, self._answer_seconds = redis, prefix, why, answer_seconds

    def _key(self, connector: Any, incarnation: str) -> str:
        named = json.dumps([connector.connector_id, incarnation, connector.revision])
        return f"{self._prefix}:{hashlib.sha256(named.encode()).hexdigest()}"

    async def read(self, connector: Any, incarnation: str, prepare: PrepareList) -> Any:
        """The kept list, or the server's answer. Only the reader contacting the server needs admission."""
        key, me = self._key(connector, incarnation), secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ASKING_SECONDS
        while True:
            try:
                kept = await self._redis.get(key)
                asks = kept is None and await self._redis.set(f"{key}:asking", me, nx=True, ex=ASKING_SECONDS)
            except Exception as exc:  # noqa: BLE001 - its kind only; without the store everybody asks, as before
                LOGGER.warning("[connection-hub.project-server-lists] nothing can be kept: %s", type(exc).__name__)
                async with prepare() as ask:
                    async with asyncio.timeout(self._answer_seconds):
                        return await ask()
            if kept is not None:
                return self._opened(connector, kept)
            if asks:
                try:
                    return await self.fresh(connector, incarnation, prepare)
                finally:
                    await self._done(key, me)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            await asyncio.sleep(min(WAIT, remaining))

    async def fresh(self, connector: Any, incarnation: str, prepare: PrepareList) -> Any:
        """The server's answer now, kept for the next reader.

        A refusal with a word takes the place of the list that stood there. A server that was only away or too slow this once
        takes a good list from nobody, and a reader who goes away meanwhile leaves nothing: the next one asks.
        """
        key = self._key(connector, incarnation)
        # Admission can refuse this reader. Only the answer after admission can
        # be shared, and the server gets its response budget after admission.
        async with prepare() as ask:
            try:
                async with asyncio.timeout(self._answer_seconds):
                    found = await ask()
            except Exception as exc:
                reason = self._why(exc)
                await self._keep(key, {"no": reason}, REFUSED_SECONDS, over=bool(reason))
                raise
        await self._keep(key, {"tools": [tool.to_dict() for tool in found.tools], "server": [
            found.server_name, found.server_version, found.protocol_version]}, KEPT_SECONDS)
        return found

    async def forget(self, connector: Any, incarnation: str) -> None:
        try:
            await self._redis.delete(self._key(connector, incarnation))
        except Exception as exc:  # noqa: BLE001 - it ends by itself within the minute
            LOGGER.warning("[connection-hub.project-server-lists] a list isn't forgotten: %s", type(exc).__name__)

    async def _keep(self, key: str, what: dict[str, Any], seconds: int, *, over: bool = True) -> None:
        try:
            said = json.dumps(what)
            if len(said) > LONGEST:
                await self._redis.delete(key)
            else:
                await self._redis.set(key, said, ex=seconds, nx=not over)
        except Exception as exc:  # noqa: BLE001 - the answer is there; only the next reader asks again
            LOGGER.warning("[connection-hub.project-server-lists] a list isn't kept: %s", type(exc).__name__)

    async def _done(self, key: str, me: str) -> None:
        try:
            held = await self._redis.get(f"{key}:asking")
            if (held.decode() if isinstance(held, bytes) else held) == me:
                await self._redis.delete(f"{key}:asking")
        except Exception as exc:  # noqa: BLE001 - it ends by itself
            LOGGER.warning("[connection-hub.project-server-lists] a question isn't closed: %s", type(exc).__name__)

    @staticmethod
    def _opened(connector: Any, kept: Any) -> Any:
        what = json.loads(kept)
        if "no" in what:
            raise NotOffered(what["no"])
        name, version, protocol = what["server"]
        # built anew: each tool's fingerprint is counted from what is shown, not taken from the store
        return RemoteMCPDiscovery.build(connector_id=connector.connector_id, tools=what["tools"], server_name=name,
                                        server_version=version, protocol_version=protocol)


__all__ = ["ANSWER_SECONDS", "ASKING_SECONDS", "KEPT_SECONDS", "KeptLists", "NotOffered", "REFUSED_SECONDS"]
