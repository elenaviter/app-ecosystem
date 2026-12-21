"""Who fills the disk: the largest temporary folders and whose they are, read-only (W335).

On 16 Dec 2026 dev-main's free disk fell four times in a day, and each time a coordinator found the cause by hand:
agents' own folders under ``/private/tmp`` (keeper round folders, Claude Code session scratchpads holding superseded
builds, worktrees and Go caches left in them), then asked each owner by name. The low-disk records now carry that
list, so a coordinator can ask the owners at once.

Nothing here changes the host: bounded ``du -d 1`` calls and ``stat``. It never removes anything.
"""
from __future__ import annotations

import datetime as dt
import hashlib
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
# Where pb keeps each agent's workspace; the folder's name is the agent's alias (W471).
WORKSPACE_ROOTS = (Path.home() / ".kdcube/pb/workspaces", Path.home() / ".pb/workspaces")
# Entries read in one workspace root or one Claude Code folder: a bound, never a full walk.
ENTRIES_READ = 5000

# Claude Code's temporary folders, as read on spark1 and dev-main on 21 Dec 2026. This is Claude Code's own layout,
# not a documented contract: when it changes, a folder simply names no agent, never a wrong one.
#   claude-<uid>/s/<id>/                  a session's scratchpad: <id> is scratchpad_id(<session id>)
#   claude-<uid>/<cwd slug>/<session id>/ the same session's task output: <cwd slug> is its working folder with every
#                                         character other than a letter or a digit replaced by "-"
# An agent's working folder is its pb workspace, whose name is its alias: so a scratchpad names its agent through its
# session, and a slug folder names it directly.


def _is_dir(path: Path) -> bool:
    """A real folder (not a link to one); False when it cannot be read: another user's folder in a shared ``/tmp`` makes
    ``Path.is_dir`` raise ``PermissionError`` on Python 3.12."""
    try:
        return stat_mod.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def scratchpad_id(session_id: str) -> str:
    """The id of a Claude Code session's scratchpad folder (``claude-<uid>/s/<id>``)."""
    return str(int(hashlib.sha256(session_id.encode()).hexdigest()[:16], 16) % 10**12)


