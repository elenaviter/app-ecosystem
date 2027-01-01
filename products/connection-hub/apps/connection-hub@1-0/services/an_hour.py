# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""How much a project lets its agents write in an hour from an account that somebody lent it: two numbers, set by the project.

``agent``: what one agent sends without a question from one account. ``account``: every mail the project's agents write from it
and every post, asked about or not, drafts too. Each project counts for itself. A project sets 1 to 1,000. There is no "without a limit": a 0
from before counts as at the start.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

MOST = 1000
AT_THE_START: Mapping[str, int] = {"agent": 10, "account": 30}
ADDED_AT_THE_START: Mapping[str, int] = {"agent": 200, "account": 600}


def an_hour(said: Any) -> dict[str, int]:
    """The two numbers as the application says them. One that is missing or isn't a number counts as at the start: what nobody can
    read opens nothing."""
    said = said if isinstance(said, Mapping) else {}
    return {name: said[name] if type(said.get(name)) is int and 1 <= said[name] <= MOST else most
            for name, most in AT_THE_START.items()}


__all__ = ["ADDED_AT_THE_START", "AT_THE_START", "MOST", "an_hour"]
