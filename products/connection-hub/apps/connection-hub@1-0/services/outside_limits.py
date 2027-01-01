# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""How much of a server one person's outside services take: how many they add, how often they try, how many calls run at once.

MCP and A2A share the four per-person limits in ``connections.remote_mcp.limits``. Existing connectors above the cap stay.
A call through a project counts for that project and service, and for the service's owner in all. Other calls count for the owner.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from connection_hub.remote_mcp.models import RemoteMCPDiscovery

from .project_account_limit import AccountHourlyLimit

LOGGER = logging.getLogger("kdcube.connection_hub.outside_limits")
_LEAVING: set[asyncio.Future[None]] = set()

WAITS = 10.0          # seconds a call waits for a place
LIST_WAITS = 2.0      # the same for a look at a service's tools while a list is made
LOOKS_EVERY = 0.5
AFTER_THE_CALL = 60   # seconds on top of the longest answer, after which a place is free by itself: its server stopped
BEFORE_THE_PLACE_ENDS = 45   # and how long a whole call goes on top of it: less, so that none outlasts its place
QUIET = 0.5           # seconds between two looks whether a call that nobody waits for any more is over
ADDING = 300          # the same for a service that is being added
BUSY = "outside_service_busy"
BUSY_SAYS = "Too many calls to this service are running. Try again in a moment."

# In one step for both numbers, so two calls at once never both take the last place. KEYS: the owner's calls, the project's.
_TAKE = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
for i = 1, #KEYS do
  redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', now)
  if redis.call('ZCARD', KEYS[i]) >= tonumber(ARGV[2 + i]) then return 0 end
end
for i = 1, #KEYS do
  redis.call('ZADD', KEYS[i], now + tonumber(ARGV[2]), ARGV[1])
  redis.call('PEXPIRE', KEYS[i], ARGV[2])
end
return 1
"""
# Which one in the row of those being added this is. It stays in the row until it is kept or refused.
_IN_THE_ROW = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then
  local last = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
  local at = now + tonumber(ARGV[2])
  if last[2] and tonumber(last[2]) >= at then at = tonumber(last[2]) + 1 end
  redis.call('ZADD', KEYS[1], at, ARGV[1])
  redis.call('PEXPIRE', KEYS[1], at - now + 1000)
end
return redis.call('ZRANK', KEYS[1], ARGV[1])
"""


class LimitReached(Exception):
    """``message`` is for the person."""

    def __init__(self, reason: str, message: str, *, retry_after: int = 0, limit: int = 0) -> None:
        super().__init__(reason)
        self.reason, self.message, self.retry_after, self.limit = reason, message, retry_after, limit


class ServiceBusy(Exception):
    """No place became free. Nothing went out."""


