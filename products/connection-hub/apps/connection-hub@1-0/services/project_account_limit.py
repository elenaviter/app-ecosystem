# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An atomic rolling limit shared by tools that act through a connected account."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any


# Counted before the post and in one step, so two calls at once never both take the last place. 0, or the seconds to wait.
_COUNT = """
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 3600)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
  local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  return math.max(1, tonumber(first[2]) + 3600 - now)
end
if ARGV[3] == '1' then return 0 end
redis.call('ZADD', KEYS[1], now, ARGV[1])
redis.call('EXPIRE', KEYS[1], 3600)
return 0
"""

_REMAINING = """
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 3600)
return math.max(0, tonumber(ARGV[1]) - redis.call('ZCARD', KEYS[1]))
"""

_REPORTED = """
local now = tonumber(redis.call('TIME')[1])
local at = math.min(now, tonumber(ARGV[1]))
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 3600)
if at > now - 3600 then
  redis.call('ZADD', KEYS[1], 'NX', at, ARGV[2])
  redis.call('EXPIRE', KEYS[1], 3600)
end
return 0
"""


class AccountHourlyLimit:
    """Reserve one action before contacting a provider, across all projects using the account."""

    def __init__(self, redis: Any, namespace: str, limit: int) -> None:
        self._redis, self._namespace, self._limit = redis, namespace, limit

    async def __call__(self, subject: str, account_id: str, *, only_look: bool = False) -> int:
        """``only_look``: whether there is a place, without taking it."""
        return int(await self._redis.eval(_COUNT, 1, self._key(subject, account_id), uuid.uuid4().hex, self._limit, int(only_look)))

    async def remaining(self, subject: str, account_id: str) -> int:
        return int(await self._redis.eval(_REMAINING, 1, self._key(subject, account_id), self._limit))

    async def record(self, subject: str, account_id: str, *, call_id: str, at: int) -> None:
        await self._redis.eval(_REPORTED, 1, self._key(subject, account_id), at, call_id)

    def _key(self, subject: str, account_id: str) -> str:
        account = hashlib.sha256(json.dumps([subject, account_id]).encode()).hexdigest()
        return f"{self._namespace}:{account}"
