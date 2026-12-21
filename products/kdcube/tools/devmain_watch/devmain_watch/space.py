"""Who fills the disk: the largest temporary folders and whose they are, read-only (W335).

On 16 Dec 2026 dev-main's free disk fell four times in a day, and each time a coordinator found the cause by hand:
agents' own folders under ``/private/tmp`` (keeper round folders, Claude Code session scratchpads holding superseded
builds, worktrees and Go caches left in them), then asked each owner by name. The low-disk records now carry that
list, so a coordinator can ask the owners at once.

Nothing here changes the host: bounded ``du -d 1`` calls and ``stat``. It never removes anything.
"""
from __future__ import annotations

import datetime as dt
import os
import pwd
import re
import time
import stat as stat_mod
from pathlib import Path
from typing import Callable, Optional, Sequence

from .checks import bounded_run

TEMP_ROOT = Path("/private/tmp")
# How many folders a record lists, and how many the ACTIVE line names.
TOP = 8
IN_ALERT = 3
# One ``du`` over every candidate; a cold walk of a few GB of small files takes seconds, a full disk can make it slow.
DU_TIMEOUT = 60
# Children read for a folder's last write and for worktree ``.git`` files; enough for a scratchpad or a round folder.
CHILDREN_READ = 200
# An agent's workspace in a path or a gitdir: ``.../pb/workspaces/<alias>/...``.
_ALIAS = re.compile(r"/pb/workspaces/([^/]+)")


def _is_dir(path: Path) -> bool:
    """A real folder (not a link to one); False when it cannot be read: another user's folder in a shared ``/tmp`` makes
    ``Path.is_dir`` raise ``PermissionError`` on Python 3.12."""
    try:
        return stat_mod.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def parse_du(text: str) -> dict[str, int]:
    """``du -sk`` lines (``<kilobytes>\\t<path>``) as ``{path: kilobytes}``; lines that don't parse are skipped."""
    sizes: dict[str, int] = {}
    for line in text.splitlines():
        size, _, path = line.partition("\t")
        if size.strip().isdigit() and path:
            sizes[path] = int(size)
    return sizes


def _children(path: Path) -> list[Path]:
    try:
        out = []
        for i, child in enumerate(os.scandir(path)):
            if i >= CHILDREN_READ:
                break
            out.append(Path(child.path))
        return out
    except OSError:
        return []


def _gitdir(git_file: Path) -> Optional[str]:
    """The ``gitdir:`` a worktree's ``.git`` file names; None for a ``.git`` folder or an unreadable file."""
    try:
        st = os.lstat(git_file)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_size > 4096:
            return None
        line = git_file.read_text(errors="replace").strip()
    except OSError:
        return None
    return line[len("gitdir:"):].strip() if line.startswith("gitdir:") else None


def owner(path: Path) -> dict:
    """Whose a folder is, as far as it can be read: its POSIX user, and the agent aliases its path or a worktree's
    gitdir names (the folder itself, or one of its direct entries); plus its last write (the newest mtime of the folder
    and its direct entries)."""
    try:
        st = path.stat()
    except OSError:
        return {"user": None, "agents": [], "last_write": None}
    try:
        user = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        user = str(st.st_uid)
    agents = set(_ALIAS.findall(str(path)))
    newest = st.st_mtime
    for child in [path] + _children(path):
        if child != path:
            try:
                newest = max(newest, child.lstat().st_mtime)
            except OSError:
                pass
        gitdir = _gitdir(child / ".git") if _is_dir(child) else None
        if gitdir:
            agents.update(_ALIAS.findall(gitdir))
    last = dt.datetime.fromtimestamp(newest, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"user": user, "agents": sorted(agents), "last_write": last}


def _sized(run: Callable[[Sequence[str], float], tuple[int, str]], folder: Path, timeout: float) -> dict[str, int]:
    """``du -k -x -d 1 <folder>``: every direct sub-folder's size in kilobytes, the folder itself left out. One
    argument, however many entries: a shared ``/tmp`` can hold a hundred thousand (spark1, 21 Dec 2026), far past the
    argument limit of one ``du`` naming each."""
    if timeout <= 0:
        return {}
    _rc, out = run(["du", "-k", "-x", "-d", "1", str(folder)], timeout)
    sizes = parse_du(out)
    sizes.pop(str(folder), None)
    return {path: kb for path, kb in sizes.items() if _is_dir(Path(path))}


def largest_temp_folders(root: Path = TEMP_ROOT, *, top: int = TOP, timeout: float = DU_TIMEOUT,
                         run: Callable[[Sequence[str], float], tuple[int, str]] = bounded_run) -> Optional[list[dict]]:
    """The ``top`` largest folders directly under ``root``, largest first, each ``{path, gb, last_write, user,
    agents}`` with ``gb`` in decimal GB; None when nothing could be sized (no such root, ``du`` timed out or missing).

    A Claude Code folder (``claude-*``) is replaced by its session scratchpads (``claude-*/s/<id>``) when they can be
    sized, since each belongs to one session. ``du`` stays on one file system (``-x``); a folder it cannot fully read
    is sized from what it could read. All the ``du`` calls share one deadline of ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    sizes = _sized(run, root, timeout)
    if not sizes:   # timed out, not run, or nothing readable: unknown, never "empty"
        return None
    for path in [p for p in sizes if Path(p).name.startswith("claude-")]:
        sessions = Path(path) / "s"
        if not _is_dir(sessions):
            continue
        inner = _sized(run, sessions, deadline - time.monotonic())
        if inner:
            del sizes[path]
            sizes.update(inner)
    ranked = sorted(sizes.items(), key=lambda item: (-item[1], item[0]))
    return [{"path": path, "gb": round(kb * 1024 / 1e9, 2), **owner(Path(path))} for path, kb in ranked[:top]]


def summary(folders: Optional[list[dict]], count: int = IN_ALERT) -> str:
    """One line for an alert: ``<path> <gb> GB (<agents or user>, last write <time>)``, the largest ``count``."""
    if not folders:
        return ""
    parts = []
    for f in folders[:count]:
        whose = ", ".join(f.get("agents") or []) or f.get("user") or "owner unknown"
        parts.append(f"{f['path']} {f['gb']:.1f} GB ({whose}, last write {f.get('last_write') or 'unknown'})")
    return "largest temp folders: " + "; ".join(parts)