def cwd_slug(path: str) -> str:
    """The name Claude Code gives a working folder under ``claude-<uid>/``."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _entries(folder: Path) -> list[os.DirEntry]:
    try:
        out = []
        with os.scandir(folder) as it:
            for i, entry in enumerate(it):
                if i >= ENTRIES_READ:
                    break
                out.append(entry)
        return out
    except OSError:
        return []


def workspace_aliases(roots: Sequence[Path] = WORKSPACE_ROOTS) -> dict[str, str]:
    """``{cwd slug: alias}`` for every pb workspace folder under ``roots`` (the path as written and as resolved)."""
    slugs: dict[str, str] = {}
    for root in roots:
        for entry in _entries(root):
            if not _is_dir(Path(entry.path)):
                continue
            for form in {entry.path, os.path.realpath(entry.path)}:
                slugs[cwd_slug(form)] = entry.name
    return slugs


def claude_sessions(claude_dir: Path, slugs: dict[str, str]) -> dict[str, dict]:
    """``{scratchpad id: {"session", "alias"}}`` for every session folder under ``claude_dir``'s slug folders; the
    alias is None when the slug matches no pb workspace."""
    found: dict[str, dict] = {}
    for slug in _entries(claude_dir):
        if slug.name == "s" or not _is_dir(Path(slug.path)):
            continue
        alias = slugs.get(slug.name)
        for session in _entries(Path(slug.path)):
            if _is_dir(Path(session.path)):
                found[scratchpad_id(session.name)] = {"session": session.name, "alias": alias}
    return found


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


def owner(path: Path, known: Sequence[str] = ()) -> dict:
    """Whose a folder is, as far as it can be read: its POSIX user, and the agent aliases ``known`` gives (from a Claude
    Code session) or its path or a worktree's gitdir names (the folder itself, or one of its direct entries); plus its
    last write (the newest mtime of the folder and its direct entries)."""
    try:
        st = path.stat()
    except OSError:
        return {"user": None, "agents": [], "last_write": None}
    try:
        user = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        user = str(st.st_uid)
    agents = set(known) | set(_ALIAS.findall(str(path)))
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


def _sized(run: Callable[[Sequence[str], float], tuple[int, str]], folder: Path, timeout: float,
           depth: int = 1) -> dict[str, int]:
    """``du -k -x -d <depth> <folder>``: every sub-folder's size in kilobytes down to ``depth``, the folder itself left
    out. One argument, however many entries: a shared ``/tmp`` can hold a hundred thousand (spark1, 21 Dec 2026), far
    past the argument limit of one ``du`` naming each."""
    if timeout <= 0:
        return {}
    _rc, out = run(["du", "-k", "-x", "-d", str(depth), str(folder)], timeout)
    sizes = parse_du(out)
    sizes.pop(str(folder), None)
    return {path: kb for path, kb in sizes.items() if _is_dir(Path(path))}


def _claude_entries(claude_dir: Path, sizes: dict[str, int]) -> dict[str, int]:
    """From ``du -d 2`` over a Claude Code folder: its direct sub-folders, with ``s`` replaced by its scratchpads."""
    pads = str(claude_dir / "s")
    out = {}
    for path, kb in sizes.items():
        parent = str(Path(path).parent)
        if parent == pads or (parent == str(claude_dir) and path != pads):
            out[path] = kb
    if not any(str(Path(p).parent) == pads for p in out) and pads in sizes:
        out[pads] = sizes[pads]   # no scratchpad could be sized: keep the folder whole
    return out


def largest_temp_folders(root: Path = TEMP_ROOT, *, top: int = TOP, timeout: float = DU_TIMEOUT,
                         workspace_roots: Sequence[Path] = WORKSPACE_ROOTS,
                         run: Callable[[Sequence[str], float], tuple[int, str]] = bounded_run) -> Optional[list[dict]]:
    """The ``top`` largest folders directly under ``root``, largest first, each ``{path, gb, last_write, user,
    agents}`` with ``gb`` in decimal GB, and ``session`` for a Claude Code scratchpad; None when nothing could be sized
    (no such root, ``du`` timed out or missing).

    A Claude Code folder (``claude-*``) is listed by what is inside it: each session scratchpad (``s/<id>``) and each
    other folder (a working folder's task output, ``tasks``, ...), sized by one ``du -d 2`` over it. A scratchpad
    names its session and, when the session's working folder is a pb workspace under ``workspace_roots``, its agent;
    a working folder names its agent the same way. Otherwise the agent stays unknown: it is never guessed.
    ``du`` stays on one file system (``-x``); a folder it cannot fully read is sized from what it could read. All the
    ``du`` calls share one deadline of ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    sizes = _sized(run, root, timeout)
    if not sizes:   # timed out, not run, or nothing readable: unknown, never "empty"
        return None
    known: dict[str, dict] = {}
    claude_dirs = [p for p in sizes if Path(p).name.startswith("claude-")]
    slugs = workspace_aliases(workspace_roots) if claude_dirs else {}
    for path in claude_dirs:
        claude_dir = Path(path)
        inner = _claude_entries(claude_dir, _sized(run, claude_dir, deadline - time.monotonic(), depth=2))
        if not inner:
            continue
        del sizes[path]
        sizes.update(inner)
        sessions = claude_sessions(claude_dir, slugs)
        for child in inner:
            name = Path(child).name
            if str(Path(child).parent) == str(claude_dir / "s"):
                session = sessions.get(name)
                known[child] = ({"session": session["session"],
                                 "agents": [session["alias"]] if session["alias"] else []}
                                if session else {"session": None, "agents": []})
            elif name in slugs:
                known[child] = {"agents": [slugs[name]]}
    ranked = sorted(sizes.items(), key=lambda item: (-item[1], item[0]))
    folders = []
    for path, kb in ranked[:top]:
        extra = known.get(path, {})
        entry = {"path": path, "gb": round(kb * 1024 / 1e9, 2), **owner(Path(path), extra.get("agents", ()))}
        if "session" in extra:
            entry["session"] = extra["session"]
        folders.append(entry)
    return folders


def summary(folders: Optional[list[dict]], count: int = IN_ALERT) -> str:
    """One line for an alert: ``<path> <gb> GB (<agents or user>, last write <time>)``, the largest ``count``."""
    if not folders:
        return ""
    parts = []
    for f in folders[:count]:
        whose = (", ".join(f.get("agents") or []) or (f"session {f['session']}" if f.get("session") else "")
                 or f.get("user") or "owner unknown")
        parts.append(f"{f['path']} {f['gb']:.1f} GB ({whose}, last write {f.get('last_write') or 'unknown'})")
    return "largest temp folders: " + "; ".join(parts)
