"""W1177: whether a channel's agent program runs on this machine, so the relay heartbeats only an agent that runs.

The coordinator, 7 Dec 2026 about 10:32Z, with the operator live on it: "an agent quit by hand never shows
Stopped/Resume. The relay heartbeats every channel it serves (problem_board_workers.heartbeat_at) whether or not the
agent's program runs". The board's ``seen`` stays true, so it never offers Resume. The relay now asks
:func:`program_runs` before a channel's heartbeat and leaves the heartbeat out for a channel whose program is gone;
mail delivery for it is unchanged.

An agent runs when a process on this machine is its runtime's program (Claude Code: ``claude``, a script runtime
running it, or its versioned binary; Codex: ``codex``) and either names the agent's session (``--resume <id>``,
``resume <id>``) or works inside the agent's workspace (Codex also ``-C <folder inside it>``). The process
table is read once per :data:`TABLE_SECONDS` for every channel. Anything that can't be read answers ``None``
(unknown), and the relay then heartbeats as before: an agent that runs is never shown stopped because of a failed
read.

**Never a foreign path** (the operator's Mac, 7 Dec 2026 about 14:00Z: macOS asked whether "python3.11 would like to
access files in your Documents folder", and the same for other folders, while she did nothing). Only the agent's own
workspace is resolved. A process's working directory is compared as the text ``/proc`` or ``lsof`` reports, never
resolved, stat'ed or opened: a person's own session in ``~/Documents`` is simply not this agent's, and no
filesystem call is made for it.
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
_table: dict[str, object] = {"at": float("-inf"), "rows": None, "cwds": {}}   # cwds: pid -> folder, per table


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


def _codex_cli_daemon(words: Sequence[str]) -> bool:
    """A Codex server that is never an agent's own process: the CLI's managed background server or its watcher, and
    the short-lived `codex app-server --stdio` this client starts itself to read the account's quota (codex_quota.py)
    and to wake a Codex agent (codex_queue.py). Seen in the table, that probe made every Codex agent unknown for the
    moment it ran, so an agent with no process kept its heartbeat whenever a probe was running."""

    if words[:1] != ["app-server"]:
        return False
    return words[1:2] == ["daemon"] or "--managed-daemon" in words or list(words) == ["app-server", "--stdio"]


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


def _roots(workspace: str) -> tuple[str, ...]:
    """The workspace as written and as resolved: the only path this module ever resolves (it is the agent's own)."""

    try:
        written = os.path.normpath(os.path.abspath(workspace))
        resolved = os.path.realpath(workspace)
    except (OSError, ValueError):
        return ()
    return tuple(dict.fromkeys((written, resolved)))


def _inside(path: str, workspace: str, roots: Sequence[str] | None = None) -> bool:
    """Whether ``path`` is the workspace or a folder inside it (an agent started from <workspace>/applications runs
    too; claude-e-main's review of #1276).

    ``path`` is compared as text only: ``os.path.normpath`` touches no file, and a relative or empty path is never
    inside. Nothing outside the agent's workspace is ever resolved or stat'ed (macOS privacy prompts).
    """

    if not path or not os.path.isabs(path):
        return False
    folder = os.path.normpath(path)
    for root in (roots if roots is not None else _roots(workspace)):
        if folder == root or folder.startswith(root.rstrip(os.sep) + os.sep):
            return True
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
            _table["rows"], _table["at"], _table["cwds"] = _ps_rows(subprocess.run), now, {}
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
    unplaced = False
    roots = _roots(workspace) if workspace else ()
    for pid, args in rows:
        words = _program_words(args, program)
        if words is None:
            continue
        if runtime_kind == "codex" and _codex_cli_daemon(words):
            # The Codex CLI's own background server (0.175 and later starts one per account), which serves the CLI's
            # sessions, each still running as its own `codex resume <id>` process found here; or this client's own
            # quota and wake probe. Neither is an agent, and counting it as the Codex app's server made every Codex
            # agent on the machine unknown, so each kept its heartbeat and read as running with no Start on the board.
            continue
        if _names_session(words, runtime_kind, session_id):
            return True
        if runtime_kind == "codex" and workspace and _inside(_codex_folder(words), workspace, roots):
            return True
        if runtime_kind == "codex" and words[:1] == ["app-server"]:
            # A Codex app (IDE or desktop) serves its sessions from one process naming no folder or session: it may
            # be this agent, so it can't be told (claude-e-main's review of #1276). Unknown keeps the heartbeat.
            unplaced = True
        candidates.append(pid)
    if not candidates:
        return False
    if not workspace:
        return None
    folders = _folders(candidates, run, cwd_of)
    if folders is None:
        return None
    if any(_inside(folders.get(pid, ""), workspace, roots) for pid in candidates):
        return True
    return None if unplaced else False


def _folders(pids: Sequence[int], run: Callable[..., "subprocess.CompletedProcess[str]"] | None,
             cwd_of: Callable[[int], str] | None) -> Mapping[int, str] | None:
    """Each candidate's working directory: /proc on Linux, else lsof, kept with the shared table for its 5 s."""

    if cwd_of is not None:
        return {pid: cwd_of(pid) for pid in pids}
    if Path("/proc").is_dir():
        return {pid: _cwd_linux(pid) for pid in pids}
    if run is not None:                       # a test's own table: its own lsof, never the shared cache
        return _cwds_lsof(pids, run)
    with _lock:
        known: dict[int, str] = _table["cwds"]  # type: ignore[assignment]
        missing = [pid for pid in pids if pid not in known]
        if missing:
            found = _cwds_lsof(missing, subprocess.run)
            if found is None:
                return None
            known.update({pid: found.get(pid, "") for pid in missing})
        return {pid: known.get(pid, "") for pid in pids}


def forget() -> None:
    """Drop the shared table (tests)."""

    with _lock:
        _table["rows"], _table["at"], _table["cwds"] = None, float("-inf"), {}


__all__ = ["PROGRAMS", "TABLE_SECONDS", "forget", "program_runs"]
