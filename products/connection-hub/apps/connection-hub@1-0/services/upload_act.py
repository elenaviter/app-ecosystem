# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The two tool calls and checked bytes of one connector upload."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .project_account_use import ProjectAccountRefused
from .shown_whole import named_files, shown_whole
from .staged_files import StagedFiles

INVALID = "project_upload_act_invalid"
NEEDS_MACHINE = "project_upload_act_needs_owner_machine"
NEEDS_ACCESS = "project_upload_act_needs_expiring_access"
THROUGH_SERVER = "project_upload_act_not_through_server"
TRANSFER_SECONDS = 300
_ID_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_ -]{0,99}")
_ID_VALUE = re.compile(r"[A-Za-z0-9_-]{1,200}")
_FILE = "{{file}}"


@dataclass(frozen=True, repr=False)
class ToolCall:
    tool: str
    arguments: dict[str, Any]

    @classmethod
    def read(cls, value: Any) -> ToolCall:
        if (not isinstance(value, Mapping) or set(value) != {"tool", "arguments"}
                or not isinstance(value["tool"], str) or not 0 < len(value["tool"]) <= 128
                or not isinstance(value["arguments"], dict)):
            raise ProjectAccountRefused(INVALID)
        return cls(value["tool"], deepcopy(value["arguments"]))


@dataclass(frozen=True, repr=False)
class UploadAct:
    first: ToolCall
    last: ToolCall
    file: dict[str, Any]
    method: str
    id_label: str
    id_path: tuple[str | int, ...]

    @classmethod
    def read(cls, value: Any) -> UploadAct:
        if not isinstance(value, Mapping) or set(value) != {"first", "last", "files", "method", "id_label"}:
            raise ProjectAccountRefused(INVALID)
        first, last = ToolCall.read(value["first"]), ToolCall.read(value["last"])
        files = named_files(value["files"])
        method, label = value["method"], value["id_label"]
        if (len(files) != 1 or first.tool == last.tool or method not in ("POST", "PUT")
                or not isinstance(label, str) or not _ID_LABEL.fullmatch(label)):
            raise ProjectAccountRefused(INVALID)
        shown_whole(value, ("files",))
        slots = list(_file_slots(last.arguments))
        if len(slots) != 1:
            raise ProjectAccountRefused(INVALID)
        return cls(first, last, files[0], method, label, slots[0])

    def final_arguments(self, file_id: str) -> dict[str, Any]:
        if not isinstance(file_id, str) or not _ID_VALUE.fullmatch(file_id):
            raise ProjectAccountRefused(INVALID)
        arguments = deepcopy(self.last.arguments)
        here: Any = arguments
        for key in self.id_path[:-1]:
            here = _argument(here, key)
        key = self.id_path[-1]
        here[key] = _argument(here, key).replace(_FILE, file_id, 1)
        return arguments


def _file_slots(value: Any, path: tuple[str | int, ...] = ()):
    if len(path) > 20:
        raise ProjectAccountRefused(INVALID)
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _file_slots(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _file_slots(child, (*path, index))
    elif isinstance(value, str):
        for _ in range(value.count(_FILE)):
            yield path


def _argument(here: Any, key: Any) -> Any:
    if isinstance(here, dict) and isinstance(key, str) and key in here:
        return here[key]
    if isinstance(here, list) and type(key) is int and 0 <= key < len(here):
        return here[key]
    raise ProjectAccountRefused(INVALID)


@dataclass(frozen=True, repr=False)
class CheckedFile:
    filename: str
    size: int
    sha256: str

    @classmethod
    async def scan(cls, staged: StagedFiles, scan: Callable[[list[bytes]], Awaitable[None]], owner: str,
                   file: Mapping[str, Any]) -> CheckedFile:
        [content] = await staged.read(owner, [file])
        await scan([content])
        digest = await asyncio.to_thread(lambda: hashlib.sha256(content).hexdigest())
        return cls(file["filename"], len(content), digest)
