# SPDX-License-Identifier: MIT
"""Read a Redis value whole only when it differs from the copy this process holds.

Authority is read from Redis on every call, and the value is nearly always the
one the process read a moment ago. The process therefore sends a digest of its
copy; Redis compares it with the value it holds now and answers either "the
same" or the current value. Nothing is trusted for a period of time: a changed,
revoked or removed value is answered by the very next read, as with a plain GET.

The digest is keyed with a random salt of this process, so two values that
collide cannot be prepared in advance.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

_SALT = secrets.token_hex(16)
# Values smaller than this cost about as much as the question itself.
_MIN_BYTES = 512
# What one process keeps, oldest use first out.
_MAX_BYTES = 16 * 1024 * 1024

_SAME = 1
_READ_LUA = """
local raw = redis.call('GET', KEYS[1])
if raw and redis.sha1hex(ARGV[1] .. raw) == ARGV[2] then
  return 1
end
return raw
"""


@dataclass(frozen=True)
class _Known:
    raw: Any
    digest: str
    size: int


_known: "OrderedDict[str, _Known]" = OrderedDict()
_known_bytes = 0
_lock = threading.Lock()


def _as_bytes(raw: Any) -> bytes | None:
    if isinstance(raw, str):
        return raw.encode("utf-8")
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return bytes(raw)
    return None


def _recall(key: str) -> _Known | None:
    with _lock:
        known = _known.get(key)
        if known is not None:
            _known.move_to_end(key)
        return known


def _remember(key: str, raw: Any) -> None:
    global _known_bytes
    data = _as_bytes(raw)
    known = None
    if data is not None and _MIN_BYTES <= len(data) <= _MAX_BYTES:
        digest = hashlib.sha1(_SALT.encode("ascii") + data, usedforsecurity=False).hexdigest()
        # The copy is immutable: a bytearray or memoryview is kept as bytes.
        known = _Known(raw if isinstance(raw, (str, bytes)) else data, digest, len(data))
    with _lock:
        previous = _known.pop(key, None)
        if previous is not None:
            _known_bytes -= previous.size
        if known is None:
            return
        _known[key] = known
        _known_bytes += known.size
        while _known_bytes > _MAX_BYTES:
            _, dropped = _known.popitem(last=False)
            _known_bytes -= dropped.size


def forget_known_values() -> None:
    """Drop every copy; the next read of each value is whole."""
    global _known_bytes
    with _lock:
        _known.clear()
        _known_bytes = 0


class KnownValueRead:
    """One read queued on a pipeline. ``value`` turns its reply into the raw value.

    The copy is taken when the read is queued and kept by this object, so a
    concurrent read that replaces or drops it cannot change what "the same"
    refers to.
    """

    def __init__(self, pipeline: Any, key: str) -> None:
        self._key = key
        run_script = getattr(pipeline, "eval", None)
        # An adapter that cannot queue a script reads the whole value.
        self._known = _recall(key) if run_script is not None else None
        if self._known is None:
            pipeline.get(key)
        else:
            run_script(_READ_LUA, 1, key, _SALT, self._known.digest)

    def value(self, reply: Any) -> Any:
        if self._known is not None and type(reply) is int:
            if reply != _SAME:
                raise RuntimeError("unexpected reply to a known-value read")
            return self._known.raw
        _remember(self._key, reply)
        return reply


__all__ = ["KnownValueRead", "forget_known_values"]