@dataclass(frozen=True)
class Numbers:
    services: int = 20
    tries_an_hour: int = 30
    calls_at_once: int = 15
    calls_at_once_in_a_project: int = 5
    longest_answer: float = 60.0

    @classmethod
    def read(cls, connections: Any) -> Numbers:
        """A number that is missing or isn't one from 1 on counts as it stands here: a slip in the settings opens nothing."""
        connections = connections if isinstance(connections, Mapping) else {}
        settings = connections.get("remote_mcp")
        settings = settings if isinstance(settings, Mapping) else {}
        said = settings.get("limits")
        said = said if isinstance(said, Mapping) else {}
        names = ("services", "tries_an_hour", "calls_at_once", "calls_at_once_in_a_project")
        longest = cls.longest_answer
        for kind in ("remote_mcp", "remote_a2a"):
            config = connections.get(kind)
            if not isinstance(config, Mapping):
                continue
            try:
                timeout = float(config.get("read_timeout_seconds") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(timeout):
                longest = max(longest, timeout)
        return cls(**{name: said[name] for name in names if type(said.get(name)) is int and said[name] >= 1},
                   longest_answer=longest)


@dataclass
class Place:
    redis: Any
    keys: tuple[str, ...]
    member: str = field(default_factory=lambda: uuid.uuid4().hex)
    waited: bool = False   # then what was decided before is some seconds old

    async def leave(self) -> None:
        """Also for a call that was broken off: the place doesn't wait for its time."""
        async def go() -> None:
            try:
                for key in self.keys:
                    await self.redis.zrem(key, self.member)
            except Exception as exc:  # noqa: BLE001 - the answer is there; the place is free after its time
                LOGGER.warning("[connection-hub.outside-limits] a place is freed later: %s", type(exc).__name__)
        await asyncio.shield(asyncio.ensure_future(go()))


class OutsideLimits:
    def __init__(self, redis: Any, namespace: str, numbers: Numbers, *, waits: float = WAITS, every: float = LOOKS_EVERY) -> None:
        self._redis, self._namespace, self.numbers, self._waits, self._every = redis, namespace, numbers, waits, every

    def _key(self, kind: str, owner: str, *of: str) -> str:
        # the braces keep one owner's keys together on a Redis that is spread over machines
        def named(*said: str) -> str:
            return hashlib.sha256(json.dumps(said).encode()).hexdigest()
        return f"{self._namespace}:{{{named(owner)}}}:{kind}" + (f":{named(*of)}" if of else "")

    async def tried(self, owner: str) -> None:
        """One more try to add a service, to sign in or to load its list anew."""
        seconds = await AccountHourlyLimit(self._redis, f"{self._namespace}:tries", self.numbers.tries_an_hour)(owner, "")
        if seconds:
            minutes = (seconds + 59) // 60
            raise LimitReached("outside_service_tries_reached", "Too many tries in this hour. Try again in "
                               f"{minutes} minute{'' if minutes == 1 else 's'}.", retry_after=seconds)

    async def described(self, owner: str) -> None:
        """Bound discovery while letting the owner's sign-in attempts count separately."""
        seconds = await AccountHourlyLimit(self._redis, f"{self._namespace}:oauth-descriptions", 60)(owner, "")
        if seconds:
            raise LimitReached(
                "oauth_description_limit_reached",
                "Too many sign-in descriptions were requested. Try again in a moment.",
                retry_after=seconds,
            )

    def _full(self) -> LimitReached:
        most = self.numbers.services
        return LimitReached("outside_services_reached", f"You have added {most} service{'' if most == 1 else 's'}, that's the most for "
                            "one person. Remove one, then add this one.", limit=most)

    async def has_room(self, kept: Callable[[], Awaitable[int]]) -> None:
        """Before a person is sent to sign in; whether there still is room is decided when the service is kept."""
        if await kept() >= self.numbers.services:
            raise self._full()

    async def add(self, owner: str, kept: Callable[[], Awaitable[int]], action: Callable[[], Awaitable[Any]]) -> Any:
        """Keep one more service. Those being added at this moment count too, in their order."""
        place = Place(self._redis, (self._key("adding", owner),))
        try:
            for again in (True, False):   # the one before may have been kept between the two looks, and counted twice
                before = int(await self._redis.eval(_IN_THE_ROW, 1, place.keys[0], place.member, ADDING * 1000))
                if await kept() + before < self.numbers.services:
                    return await action()
                if not before or not again:
                    break
            raise self._full()
        finally:
            await place.leave()

    async def place(self, owner: str, *, project: str = "", service: str = "", waits: float | None = None) -> Place:
        """A place for one call, or ``ServiceBusy`` after the wait."""
        keys, most = [self._key("calls", owner)], [self.numbers.calls_at_once]
        if project:
            keys.append(self._key("calls", owner, project, service))
            most.append(self.numbers.calls_at_once_in_a_project)
        place, until = Place(self._redis, tuple(keys)), time.monotonic() + (self._waits if waits is None else min(waits, self._waits))
        free_after = int((self.numbers.longest_answer + AFTER_THE_CALL) * 1000)
        try:
            while not await self._redis.eval(_TAKE, len(keys), *keys, place.member, free_after, *most):
                left = until - time.monotonic()
                if left <= 0:
                    raise ServiceBusy
                place.waited = True
                await asyncio.sleep(min(self._every, left))
        except asyncio.CancelledError:   # it may have been taken in that very moment
            await place.leave()
            raise
        return place


class Waited(Exception):
    """The place is taken now, but what was decided before is some seconds old: decide again."""


@dataclass
class _Call:
    """One call of an agent, from its first look at the service to the answer."""

    place: Place | None = None
    scope: tuple[str, str, str] | None = None
    until: float = 0.0
    stop: Exception | None = None   # what its first look met: ``Waited`` or ``ServiceBusy``
    going: int = 0                  # how much is under way to the service now


class _WithinLimits:
    """The service for one person's outside servers, for one request: room is looked at before one more is kept, and whatever goes
    out has a place. Nothing goes out for longer than its place lasts."""

    def __init__(self, service: Any, limits: Callable[[], OutsideLimits], *,
                 other_services: Callable[[str], Awaitable[Collection[Any]]] | None = None) -> None:
        self._service, self._limits, self._other_services = service, limits, other_services
        self._call: _Call | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._service, name)

    async def count(self, owner: str) -> int:
        kept = len(await self._service.list(owner_subject=owner))
        if self._other_services is not None:
            kept += len(await self._other_services(owner))
        return kept

    async def create(self, *, owner_subject: str, **said: Any) -> Any:
        return await self._limits().add(owner_subject, lambda: self.count(owner_subject),
                                        lambda: self._service.create(owner_subject=owner_subject, **said))

    async def one_call(self, work: Callable[[], Awaitable[Any]], busy: Callable[[str, str], Exception]) -> Any:
        """``work`` under one place, taken when it first goes out: then nothing is used up yet. After a wait it begins anew, so
        that Card and service are read again. No place: ``busy`` makes the refusal, of a code and a sentence, and nothing went out."""
        self._call = call = _Call()
        try:
            for _ in range(2):
                call.stop = None
                try:
                    answer = await work()
                except Exception:
                    if call.stop is None:
                        raise
                if call.stop is None:
                    return answer
                if isinstance(call.stop, ServiceBusy):   # whatever ``work`` made of it
                    break
            raise busy(BUSY, BUSY_SAYS) from None
        except asyncio.CancelledError:   # whoever asked is gone, but what has begun may still go on
            if call.place is not None:
                keep = asyncio.ensure_future(self._leave_when_quiet(call))
                _LEAVING.add(keep)
                keep.add_done_callback(_LEAVING.discard)
                call = None
            raise
        finally:
            if call is not None:
                self._call = None
                if call.place is not None:
                    await call.place.leave()

    @staticmethod
    async def _leave_when_quiet(call: _Call) -> None:
        quiet = 0
        while quiet < 2:
            await asyncio.sleep(QUIET)
            quiet = 0 if call.going else quiet + 1
        await call.place.leave()

    def _end(self) -> float:
        return asyncio.get_running_loop().time() + self._limits().numbers.longest_answer + BEFORE_THE_PLACE_ENDS

    def _scope(self, connector: Any) -> tuple[str, str, str]:
        return connector.owner_subject, "", ""

    async def _goes(self, connector: Any, work: Callable[[], Awaitable[Any]]) -> Any:
        call = self._call
        owner, project, service = scope = self._scope(connector)
        if call.place is None:
            if call.stop is not None:   # the same try asks again after its first look was stopped
                raise call.stop
            try:
                call.place = await self._limits().place(owner, project=project, service=service)
            except ServiceBusy as busy:
                call.stop = busy
                raise
            call.scope = scope
            call.until = self._end()
            if call.place.waited:
                call.stop = Waited()
        if call.scope != scope:
            # The replay read a different scope. The old place cannot admit it.
            call.stop = ServiceBusy()
        if call.stop is not None:
            raise call.stop
        call.going += 1
        try:
            async with asyncio.timeout_at(call.until):
                return await work()
        finally:
            call.going -= 1

    async def observe(self, connector: Any) -> Any:
        """The service's tools as it has them now. For a list alone, a service with too many calls is shown as it was accepted: it
        would vanish otherwise. Each call looks for itself."""
        if self._call is not None:
            return await self._goes(connector, lambda: self._service.observe(connector))
        owner, project, service = self._scope(connector)
        try:
            place = await self._limits().place(owner, project=project, service=service, waits=LIST_WAITS)
        except ServiceBusy:
            return self._accepted(connector)
        try:
            async with asyncio.timeout_at(self._end()):
                return await self._service.observe(connector)
        finally:
            await place.leave()

    async def _during_call(self, connector: Any, work: Callable[[], Awaitable[Any]]) -> Any:
        if self._call is None:
            raise RuntimeError("an outside service is called within one_call only")
        return await self._goes(connector, work)


