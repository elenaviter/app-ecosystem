"""An agent's work measures for the board's Performance window, on the heartbeat (W1226).

The coordinator's order for W1226: the window shows a person's attention minutes, merged changes by size, AI cost and
the cost and attention per merged change; machines compute their numbers locally (counts, minutes, tokens, never
text) and report them on an existing call. The operator, 8 Dec 2026 about 02:30Z: "also if this goes to board client
now. make it an analytics module in go please". So the measuring is the Go client's (``project-board-client
analytics work-measures``, its ``internal/analytics`` package), and the relay only runs it and carries the answer:

    "work_measures": {"typed_minutes": {"YYYY-MM-DDTHH": [minute, ...]},
                      "tokens": {"YYYY-MM-DDTHH": {"<model>": [input, output, cache_read, cache_write_5m, cache_write_1h]}},
                      "merged": [{"commit": "<40 hex>", "at": "<ISO UTC>", "lines": n, "files": n}],
                      "measured_at": "<ISO UTC>"}

Minute marks, not totals, so the board merges one person's parallel sessions before it measures attention; commits
by id, so a change merged in a clone two agents share counts once. The board keeps the union of the marks and the
largest token count per hour, so a repeated beat never counts twice.

Like the console counts (console_messages.py): one registry per host, a session measured at most once per interval on
the registry's own thread, within a time budget, and a beat never waits: it carries the last answer, or nothing (never
zero) when the program, the transcript or the workspace can't be read. Every outcome is logged with its code, only
when it changes.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import functools
import json
import logging
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

REMEASURE_SECONDS = 300.0
# The program reads a day of transcript (from its end) and runs git log and numstat in the workspace's clones.
BUDGET_SECONDS = 60.0
# A beat stays small: an answer larger than this is dropped and logged.
MAX_ANSWER_BYTES = 256 * 1024


class Unmeasured(RuntimeError):
    """Why no measure was taken; ``code`` names it."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def program_path() -> str:
    """The installed project-board-client program (shipped in its wheel beside pb)."""

    try:
        import project_board_client  # type: ignore[import-not-found]
    except ImportError as exc:
        raise Unmeasured("work_measures_program_missing") from exc
    try:
        return str(project_board_client.program())
    except Exception as exc:  # noqa: BLE001 - ProgramUnavailable or an older wheel
        raise Unmeasured(str(getattr(exc, "code", "") or "work_measures_program_missing")) from exc


