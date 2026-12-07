"""W1177: whether a channel's agent program runs on this machine, so the relay heartbeats only an agent that runs.

The coordinator, 7 Dec 2026 about 10:32Z, with the operator live on it: "an agent quit by hand never shows
Stopped/Resume. The relay heartbeats every channel it serves (problem_board_workers.heartbeat_at) whether or not the
agent's program runs". The board's ``seen`` stays true, so it never offers Resume. The relay now asks
:func:`program_runs` before a channel's heartbeat and leaves the heartbeat out for a channel whose program is gone;
mail delivery for it is unchanged.

An agent runs when a process on this machine is its runtime's program (Claude Code: ``claude``, a script runtime
running it, or its versioned binary; Codex: ``codex``) and either names the agent's session (``--resume <id>``,
``resume <id>``) or has the agent's workspace as its working directory (Codex also ``-C <workspace>``). The process
table is read once per :data:`TABLE_SECONDS` for every channel. Anything that can't be read answers ``None``
(unknown), and the relay then heartbeats as before: an agent that runs is never shown stopped because of a failed
read.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, Sequence

TABLE_SECONDS = 5.0
PROGRAMS = {"claude-code": "claude", "codex": "codex"}
_SCRIPT_RUNTIMES = ("node", "bun")

_lock = threading.Lock()
_table: dict[str, object] = {"at": float("-inf"), "rows": None}


def _program_words(args: str, program: str) -> list[str] | None:
    """The words after the program when ``args`` runs ``program``, or None."""

    words = (args or "").split()
    if not words:
        return None
    first = os.path.basename(words[0])
    if first == program:
        return words[1:]
    if first in _SCRIPT_RUNTIMES and len(words) > 1 and os.path.basename(words[1]) == program:
        return words[2:]
    # Claude Code's own installer runs a versioned binary: ~/.local/share/claude/versions/2.1.337
    if program == "claude" and "/claude/versions/" in words[0]:
        return words[1:]
    return None


def _names_session(words: Sequence[str], runtime_kind: str, session_id: str) -> bool:
    if not session_id:
        return False
    for index, word in enumerate(words[:-1]):
        if runtime_kind == "claude-code" and word in ("--resume", "-r") and words[index + 1] == session_id:
            return True
        if runtime_kind == "codex" and word == "resume" and words[index + 1] == session_id:
            return True
    return any(word in (f"--resume={session_id}",) for word in words)


def _codex_folder(words: Sequence[str]) -> str:
    for index, word in enumerate(words[:-1]):
        if word in ("-C", "--cd"):
            return words[index + 1]
    return ""


def _same(path: str, workspace: str) -> bool:
    try:
        return bool(path) and os.path.realpath(path) == os.path.realpath(workspace)
    except (OSError, ValueError):
        return False


def _ps_rows(run: Callable[..., "subprocess.CompletedProcess[str]"]) -> list[tuple[int, str]] | None:
    try:
        result = run(["ps", "-A", "-ww", "-o", "pid=,args="], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    rows: list[tuple[int, str]] = []
    for line in (result.stdout or "").splitlines():
        parts = line.strip().split(None, 1)
        if parts and parts[0].isdigit():
            rows.append((int(parts[0]), parts[1] if len(parts) > 1 else ""))
    return rows


def _rows(run: Callable[..., "subprocess.CompletedProcess[str]"] | None, clock: Callable[[], float]) -> list | None:
    if run is not None:                       # a test's own table: never the shared cache
        return _ps_rows(run)
    with _lock:
        now = clock()
        if _table["rows"] is None or now - float(_table["at"]) >= TABLE_SECONDS:  # type: ignore[arg-type]
            _table["rows"], _table["at"] = _ps_rows(subprocess.run), now
        return _table["rows"]  # type: ignore[return-value]


def _cwd_linux(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{int(pid)}/cwd")
    except (OSError, ValueError):
        return ""


def _cwds_lsof(pids: Sequence[int], run: Callable[..., "subprocess.CompletedProcess[str]"]) -> Mapping[int, str] | None:
    """Working directories of a few processes where /proc is missing (macOS), or None when lsof can't answer."""

    if not pids:
        return {}
    try:
        result = run(["lsof", "-a", "-d", "cwd", "-Fpn", "-p", ",".join(str(p) for p in pids)],
                     capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode not in (0, 1) or (result.returncode == 1 and not result.stdout):
        return None if result.returncode != 1 else {}
    found: dict[int, str] = {}
    pid = 0
    for line in (result.stdout or "").splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid:
            found[pid] = line[1:]
    return found


def program_runs(runtime_kind: str, session_id: str, workspace: str, *,
                 run: Callable[..., "subprocess.CompletedProcess[str]"] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 cwd_of: Callable[[int], str] | None = None) -> bool | None:
    """Whether this channel's agent program runs here: True, False, or None when it can't be told."""

    program = PROGRAMS.get(runtime_kind, "")
    if not program:
        return None
    rows = _rows(run, clock)
    if rows is None:
        return None
    candidates: list[int] = []
    for pid, args in rows:
        words = _program_words(args, program)
        if words is None:
            continue
        if _names_session(words, runtime_kind, session_id):
            return True
        if runtime_kind == "codex" and workspace and _same(_codex_folder(words), workspace):
            return True
        candidates.append(pid)
    if not workspace:
        return False if not candidates else None
    if not candidates:
        return False
    if cwd_of is not None:
        return any(_same(cwd_of(pid), workspace) for pid in candidates)
    if Path("/proc").is_dir():
        return any(_same(_cwd_linux(pid), workspace) for pid in candidates)
    cwds = _cwds_lsof(candidates, run or subprocess.run)
    if cwds is None:
        return None
    return any(_same(path, workspace) for path in cwds.values())


def forget() -> None:
    """Drop the shared table (tests)."""

    with _lock:
        _table["rows"], _table["at"] = None, float("-inf")


__all__ = ["PROGRAMS", "TABLE_SECONDS", "forget", "program_runs"]
