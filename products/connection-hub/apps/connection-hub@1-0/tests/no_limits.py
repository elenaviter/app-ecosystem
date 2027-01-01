# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Stands in for ``OutsideLimits`` where a test is about something else, and notes what was counted."""

from __future__ import annotations


class NoLimits:
    def __init__(self) -> None:
        self.tries: list[str] = []
        self.looks = 0
        self.refusal: Exception | None = None   # what the next try hears
        self.full: Exception | None = None

    async def tried(self, owner: str) -> None:
        self.tries.append(owner)
        if self.refusal is not None:
            raise self.refusal

    async def has_room(self, _kept) -> None:
        self.looks += 1
        if self.full is not None:
            raise self.full
