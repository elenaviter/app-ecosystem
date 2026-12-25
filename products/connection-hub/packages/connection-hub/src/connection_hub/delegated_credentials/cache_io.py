# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Shared encoding helpers for the delegated catalog/card Redis projections.

Cached values are compared inside Lua, so they are always encoded with the same
canonical separators and key order.
"""

from __future__ import annotations

import base64
import binascii
import json
import zlib
from typing import Any, Mapping


def encode_cache_value(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


# No record comes near this; a value that would grow past it is damaged.
_UNPACKED_MAX_BYTES = 8 * 1024 * 1024


def pack_cache_value(payload: Mapping[str, Any]) -> str:
    """The whole payload, compressed, as text that fits into a cached JSON value."""
    return base64.b64encode(zlib.compress(encode_cache_value(payload).encode("ascii"), 6)).decode("ascii")


def unpack_cache_value(packed: Any) -> dict[str, Any] | None:
    """What ``pack_cache_value`` packed, whole, or ``None`` when it cannot be read whole."""
    if not isinstance(packed, str) or not packed:
        return None
    try:
        reader = zlib.decompressobj()
        raw = reader.decompress(base64.b64decode(packed, validate=True), _UNPACKED_MAX_BYTES)
    except (binascii.Error, ValueError, zlib.error):
        return None
    return decode_cache_value(raw) if reader.eof and not reader.unused_data else None


def decode_cache_value(raw: Any) -> dict[str, Any] | None:
    """Parsed cached object, or ``None`` when the value is absent or unusable.

    Unusable cache data is not an error: the caller read-throughs to durable
    state and conditionally replaces the projection.
    """
    if raw is None:
        return None
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


__all__ = ["decode_cache_value", "encode_cache_value", "pack_cache_value", "unpack_cache_value"]
