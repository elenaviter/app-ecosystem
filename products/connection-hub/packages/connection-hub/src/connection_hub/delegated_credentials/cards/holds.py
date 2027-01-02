# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A hold on a person: none of their Cards answers a call until it is lifted.

An application holds a person when they may no longer use the deployment, and lifts the hold when they may again.
A hold changes no Card and ends no credential: a held Card is refused as ``grantor_held``, never as revoked, so a
client keeps its login and works again after the lift.

**The durable files are the truth**, one for each holder (``source``) and person:

    delegated-cards/v1/holds/<source>/<subject_hash>.json

A person is held while any source holds them, so nobody lifts another's hold. **Redis has a copy**, one set that every
check reads in the transaction that reads the Card, so a check makes no further round trip. The set always has a
fixed member (``HOLDS_KNOWN``). A set without it says nothing about anybody: readers treat it like a Redis run that
was not swept, and the sweep (``cards/reconcile.py``) writes it anew from the files. A lost set never lets anyone in.

A hold is written to Redis first and then to the files, a lift to the files first: whatever stops in between leaves the
person held, and the caller repeats it.

An application whose own records say who is held may name them too (``also_held_by``). Then somebody it holds counts as
held from the moment its record is saved, whether or not the file came to be. Each change in Redis writes an entry in the change stream that names no Card, in
the same step, so every process asks again for each connection it has open.
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from ..change_signal import change_entry_args, with_change_entries
from ..durable_io import list_child_names, read_json_or_none, unlink_guarded_async, write_json_atomic
from .cache import HOLDS_KNOWN, DelegatedCardRuntimeCache
from .store import CardStorageError, subject_hash_for, validated_subject_hash

HOLDS_DIRNAME = "holds"
_SOURCE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_FILE_PATTERN = re.compile(r"^([0-9a-f]{64})\.json$")
# A person's files or the whole set may change while they are read. Each further try means another writer finished.
_TRIES = 20

#: source -> the ids it holds now, by its own records. For this process.
_ALSO_HELD: dict[str, Callable[[], Awaitable[Iterable[str]]]] = {}


def also_held_by(source: str, read: Callable[[], Awaitable[Iterable[str]]] | None) -> None:
    """Name the records of an application that holds people, before this process answers a call; ``None`` ends it.

    ``read`` gives every form of each held person's id. It is asked when the set is written anew and when a hold
    changes, never at a check. When it raises, the set isn't written, and no Card answers a call until it is.
    """
    if read is None:
        _ALSO_HELD.pop(_source(source), None)
    else:
        _ALSO_HELD[_source(source)] = read


async def _held_elsewhere() -> set[str]:
    return {subject_hash_for(subject) for read in list(_ALSO_HELD.values()) for subject in await read()}

# KEYS[1] the set, KEYS[2] its version; ARGV[1] what to do, ARGV[2] the person. The version moves with every change, so
# a rebuild that read the files before it is refused. A set that was lost stays without its fixed member.
_CHANGE_LUA = """
redis.call('INCR', KEYS[2])
redis.call(ARGV[1], KEYS[1], ARGV[2])
return 1
"""

# KEYS as above; ARGV[1] the version the files were read at, then how many members follow, then the members.
_REBUILD_LUA = """
if (redis.call('GET', KEYS[2]) or '0') ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[1])
for i = 3, 2 + tonumber(ARGV[2]) do redis.call('SADD', KEYS[1], ARGV[i]) end
return 1
"""


class HoldsChanging(CardStorageError):
    """Other holds were written all the while; nothing was decided, and the caller tries again."""


def _source(source: str) -> str:
    value = str(source or "").strip()
    if not _SOURCE_PATTERN.match(value):
        raise CardStorageError("hold_source_invalid")
    return value


def _folder(store: Any, source: str) -> Any:
    return store.root / HOLDS_DIRNAME / _source(source)


