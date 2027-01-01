# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Files that lie in the platform's store while a call only names them: ``[{staged_ref, filename, size, sha256}]``.

This app reads them there in the name of the account's owner, so a file that was laid down for anybody else isn't found. What the
call says of a file is compared with its bytes every time: before its owner is asked, when they open it, when they say yes, and
before the call goes out. Only what they saw can leave.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any

from .project_account_use import ProjectAccountRefused
from .shown_whole import MOST_FILES, named_files

LOGGER = logging.getLogger("kdcube.connection_hub.staged_files")
GONE = "waiting_call_file_gone"
NONE = "[]"   # as a row keeps it


def place_reply(answer: Any) -> Mapping[str, Any]:
    """The provider's place or refusal in either supported MCP result form."""
    if not isinstance(answer, Mapping):
        return {}
    for key in ("structuredContent", "structured_content"):
        if isinstance(answer.get(key), Mapping):
            answer = answer[key]
            break
    else:
        content = answer.get("content")
        if isinstance(content, list) and len(content) == 1 and isinstance(content[0], Mapping) and content[0].get("type") == "text":
            body = content[0].get("text")
            if not isinstance(body, str):
                return {}
            try:
                answer = json.loads(body)
            except ValueError:
                return {}
    if not isinstance(answer, Mapping):
        return {}
    if answer.get("ok") is False:
        return answer
    ret = answer.get("ret", answer)
    if not isinstance(ret, Mapping):
        return {}
    extra = ret.get("extra")
    return extra if isinstance(extra, Mapping) and "staged_ref" in extra else ret


def named_in(arguments: Any, fields: Collection[str]) -> list[dict[str, Any]]:
    """The files this call names in the arguments that hold files."""
    if not isinstance(arguments, Mapping):
        return []
    return [one for name in fields if isinstance(arguments.get(name), list) and arguments[name] for one in named_files(arguments[name])]


def without_places(arguments: Any, fields: Collection[str]) -> Any:
    """The call for its checksum: which files, not where they lie. The same file laid down again is the same question."""
    if not isinstance(arguments, Mapping) or not any(isinstance(arguments.get(name), list) for name in fields):
        return arguments
    return {name: [{key: part for key, part in one.items() if key != "staged_ref"} if isinstance(one, Mapping) else one for one in value]
            if name in fields and isinstance(value, list) else value for name, value in arguments.items()}


def kept(files: Sequence[Mapping[str, Any]]) -> str:
    return json.dumps([dict(one) for one in files], sort_keys=True, separators=(",", ":"))


def of_row(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    return json.loads(row.get("staged") or NONE)


def beside_of(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The files named beside the call (``files_beside``), in its order, each at its newest place."""
    found: dict[int, dict[str, Any]] = {}
    for one in of_row(row):
        if "beside" in one:
            found.setdefault(one["beside"], one)
    return [found[at] for at in sorted(found)]


def with_new_places(before: str | None, now: str | None) -> str:
    """The same call asked again names the same files, perhaps laid down anew. Both places stay known, the newest first."""
    files = json.loads(now or NONE)
    places = {one["staged_ref"] for one in files}
    return kept((files + [one for one in json.loads(before or NONE) if one["staged_ref"] not in places])[:2 * MOST_FILES])


class StagedFiles:
    """``load(owner, ref)`` answers the name and the bytes, or raises ``FileNotFoundError``. ``delete(owner, ref)`` says nothing.
    ``keep(owner, ref)`` gives a place its full day from now, or raises ``FileNotFoundError``; a platform without it keeps its times."""

    def __init__(self, *, load: Callable[[str, str], Awaitable[tuple[str, bytes]]] | None = None,
                 delete: Callable[[str, str], Awaitable[None]] | None = None,
                 keep: Callable[[str, str], Awaitable[None]] | None = None) -> None:
        self._load, self._delete, self._keep = load, delete, keep

    async def read(self, owner: str, files: Sequence[Mapping[str, Any]]) -> list[bytes]:
        """Each file as the call says it is, or a refusal."""
        if files and self._load is None:
            raise ProjectAccountRefused("project_call_files_not_checked")
        found: list[bytes] = []
        for one in files:
            try:
                name, data = await self._load(owner, one["staged_ref"])
            except (FileNotFoundError, ValueError):
                raise ProjectAccountRefused(GONE) from None
            except Exception as exc:  # noqa: BLE001 - its kind only: the store is away, the file may still be there
                LOGGER.warning("[connection-hub.staged-files] a file can't be read: %s", type(exc).__name__)
                raise ProjectAccountRefused("project_waiting_unavailable", retryable=True) from None
            digest = await asyncio.to_thread(lambda held=data: hashlib.sha256(held).hexdigest())
            if name != one["filename"] or len(data) != one["size"] or digest != one["sha256"]:
                raise ProjectAccountRefused("project_call_files_are_others")
            found.append(data)
        return found

    async def keep(self, owner: str, files: Sequence[Mapping[str, Any]]) -> None:
        """Before a person is asked: the files stay as long as the question does, also one that lay there for an hour only."""
        for one in files if self._keep is not None else ():
            try:
                await self._keep(owner, one["staged_ref"])
            except (FileNotFoundError, ValueError):
                raise ProjectAccountRefused(GONE) from None
            except Exception as exc:  # noqa: BLE001 - its kind only: the store is away, the file may still be there
                LOGGER.warning("[connection-hub.staged-files] a file can't be kept longer: %s", type(exc).__name__)
                raise ProjectAccountRefused("project_waiting_unavailable", retryable=True) from None

    async def gone(self, owner: str, files: Sequence[Mapping[str, Any]]) -> bool:
        """Whether one of them lies nowhere any more, in none of its places."""
        there: dict[tuple[str, str], bool] = {}
        for one in files:
            which = (one["filename"], one["sha256"])
            if there.get(which):
                continue
            try:
                await self.read(owner, [one])
                there[which] = True
            except ProjectAccountRefused as refusal:
                there[which] = refusal.reason != GONE
        return not all(there.values())

    async def drop(self, owner: str, files: Sequence[Mapping[str, Any]]) -> bool:
        """Nobody needs them any more. What can't be deleted now goes when its time in the store is over."""
        dropped = self._delete is not None or not files
        for one in files if self._delete is not None else ():
            try:
                await self._delete(owner, one["staged_ref"])
            except Exception as exc:  # noqa: BLE001 - its kind only
                dropped = False
                LOGGER.warning("[connection-hub.staged-files] a file can't be deleted: %s", type(exc).__name__)
        return dropped


__all__ = ["GONE", "NONE", "StagedFiles", "beside_of", "kept", "named_in", "of_row", "with_new_places", "without_places"]