class WithinLimits(_WithinLimits):
    @staticmethod
    def _accepted(connector: Any) -> RemoteMCPDiscovery:
        return RemoteMCPDiscovery(tools=connector.tools, server_name=connector.server_name, server_version=connector.server_version,
                                  protocol_version=connector.protocol_version, descriptor_digest=connector.descriptor_digest)

    async def call_tool(self, *, connector: Any, tool_name: str, arguments: Mapping[str, Any]) -> Any:
        return await self._during_call(
            connector, lambda: self._service.call_tool(connector=connector, tool_name=tool_name, arguments=arguments))


class WithinA2ALimits(_WithinLimits):
    project_ref = ""

    def _scope(self, connector: Any) -> tuple[str, str, str]:
        return connector.owner_subject, self.project_ref, connector.connector_id

    @staticmethod
    def _accepted(connector: Any) -> Any:
        return connector.card

    async def create(self, *, owner_subject: str, **said: Any) -> Any:
        await self._limits().tried(owner_subject)
        return await super().create(owner_subject=owner_subject, **said)

    async def refresh(self, *, owner_subject: str, **said: Any) -> Any:
        await self._limits().tried(owner_subject)
        return await self._service.refresh(owner_subject=owner_subject, **said)

    async def replace_credential(self, *, owner_subject: str, **said: Any) -> Any:
        await self._limits().tried(owner_subject)
        return await self._service.replace_credential(owner_subject=owner_subject, **said)

    async def send(self, *, connector: Any, **said: Any) -> Any:
        return await self._during_call(connector, lambda: self._service.send(connector=connector, **said))

    async def get_task(self, *, connector: Any, **said: Any) -> Any:
        return await self._during_call(connector, lambda: self._service.get_task(connector=connector, **said))

    async def cancel_task(self, *, connector: Any, **said: Any) -> Any:
        return await self._during_call(connector, lambda: self._service.cancel_task(connector=connector, **said))

    async def reply(self, *, connector: Any, **said: Any) -> Any:
        return await self._during_call(connector, lambda: self._service.reply(connector=connector, **said))


__all__ = ["BUSY", "BUSY_SAYS", "LimitReached", "Numbers", "OutsideLimits", "Place", "ServiceBusy", "WithinA2ALimits", "WithinLimits"]