async def _sources(store: Any) -> list[str]:
    return [name for name in await list_child_names(store.root / HOLDS_DIRNAME) if _SOURCE_PATTERN.match(name)]


async def _is_held(store: Any, subject_hash: str) -> bool:
    for source in await _sources(store):
        if await read_json_or_none(_folder(store, source) / f"{subject_hash}.json") is not None:
            return True
    return subject_hash in await _held_elsewhere()


async def held_subject_hashes(store: Any) -> set[str]:
    """Everybody whom any source holds: from the files, and from the records named with ``also_held_by``."""
    files = {match.group(1) for source in await _sources(store)
             for name in await list_child_names(_folder(store, source)) if (match := _FILE_PATTERN.match(name))}
    return files | await _held_elsewhere()


async def hold_grantor(cache: DelegatedCardRuntimeCache, store: Any, *, subjects: Iterable[str], source: str,
                       now: float | None = None) -> None:
    """Hold a person. ``subjects``: every form their id has on a Card. Repeating it changes nothing.

    Every form is held in Redis before the first file is touched, so slow files don't delay it. When this raises, the
    person may be held in Redis and not yet in the files: repeat it.
    """
    hashes = _hashes(subjects)
    for subject_hash in hashes:
        await _write(cache, subject_hash, held=True)
    for subject_hash in hashes:
        path = _folder(store, source) / f"{subject_hash}.json"
        if await read_json_or_none(path) is None:
            await write_json_atomic(path, {"held_at": int(time.time() if now is None else now)})
        await _copy(cache, store, subject_hash)


async def lift_grantor(cache: DelegatedCardRuntimeCache, store: Any, *, subjects: Iterable[str], source: str) -> None:
    """Lift this source's hold. Another source's hold on the same person stays."""
    for subject_hash in _hashes(subjects):
        await unlink_guarded_async(_folder(store, source) / f"{subject_hash}.json")
        await _copy(cache, store, subject_hash)


def _hashes(subjects: Iterable[str]) -> list[str]:
    names = {str(subject or "").strip() for subject in subjects}
    if not names or "" in names:
        raise CardStorageError("hold_subject_invalid")
    return sorted(validated_subject_hash(subject_hash_for(name)) for name in names)


async def _write(cache: DelegatedCardRuntimeCache, subject_hash: str, *, held: bool) -> None:
    await cache.redis.eval(
        with_change_entries(_CHANGE_LUA), 3, cache.holds_key(), cache.holds_version_key(),
        cache.changes_stream_key(), "SADD" if held else "SREM", subject_hash, *change_entry_args([("", "", False)]))


async def _copy(cache: DelegatedCardRuntimeCache, store: Any, subject_hash: str) -> None:
    """Bring one person's state from the files to Redis, until the files still say what was written there."""
    held = await _is_held(store, subject_hash)
    for _ in range(_TRIES):
        await _write(cache, subject_hash, held=held)
        before, held = held, await _is_held(store, subject_hash)
        if held == before:
            return
    raise HoldsChanging("holds_changing")


async def rebuild_holds(cache: DelegatedCardRuntimeCache, store: Any) -> int:
    """Write the whole set from the files and return how many people are held. Only then is the set believed."""
    for _ in range(_TRIES):
        version = await cache.redis.get(cache.holds_version_key())
        version = version.decode("utf-8") if isinstance(version, (bytes, bytearray)) else str(version or "0")
        held = await held_subject_hashes(store)
        members = [HOLDS_KNOWN, *sorted(held)]
        if int(await cache.redis.eval(
                with_change_entries(_REBUILD_LUA), 3, cache.holds_key(), cache.holds_version_key(),
                cache.changes_stream_key(), version, len(members), *members,
                *change_entry_args([("", "", False)])) or 0):
            return len(held)
    raise HoldsChanging("holds_changing")


__all__ = ["HoldsChanging", "also_held_by", "held_subject_hashes", "hold_grantor", "lift_grantor", "rebuild_holds"]
