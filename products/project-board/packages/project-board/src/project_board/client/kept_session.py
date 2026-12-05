"""One governed MCP session kept open for a caller that makes many direct calls.

A machine's resident publishes every console answer with a governed call on the direct HTTPS route. Opening a new
MCP session for each one (profile, Card bearer, initialize) cost about a second per answer, more than the read itself
(p1 on PM Center loading, 5 Dec 2026). This keeps one session per Card and reuses it:

- the session is opened on first use, by a task of its own that holds it, so it is closed by the same task that
  opened it whichever caller's task asked for it (MCP sessions run in task groups that must exit where they entered);
- several calls may use it at once: an MCP session answers each request by its own id;
- the board's own refusal (a ``DomainError``) leaves the session as it is; any other failure (the connection, the
  bearer, the transport) drops it, and so does a call cancelled mid-flight (a caller's time limit), and the next call opens a fresh one. A failed call is never resent here: the
  caller's own failure path decides, so nothing is applied twice;
- a session older than ``max_age_seconds`` is retired at the next call (a fresh one opens for it), so a Card bearer
  never outlives its session's welcome; the retired one closes once its calls in flight end.

Every open, drop and retire is logged with the Card's profile and a code, never a bearer or a payload.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, AsyncContextManager, Callable, Mapping

from ..contract.errors import DomainError

LOGGER = logging.getLogger(__name__)

MAX_AGE_SECONDS = 300.0
OPEN_TIMEOUT_SECONDS = 30.0


class _Generation:
    """One opened session: its client, its holder task and the calls using it."""

    def __init__(self, opened_at: float) -> None:
        self.opened_at = opened_at
        self.client: Any = None
        self.ready: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.stop = asyncio.Event()
        self.task: asyncio.Task[None] | None = None
        self.in_flight = 0
        self.retired = False

    def alive(self) -> bool:
        return self.task is not None and not self.task.done() and not self.retired

    def retire(self) -> None:
        self.retired = True
        if self.in_flight == 0:
            self.stop.set()


class KeptGovernedSession:
    """``action(object_ref=, action=, payload=)`` over one kept session; ``aclose()`` ends it.

    ``opener()`` returns an async context manager that yields a client with that same ``action`` (the relay's
    direct governed client for one Card).
    """

    def __init__(self, opener: Callable[[], AsyncContextManager[Any]], *, label: str = "",
                 max_age_seconds: float = MAX_AGE_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._opener = opener
        self._label = label or "-"
        self._max_age = float(max_age_seconds)
        self._clock = clock
        self._lock = asyncio.Lock()
        self._current: _Generation | None = None
        self._closed = False

    async def action(self, *, object_ref: str, action: str, payload: Mapping[str, Any]) -> Any:
        generation = await self._acquire()
        try:
            return await generation.client.action(object_ref=object_ref, action=action, payload=dict(payload))
        except DomainError:
            raise  # the board answered: the session works
        except asyncio.CancelledError:
            # A call cut off mid-flight (a caller's time limit, a stop) leaves the session's state unknown: drop it
            # so a stalled session never fails every later answer until it retires; reopening costs one open.
            if not self._closed:
                self._drop(generation, "cancelled")
            raise
        except Exception as exc:
            self._drop(generation, getattr(exc, "code", "") or type(exc).__name__)
            raise
        finally:
            generation.in_flight -= 1
            if generation.retired and generation.in_flight == 0:
                generation.stop.set()

    async def aclose(self) -> None:
        async with self._lock:
            self._closed = True
            generation, self._current = self._current, None
        if generation is not None:
            generation.retire()
            if generation.task is not None:
                generation.stop.set()
                with contextlib.suppress(BaseException):
                    await generation.task

    async def _acquire(self) -> _Generation:
        async with self._lock:
            if self._closed:
                raise DomainError("work_session_closed", "This machine's governed session is closed.", status=503)
            current = self._current
            if current is not None and current.alive() and self._clock() - current.opened_at >= self._max_age:
                LOGGER.info("Problem Board kept session outcome=retired code=max_age profile=%s", self._label)
                current.retire()
                current = None
            if current is None or not current.alive():
                current = await self._open()
                self._current = current
            current.in_flight += 1
            return current

    async def _open(self) -> _Generation:
        generation = _Generation(self._clock())
        generation.task = asyncio.ensure_future(self._hold(generation))
        try:
            generation.client = await asyncio.wait_for(asyncio.shield(generation.ready), timeout=OPEN_TIMEOUT_SECONDS)
        except BaseException as exc:
            generation.stop.set()
            generation.task.cancel()
            # Nobody awaits the opening any more: mark its outcome read, so asyncio logs no unretrieved exception.
            generation.ready.add_done_callback(lambda f: f.cancelled() or f.exception())
            code = getattr(exc, "code", "") or type(exc).__name__
            LOGGER.warning("Problem Board kept session outcome=failed code=%s step=open profile=%s", code, self._label)
            raise
        LOGGER.info("Problem Board kept session outcome=opened code=- profile=%s", self._label)
        return generation

    async def _hold(self, generation: _Generation) -> None:
        try:
            async with self._opener() as client:
                if not generation.ready.done():
                    generation.ready.set_result(client)
                await generation.stop.wait()
        except BaseException as exc:  # noqa: BLE001 - reported to the opener, or logged once the session dies
            if not generation.ready.done():
                generation.ready.set_exception(exc)
            elif not isinstance(exc, asyncio.CancelledError):
                LOGGER.warning("Problem Board kept session outcome=dropped code=%s step=hold profile=%s",
                               getattr(exc, "code", "") or type(exc).__name__, self._label)
            if isinstance(exc, asyncio.CancelledError):
                raise

    def _drop(self, generation: _Generation, code: str) -> None:
        if not generation.retired:
            LOGGER.warning("Problem Board kept session outcome=dropped code=%s step=call profile=%s", code,
                           self._label)
        if self._current is generation:
            self._current = None
        generation.retire()


__all__ = ["KeptGovernedSession", "MAX_AGE_SECONDS"]
