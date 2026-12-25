# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Say that delegated authority changed, so that whoever holds an open connection asks again at once.

Every change is said twice:

- **in a stream** of the tenant and project, kept for ``CHANGES_KEPT_SECONDS``: the Card or the Control it concerns, and
  whether the access ended. The entry is written by the change's own Redis script (``with_change_entries``), so a change
  exists only with its entry. A server process that holds connections reads it on from where it stopped
  (``AuthorityChangeReader``), so it can tell when it may have missed one: then it closes every connection it holds.
- **on a channel**, after the change is readable, as before: at most one Card and never what changed. Nobody has to
  listen, and it may be lost; a failure to publish is logged and never raised, because the change is committed already.

A **renewal** gives a Card a new key and a later end, and no other right. Its entry says ``renewed``, and it is not
announced on the channel: an open connection still asks again, and nobody else has anything to read anew.

Neither says what a Card allows: the live Card is the only answer.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, Iterable

_LOGGER = logging.getLogger("connection_hub.delegated_cards.change_signal")

# How long the stream keeps a change. Redis trims by age, never by count, and may keep an entry longer, never shorter.
CHANGES_KEPT_SECONDS = 600
# A reader whose last read is older than this may have missed a change that was trimmed meanwhile.
CHANGES_GAP_SECONDS = CHANGES_KEPT_SECONDS - 60
# A reader whose last read is older than this must not let its connections act.
CHANGES_STALE_SECONDS = 10
_READ_COUNT = 500


def authority_changed_channel(tenant: str, project: str) -> str:
    return f"{tenant}:{project}:kdcube:delegated-access:changed"


def authority_changes_stream(tenant: str, project: str) -> str:
    return f"{tenant}:{project}:kdcube:delegated-access:changes"


async def announce_authority_changed(redis: Any, *, tenant: str, project: str, access_id: str = "") -> None:
    """Publish on the channel. ``access_id`` names the one Card concerned; without it, any Card may be.

    The change is committed already, so a failure here is logged and never raised. The stream entry is not written
    here: the change's own script writes it (``with_change_entries``).
    """
    payload = json.dumps({"access_id": access_id} if access_id else {}, separators=(",", ":"))
    try:
        await redis.publish(authority_changed_channel(tenant, project), payload)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("[connection-hub.delegated-cards] change not announced error_type=%s", type(exc).__name__)


# Runs a transition script and, when it returns anything but 0, writes its entries in the same step. The stream is the
# last key. The last arguments are the oldest id to keep, then card, control, ended and renewed for each entry,
# then their number. A value of another type at the stream's key is removed first, so the entry cannot fail after the change.
_WITH_ENTRIES_HEAD = """
local stream = KEYS[#KEYS]
local found = redis.call('TYPE', stream)['ok']
if found ~= 'stream' and found ~= 'none' then redis.call('DEL', stream) end
local function transition()
"""
_WITH_ENTRIES_TAIL = """
end
local result = transition()
if tonumber(result) ~= nil and tonumber(result) ~= 0 then
  local count = tonumber(ARGV[#ARGV])
  local base = #ARGV - 1 - 4 * count
  for i = 0, count - 1 do
    local entry = {'card', ARGV[base + 1 + 4 * i], 'control', ARGV[base + 2 + 4 * i], 'ended', ARGV[base + 3 + 4 * i]}
    if ARGV[base + 4 + 4 * i] == '1' then entry[7], entry[8] = 'renewed', '1' end
    redis.call('XADD', stream, 'MINID', '~', ARGV[base], '*', unpack(entry))
  end
end
return result
"""


@lru_cache(maxsize=32)
def with_change_entries(script: str) -> str:
    """``script``, a transition that returns 0 when it changed nothing, writing its stream entries in the same step.

    Call it with the stream (``authority_changes_stream``) as its last key and ``change_entry_args(...)`` after its own
    arguments. The script's own keys and arguments keep their places.
    """
    return _WITH_ENTRIES_HEAD + script + _WITH_ENTRIES_TAIL


