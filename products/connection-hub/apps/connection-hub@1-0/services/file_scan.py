# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A file goes out through a person's account only after a virus scanner has really answered for it.

The scanner is the one this app's own setting ``file_scan`` names (``host``, ``port``, ``timeout_seconds``). Only its plain "OK"
lets a file through. Without the setting, without an answer or with any other word nothing is asked and nothing goes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .project_account_use import ProjectAccountRefused

LOGGER = logging.getLogger("kdcube.connection_hub.file_scan")
AT_ONCE, _CHUNK = 2, 64 * 1024
_slots: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}
_ANSWER_MOST = 4096   # a word, or a name of a virus


@dataclass(frozen=True)
class Scanner:
    host: str = ""
    port: int = 3310
    timeout_seconds: float = 30.0

    @classmethod
    def read(cls, setting: Any) -> Scanner:
        """A setting nobody can use names no scanner, and then no file goes."""
        try:
            read = cls(str(setting["host"] or "").strip(), int(setting.get("port") or cls.port),
                       float(setting.get("timeout_seconds") or cls.timeout_seconds)) if isinstance(setting, Mapping) else cls()
        except (KeyError, TypeError, ValueError):
            return cls()
        return read if 0 < read.port < 65536 and 0 < read.timeout_seconds <= 120 else cls()

    async def __call__(self, files: Sequence[bytes]) -> None:
        """Returns when each file is clean, all within one time limit. The refusal names no file and no virus."""
        if not self.host:
            raise ProjectAccountRefused("project_call_files_not_checked")
        loop = asyncio.get_running_loop()
        for old in [known for known in _slots if known.is_closed()]:
            del _slots[old]
        try:
            async with asyncio.timeout(self.timeout_seconds), _slots.setdefault(loop, asyncio.Semaphore(AT_ONCE)):
                answers = [await self._word(one) for one in files]
        except Exception as exc:  # noqa: BLE001 - whatever kept it from answering, the file isn't checked
            LOGGER.error("[connection-hub.file-scan] no answer: %s", type(exc).__name__)
            raise ProjectAccountRefused("project_call_files_not_checked", retryable=True) from None
        if any(answer.endswith(" FOUND") for answer in answers):
            LOGGER.warning("[connection-hub.file-scan] a file with a virus was refused")
            raise ProjectAccountRefused("project_call_files_have_a_virus")
        if any(answer != "stream: OK" for answer in answers):
            LOGGER.error("[connection-hub.file-scan] an answer that is neither yes nor no")
            raise ProjectAccountRefused("project_call_files_not_checked", retryable=True)

    async def _word(self, data: bytes) -> str:
        """The scanner's own word, by its protocol for a stream: each part after its length, and an empty one at the end."""
        reader, writer = await asyncio.open_connection(self.host, self.port, limit=_ANSWER_MOST)
        try:
            writer.write(b"zINSTREAM\0")
            for start in range(0, len(data), _CHUNK):
                part = data[start:start + _CHUNK]
                writer.write(len(part).to_bytes(4, "big") + part)
                await writer.drain()
            writer.write(bytes(4))
            await writer.drain()
            # its whole answer, up to the sign it ends with: a part of one, or one without an end, is none
            return (await reader.readuntil(b"\0")).rstrip(b"\0\n").decode("utf-8", "replace")
        finally:
            writer.close()


__all__ = ["Scanner"]