def measure(runtime_kind: str, session_id: str, *, repos: tuple[str, ...] = (), now: dt.datetime,
            program: Callable[[], str] = program_path,
            transcripts: Callable[[str, str], list[Path]] | None = None,
            run: Callable[..., Any] = subprocess.run, timeout: float = BUDGET_SECONDS) -> dict[str, Any]:
    """The Go program's work measures for one session; raises Unmeasured with a code."""

    if transcripts is None:
        from .console_counts import transcripts_of

        transcripts = transcripts_of
    files = [path for path in transcripts(runtime_kind, session_id) if path.is_file()]
    # The project's own clones only: a workspace may hold clones of other projects' repositories, whose merges are not
    # this project's (the first run on Mint counted 207 commits from every clone in the workspace).
    clones = [str(path) for path in repos if Path(path).is_dir()]
    if not files and not clones:
        raise Unmeasured("work_measures_nothing_to_read")
    argv = [program(), "analytics", "work-measures", "--runtime-kind", runtime_kind, "--session", session_id,
            "--now", now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")]
    for path in files:
        argv += ["--transcript", str(path)]
    for path in clones:
        argv += ["--repo", path]
    try:
        done = run(argv, capture_output=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise Unmeasured("work_measures_slow") from exc
    except OSError as exc:
        raise Unmeasured("work_measures_program_unrunnable") from exc
    output = done.stdout or b""
    if len(output) > MAX_ANSWER_BYTES:
        raise Unmeasured("work_measures_too_large")
    try:
        answer = json.loads(output)
    except ValueError as exc:
        raise Unmeasured("work_measures_answer_invalid") from exc
    value = answer.get("work_measures") if isinstance(answer, dict) and answer.get("ok") is True else None
    if done.returncode != 0 or not isinstance(value, dict):
        raise Unmeasured("work_measures_program_refused")
    return value


@dataclass
class _Entry:
    value: dict[str, Any] | None = None
    attempted_at: float | None = None
    task: asyncio.Task[None] | None = None
    last_code: str = ""


class WorkMeasures:
    """The last work measures per agent session, re-measured off the relay at most once per interval."""

    def __init__(self, *, interval_seconds: float = REMEASURE_SECONDS,
                 measure_with: Callable[..., dict[str, Any]] | None = None,
                 clock: Callable[[], float] | None = None,
                 now: Callable[[], dt.datetime] | None = None,
                 budget_seconds: float = BUDGET_SECONDS) -> None:
        self.interval_seconds = float(interval_seconds)
        self.budget_seconds = float(budget_seconds)
        self._executor: ThreadPoolExecutor | None = None
        self._measure_with = measure_with or measure
        self._clock = clock or time.monotonic
        self._now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self._entries: dict[tuple[str, str], _Entry] = {}

    def last(self, runtime_kind: str, session_id: str) -> dict[str, Any] | None:
        entry = self._entries.get((runtime_kind, session_id))
        return None if entry is None or entry.value is None else dict(entry.value)

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    def _thread(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="problem-board-work-measures")
        return self._executor

    def schedule(self, runtime_kind: str, session_id: str, *, repos: tuple[str, ...] = (),
                 worker_name: str = "-") -> asyncio.Task[None] | None:
        """Start a measure for this session when it is due; never waits for it."""

        if not runtime_kind or not session_id:
            return None
        entry = self._entries.setdefault((runtime_kind, session_id), _Entry())
        if entry.task is not None and not entry.task.done():
            return None
        if entry.attempted_at is not None and self._clock() - entry.attempted_at < self.interval_seconds:
            return None
        entry.attempted_at = self._clock()
        entry.task = asyncio.get_running_loop().create_task(
            self._measure(runtime_kind, session_id, tuple(repos), entry, worker_name),
            name="problem-board-work-measures")
        return entry.task

    async def _measure(self, runtime_kind: str, session_id: str, repos: tuple[str, ...], entry: _Entry,
                       worker_name: str) -> None:
        started = time.monotonic()
        try:
            future = asyncio.get_running_loop().run_in_executor(
                self._thread(), functools.partial(self._measure_with, runtime_kind, session_id,
                                                  repos=repos, now=self._now(),
                                                  timeout=self.budget_seconds))
            value = await future
        except Unmeasured as exc:
            entry.value = None
            self._log(entry, exc.code, worker_name)
            return
        except Exception as exc:  # noqa: BLE001 - the heartbeat goes on without the field
            entry.value = None
            self._log(entry, "work_measures_unread", worker_name, error=type(exc).__name__)
            return
        entry.value = value
        self._log(entry, "work_measures_measured", worker_name, seconds=time.monotonic() - started)

    @staticmethod
    def _log(entry: _Entry, code: str, worker_name: str, *, error: str = "", seconds: float | None = None) -> None:
        if code == entry.last_code:
            return
        entry.last_code = code
        outcome = "measured" if code == "work_measures_measured" else "unknown"
        level = logging.INFO if outcome == "measured" else logging.WARNING
        extra = f" error={error}" if error else (f" seconds={seconds:.2f}" if seconds is not None else "")
        logger.log(level, "Problem Board work measures outcome=%s code=%s worker=%s%s",
                   outcome, code, worker_name, extra)


__all__ = ["BUDGET_SECONDS", "MAX_ANSWER_BYTES", "REMEASURE_SECONDS", "Unmeasured", "WorkMeasures", "measure",
           "program_path"]