def change_entry_args(entries: Iterable[tuple[str, str, bool]], *, now: float | None = None,
                      renewed: bool = False) -> list[str]:
    """The arguments ``with_change_entries`` reads: one ``(card, control, ended)`` for each entry.

    ``card`` names the Card concerned, ``control`` the Control; with neither, any Card may be. ``ended`` says no usable
    Card is left (revoked, retired or deleted so that the durable read denies), so its connections close without asking.
    ``renewed``: every entry is of a renewal (see the module).
    """
    oldest = int((time.time() if now is None else now) * 1000) - CHANGES_KEPT_SECONDS * 1000
    found = [(str(card or ""), str(control or ""), "1" if ended else "0", "1" if renewed else "0")
             for card, control, ended in entries]
    return [f"{oldest}-0", *(value for entry in found for value in entry), str(len(found))]


@dataclass(frozen=True)
class AuthorityChange:
    """One change as the stream says it. Empty ``card`` and ``control``: any Card of the scope may be concerned."""

    card: str = ""
    control: str = ""
    ended: bool = False


@dataclass(frozen=True)
class ChangeBatch:
    """What one read gives. ``close_all``: a change may have been missed, so every connection of the scope closes."""

    changes: tuple[AuthorityChange, ...] = ()
    close_all: bool = False


class AuthorityChangeReader:
    """One per server process and scope: reads the changes on from where it stopped.

    It keeps only where it stopped, when it last read, and which run of Redis it read from; nothing about any Card.
    It answers ``close_all`` when it cannot be sure it saw every change since its last read: a read after which Redis
    has another run id (it was restarted, and a client may have reconnected without an error), and a read after more
    than ``CHANGES_GAP_SECONDS`` without one, when the change it would have read may be trimmed. The run id is compared
    after every read, never only after an error. While ``takes_commands()`` is false, its connections must not act;
    their commands are answered with a retryable error, never dropped.
    """

    def __init__(self, redis: Any, *, tenant: str, project: str, clock: Callable[[], float] = time.monotonic) -> None:
        self._redis = redis
        self._stream = authority_changes_stream(tenant, project)
        self._clock = clock
        self._last_id = ""
        self._last_read = 0.0
        self._run = ""
        self._failed = False
        self._close_pending = False

    def takes_commands(self) -> bool:
        return (bool(self._last_id) and not self._failed and not self._close_pending
                and self._clock() - self._last_read <= CHANGES_STALE_SECONDS)

    async def read(self, *, block_ms: int = 5000) -> ChangeBatch:
        """Wait up to ``block_ms`` for changes after the last one read. A Redis error is raised and remembered."""
        try:
            if not self._last_id:
                self._run = await self._run_id()
                self._last_id = await self._newest_id()
            elif self._clock() - self._last_read > CHANGES_GAP_SECONDS:
                self._close_pending = True
                self._last_id = await self._newest_id()
            reply = await self._redis.xread({self._stream: self._last_id}, count=_READ_COUNT, block=max(1, block_ms))
            run = await self._run_id()
        except Exception:
            self._failed = True
            raise
        changes = []
        for _stream, entries in reply or []:
            for entry_id, fields in entries:
                self._last_id = _text(entry_id)
                changes.append(_change(fields))
        if run != self._run:
            # Another Redis answered: what the earlier one held may be gone, and the ids may start again.
            self._close_pending = True
            self._run = run
            try:
                self._last_id = await self._newest_id()
            except Exception:
                self._failed = True
                raise
        self._failed = False
        self._last_read = self._clock()
        close_all, self._close_pending = self._close_pending, False
        return ChangeBatch(tuple(changes), close_all)

    async def _newest_id(self) -> str:
        newest = await self._redis.xrevrange(self._stream, count=1)
        return _text(newest[0][0]) if newest else "0-0"

    async def _run_id(self) -> str:
        info = await self._redis.info("server")
        return str(info.get("run_id") or "")


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value)


def _change(fields: Any) -> AuthorityChange:
    found = {_text(key): _text(value) for key, value in dict(fields or {}).items()}
    return AuthorityChange(card=found.get("card", ""), control=found.get("control", ""), ended=found.get("ended") == "1")


__all__ = [
    "CHANGES_GAP_SECONDS", "CHANGES_KEPT_SECONDS", "CHANGES_STALE_SECONDS", "AuthorityChange", "AuthorityChangeReader",
    "ChangeBatch", "announce_authority_changed", "authority_changed_channel", "authority_changes_stream",
    "change_entry_args", "with_change_entries",
]
