"""How many messages a person typed into each agent's console, for the heartbeat (W1175).

The operator, 6 Dec 2026, on the project's performance numbers: "right but this never included how many messages i
wrote to the agents in consoles and i write to them in consoles. others may do other way around." The board sees
only what happens on it; what a person types into an agent's console lives in that agent's own transcript on its
machine. The relay counts it there (console_counts.count_person_messages: counts and times only, never a message's
text) and each heartbeat carries the last count:

    "console_messages": {"last_hour": n, "last_day": n, "hours": {"YYYY-MM-DDTHH": n, ...}, "measured_at": "<ISO UTC>"}

``hours`` holds the last day's counts per UTC hour; the board keeps the largest count it has seen for each hour, so the
sums by day and week are exact however often a beat repeats them (W1175, the coordinator's decision of 6 Dec).

One registry serves every channel on the host, because the relay builds a new adapter per project on every poll
(the W461 lesson). A session is counted at most once per interval, on the registry's own single thread (never a
channel's store thread: a day of transcript can take seconds to parse, and that channel's mail would wait behind
it), within a time budget, and a beat never waits for it: it carries the last count, or nothing until the first one lands, and nothing when the transcript cannot be
found or read (unknown, never zero). Every outcome is logged with its code, only when it changes.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import functools
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

from .console_counts import count_person_messages

logger = logging.getLogger(__name__)

REMEASURE_SECONDS = 300.0
# A count that takes longer is dropped and tried again next interval.
BUDGET_SECONDS = 30.0


@dataclass
class _Entry:
    value: dict[str, Any] | None = None
    attempted_at: float | None = None
    task: asyncio.Task[None] | None = None
    last_code: str = ""


class ConsoleMessageCounts:
    """The last count per agent session, recounted off the relay at most once per interval."""

    def __init__(self, *, interval_seconds: float = REMEASURE_SECONDS,
                 count: Callable[..., dict | None] | None = None,
                 clock: Callable[[], float] | None = None,
                 now: Callable[[], dt.datetime] | None = None,
                 budget_seconds: float = BUDGET_SECONDS) -> None:
        self.interval_seconds = float(interval_seconds)
        self.budget_seconds = float(budget_seconds)
        # One thread for every count on the host: counts queue behind each other, never behind a channel's mail.
        self._executor: ThreadPoolExecutor | None = None
        self._count = count or count_person_messages
        self._clock = clock or time.monotonic
        self._now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self._entries: dict[tuple[str, str], _Entry] = {}

    def last(self, runtime_kind: str, session_id: str) -> dict[str, Any] | None:
        entry = self._entries.get((runtime_kind, session_id))
        return None if entry is None or entry.value is None else dict(entry.value)

    def close(self) -> None:
        """Stop the counting thread with the relay; a count in progress is abandoned."""

        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    def _thread(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="problem-board-console-messages")
        return self._executor

    def schedule(self, runtime_kind: str, session_id: str, *, worker_name: str = "-") -> asyncio.Task[None] | None:
        """Start a count for this session when it is due; never waits for it."""

        if not runtime_kind or not session_id:
            return None
        entry = self._entries.setdefault((runtime_kind, session_id), _Entry())
        if entry.task is not None and not entry.task.done():
            return None
        if entry.attempted_at is not None and self._clock() - entry.attempted_at < self.interval_seconds:
            return None
        entry.attempted_at = self._clock()
        entry.task = asyncio.get_running_loop().create_task(
            self._measure(runtime_kind, session_id, entry, worker_name),
            name="problem-board-console-messages")
        return entry.task

    async def _measure(self, runtime_kind: str, session_id: str, entry: _Entry, worker_name: str) -> None:
        now = self._now()
        started = time.monotonic()
        try:
            future = asyncio.get_running_loop().run_in_executor(
                self._thread(), functools.partial(self._count, runtime_kind, session_id, now=now))
            done, _ = await asyncio.wait({future}, timeout=self.budget_seconds)
            if not done:
                # Not cancelled (a thread cannot be): its late answer is dropped, and any failure retrieved.
                future.add_done_callback(lambda f: f.cancelled() or f.exception())
                entry.value = None
                self._log(entry, "work_relay_console_messages_slow", worker_name,
                          seconds=time.monotonic() - started)
                return
            counts = future.result()
        except Exception as exc:  # noqa: BLE001 - the heartbeat goes on without the field
            entry.value = None
            self._log(entry, "work_relay_console_messages_unread", worker_name, error=type(exc).__name__)
            return
        if counts is None:
            entry.value = None
            self._log(entry, "work_relay_console_transcript_not_found", worker_name)
            return
        entry.value = {"last_hour": int(counts["last_hour"]), "last_day": int(counts["last_day"]),
                       "measured_at": now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if isinstance(counts.get("hours"), dict):
            entry.value["hours"] = {str(hour): int(n) for hour, n in counts["hours"].items()}
        self._log(entry, "console_messages_counted", worker_name, seconds=time.monotonic() - started)

    @staticmethod
    def _log(entry: _Entry, code: str, worker_name: str, *, error: str = "", seconds: float | None = None) -> None:
        if code == entry.last_code:
            return
        entry.last_code = code
        outcome = "counted" if code == "console_messages_counted" else "unknown"
        level = logging.INFO if outcome == "counted" else logging.WARNING
        extra = f" error={error}" if error else (f" seconds={seconds:.2f}" if seconds is not None else "")
        logger.log(level, "Problem Board console messages outcome=%s code=%s worker=%s%s",
                   outcome, code, worker_name, extra)
