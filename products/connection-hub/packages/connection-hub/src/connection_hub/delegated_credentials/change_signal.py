# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Say that delegated authority changed, so that whoever holds an open connection asks again at once.

Every change is said twice, after it is readable:

- **on a channel**, as before: at most one Card and never what changed. Nobody has to listen, and it may be lost.
- **in a stream** of the tenant and project, kept for ``CHANGES_KEPT_SECONDS``: the Card or the Control it concerns, and
  whether the access ended. A server process that holds connections reads it on from where it stopped
  (``AuthorityChangeReader``), so it can tell when it may have missed one: then it closes every connection it holds.

Neither says what a Card allows: the live Card is the only answer. A failure to say it is logged and never raised,
because the change is committed already.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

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


async def announce_authority_changed(
    redis: Any, *, tenant: str, project: str, access_id: str = "", control_id: str = "", ended: bool = False,
) -> None:
    """``access_id`` names the one Card concerned, ``control_id`` the Control; with neither, any Card may be.

    ``ended`` says the access ended (revoked, retired or gone), so a connection of that Card closes without asking.
    Without it, the Card may still allow something, and whoever holds a connection reads it again.
    The change is committed already, so a failure here is logged and never raised.
    """
    payload = json.dumps({"access_id": access_id} if access_id else {}, separators=(",", ":"))
    try:
        await redis.publish(authority_changed_channel(tenant, project), payload)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("[connection-hub.delegated-cards] change not announced error_type=%s", type(exc).__name__)
    fields = {"card": access_id, "control": control_id, "ended": "1" if ended else "0"}
    oldest = int(time.time() * 1000) - CHANGES_KEPT_SECONDS * 1000
    try:
        await redis.xadd(authority_changes_stream(tenant, project), fields, minid=f"{oldest}-0", approximate=True)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("[connection-hub.delegated-cards] change not written to the stream error_type=%s",
                        type(exc).__name__)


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
    It answers ``close_all`` when it cannot be sure it saw every change since its last read: the first read after
    Redis was restarted (its run id changed), and a read after more than ``CHANGES_GAP_SECONDS`` without one, when
    the change it would have read may be trimmed. While ``takes_commands()`` is false, its connections must not act;
    their commands are answered with a retryable error, never dropped.
    """

    def __init__(self, redis: Any, *, tenant: str, project: str, clock: Callable[[], float] = time.monotonic) -> None:
        self._redis = redis
        self._stream = authority_changes_stream(tenant, project)
        self._clock = clock
        self._last_id = ""
        self._last_read = 0.0
        self._run = ""
        self._run_unchecked = True
        self._close_pending = False

    def takes_commands(self) -> bool:
        return (bool(self._last_id) and not self._run_unchecked and not self._close_pending
                and self._clock() - self._last_read <= CHANGES_STALE_SECONDS)

    async def read(self, *, block_ms: int = 5000) -> ChangeBatch:
        """Wait up to ``block_ms`` for changes after the last one read. A Redis error is raised and remembered."""
        try:
            if self._run_unchecked:
                run = await self._run_id()
                if self._last_id and run != self._run:
                    self._close_pending = True
                    self._last_id = await self._newest_id()
                self._run, self._run_unchecked = run, False
            if not self._last_id:
                self._last_id = await self._newest_id()
            elif self._clock() - self._last_read > CHANGES_GAP_SECONDS:
                self._close_pending = True
                self._last_id = await self._newest_id()
            reply = await self._redis.xread({self._stream: self._last_id}, count=_READ_COUNT, block=max(1, block_ms))
        except Exception:
            self._run_unchecked = True
            raise
        changes = []
        for _stream, entries in reply or []:
            for entry_id, fields in entries:
                self._last_id = _text(entry_id)
                changes.append(_change(fields))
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
]
