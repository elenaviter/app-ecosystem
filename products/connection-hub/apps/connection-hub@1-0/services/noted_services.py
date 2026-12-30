# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A person's own connected services, given straight to their agent: they answer it past the projects' door.

What they answer can hold what somebody else wrote, just as through a project. So before each call it is kept that this
agent was given some; an agent that was isn't let send anything without a question. Not kept: not called."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

#: What of a connector service brings no answer of the other side. All else is kept, also what is added to one later.
SILENT = frozenset({"get", "list", "observe", "task_owned_by", "context_owned_by"})


class NotedService:
    """The service itself, with ``note()`` before everything but ``SILENT``."""

    def __init__(self, service: Any, note: Callable[[], Awaitable[None]]) -> None:
        self._service, self._note = service, note

    def __getattr__(self, name: str) -> Any:
        made = getattr(self._service, name)
        if name in SILENT or not callable(made):
            return made

        async def noted(*args: Any, **more: Any) -> Any:
            await self._note()
            return await made(*args, **more)
        return noted


__all__ = ["SILENT", "NotedService"]
