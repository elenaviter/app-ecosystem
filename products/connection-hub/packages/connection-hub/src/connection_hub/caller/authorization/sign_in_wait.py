# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Wait for a server that is away for a moment while a sign-in begins.

Until the person has their link, nothing of a sign-in exists that a second try could harm. So a gateway that answers for
a server that restarts (502, 503, 504) or asks for fewer calls (429) is asked again within a budget shared by the steps
of one sign-in. After the link, device.py waits for the approval by its own rules.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from connection_hub.caller.errors import AuthorizationError

AWAY_STATUSES = frozenset({429, 502, 503, 504})
WAIT_AT_MOST_SECONDS = 60.0
RATE_LIMIT_AT_MOST_SECONDS = 120.0
FIRST_WAIT_SECONDS = 2.0
LONGEST_WAIT_SECONDS = 10.0

T = TypeVar("T")


def next_wait(status: int, retry_after: int | None, tries: int, remaining: float) -> float | None:
    """Seconds until the next try after ``tries`` refused ones; None when it would come after the time is over."""

    first, longest = (5.0, 30.0) if status == 429 else (FIRST_WAIT_SECONDS, LONGEST_WAIT_SECONDS)
    wait = float(retry_after) if retry_after else min(first * 2 ** (tries - 1), longest)
    return wait if wait <= remaining else None


def server_away(
    status: int, retry_after: int | None = None, details: dict[str, Any] | None = None, *, uncertain: bool = False
) -> AuthorizationError:
    if uncertain:
        message = f"The server didn't confirm the sign-in request (HTTP {status}). "
    elif status == 429:
        message = "The server is still busy (HTTP 429). "
    else:
        message = f"The server doesn't answer right now (HTTP {status}). "
    message += f"Run the same command again in {retry_after} seconds." if retry_after else "Run the same command again."
    error = AuthorizationError("oauth_server_away", message)
    error.status = status
    error.details = {**(details or {}), "status": status}
    if retry_after is not None:
        error.details["retry_after_seconds"] = retry_after
    return error


class RequestBudgetExpired(Exception):
    """The deadline canceled a request that had not finished."""


async def within_budget(request: Awaitable[T], seconds: float) -> T:
    task = asyncio.ensure_future(request)
    try:
        # Waiting and collecting the result separately lets caller cancellation
        # propagate even when the request finishes in the same event-loop turn.
        completed, _ = await asyncio.wait((task,), timeout=seconds)
        if not completed:
            raise RequestBudgetExpired
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        elif not task.cancelled():
            task.exception()


class SignInWait:
    """The deadlines all steps of one sign-in up to its link share."""

    def __init__(
        self,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        told: Callable[[int, float], None] | None = None,
    ) -> None:
        self._told = told
        self._sleep = sleep
        self._monotonic = monotonic
        started = monotonic()
        self._deadline = started + WAIT_AT_MOST_SECONDS
        self._rate_limit_deadline = started + RATE_LIMIT_AT_MOST_SECONDS

    async def ask(self, step: Callable[[], Awaitable[T]], *, retry_gateway: bool = True) -> T:
        tries = 0
        deadline = self._rate_limit_deadline
        last: AuthorizationError | None = None
        while True:
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise last if last is not None else server_away(504)
            try:
                result = await within_budget(step(), remaining)
            except RequestBudgetExpired:
                raise server_away(504, uncertain=not retry_gateway) from None
            except AuthorizationError as error:
                if self._monotonic() >= deadline:
                    raise server_away(504, uncertain=not retry_gateway) from error
                status = int(getattr(error, "status", 0) or 0)
                if status not in AWAY_STATUSES:
                    raise
                details = dict(getattr(error, "details", None) or {})
                retry_after = details.get("retry_after_seconds")
                tries += 1
                if status != 429 and not retry_gateway:
                    raise server_away(status, retry_after, details, uncertain=True) from error
                last = server_away(status, retry_after, details)
                deadline = self._rate_limit_deadline if status == 429 else self._deadline
                wait = next_wait(status, retry_after, tries, deadline - self._monotonic())
                if wait is None:
                    raise last from error
            else:
                if self._monotonic() >= deadline:
                    raise server_away(504, uncertain=not retry_gateway)
                return result
            if self._told is not None:
                self._told(status, wait)
            await self._sleep(wait)


async def patiently(wait: SignInWait | None, step: Callable[[], Awaitable[T]], *, retry_gateway: bool = True) -> T:
    """The step, repeated within ``wait``; without one it is asked once, as before."""

    return await (step() if wait is None else wait.ask(step, retry_gateway=retry_gateway))
