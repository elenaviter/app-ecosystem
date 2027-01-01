# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Which accounts in a project reached their limit of an hour, and until when, for the people who look at the project's connectors.

A refusal reaches the agent. Nobody is notified of it, but whose account it is must be able to see why nothing leaves. So a refusal
is noted here for exactly as long as it holds, and the page reads it together with its rows: one read for the whole list, none when
nobody looks. A note is no limit: ``project_account_limit`` alone counts and decides, and a note that can't be kept changes nothing
of the refusal.

``most`` stands beside each: once the project changes that number, the note is about a limit that no longer exists, and the page
leaves it out.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any

# What is over goes, so one key never grows beyond the agents refused within an hour. No wait is longer than that hour.
_NOTE = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
redis.call('ZADD', KEYS[1], ARGV[2], ARGV[3])
redis.call('EXPIRE', KEYS[1], 3600)
return 1
"""
MOST_SHOWN = 20   # of one account: the account itself and its agents; a list on a page, never everything


class HourReached:
    """Notes by account and project: a sorted set, scored by when it goes on."""

    def __init__(self, redis: Any, namespace: str, *, clock: Callable[[], float] = time.time) -> None:
        self._redis, self._namespace, self._clock = redis, namespace, clock

    def _key(self, subject: str, account_id: str, project: str) -> str:
        return f"{self._namespace}:{hashlib.sha256(json.dumps([subject, account_id, project]).encode()).hexdigest()}"

    async def note(self, subject: str, account_id: str, project: str, *, agent: str, most: int, wait: int) -> None:
        """``agent``: whose own number is reached; empty for the account's. ``wait``: the seconds the refusal named."""
        now = int(self._clock())
        await self._redis.eval(_NOTE, 1, self._key(subject, account_id, project), now, now + int(wait), f"{int(most)}:{agent}")

    async def read(self, accounts: Iterable[tuple[str, str, str]]) -> list[list[dict[str, Any]]]:
        """For each (subject, account, project) what still holds: the account's own first, then its agents, the longest first."""
        accounts = list(accounts)
        if not accounts:
            return []
        now = int(self._clock())
        async with self._redis.pipeline(transaction=False) as steps:
            for one in accounts:
                steps.zrevrangebyscore(self._key(*one), "+inf", f"({now}", withscores=True)
            found = await steps.execute()
        return [sorted((_shown(member, until) for member, until in rows), key=lambda one: one["limit"] != "account")[:MOST_SHOWN] for rows in found]


def _shown(member: Any, until: float) -> dict[str, Any]:
    most, agent = (member.decode() if isinstance(member, bytes) else member).split(":", 1)
    return {"limit": "agent" if agent else "account", "most": int(most),
            "until": datetime.fromtimestamp(int(until), UTC).isoformat().replace("+00:00", "Z"), **({"agent": agent} if agent else {})}


__all__ = ["MOST_SHOWN", "HourReached"]
