"""Phase 2: remove, by rule, what the board teams fill and nobody uses, and report what it freed.

What it may remove (agreed with the watch's owners, see the README) and nothing else:

- Docker build cache beyond 2 GB, the most recently used kept (``docker builder prune --reserved-space 2GB``; the cache
  regrows by several GB with each platform rebuild, so an age limit alone would not bound it);
- dangling images (``docker image prune``; never ``-a``: a tagged image no container uses can still be a tool's);
- watch and tidy source folders beyond the two newest and the one a launchd agent runs from;
- agent scratchpad folders (``/private/tmp/claude-<uid>/<workspace>/<session>/``) with nothing written for 3 days, no
  file open in them, and no session transcript written for 3 days (the session is not running). Transcripts are never
  touched.

It never runs during a runtime window (the watch's ``WINDOW`` lock, or a running ``kdcube``, compose or build), and while
it acts it holds that lock itself, so the watch and the other teams see it. A dry run (the default) changes nothing and
says what it would remove. Every outcome is logged on stderr as ``devmain_tidy.<step> outcome=<code>``, with sizes and
paths of what it removes, never a file's content; each run appends one line to ``tidy.jsonl``.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from devmain_tidy.record import log

TIDY_FILE = "tidy.jsonl"
DOCKER_TIMEOUT_S = 600
SCRATCH_IDLE_DAYS = 3
BUILD_CACHE_KEEP = "2GB"
KEEP_SOURCES = 2
SOURCE_ROOTS = (".kdcube/devmain-watch-src", ".kdcube/devmain-tidy-src")
LAUNCH_AGENTS = ("tech.kdcube.devmain-watch", "tech.kdcube.devmain-tidy")
# The WINDOW line is "<project> <item> <start> <end>", the watch's format; the installer names the project and item.
WINDOW_PROJECT = "devmain-tidy"
WINDOW_ITEM = "tidy"
# The same processes the watch treats as a window (devmain_watch.checks.WINDOW_PROCESS), kept here so the tidy runs from
# its own export without the watch's package on its path.
WINDOW_PROCESS = re.compile(r"kdcube (refresh|start|stop|reload|bundle)\b|docker[- ]compose|docker build|buildx")
RECLAIMED = re.compile(r"Total reclaimed space:\s*([0-9.]+)\s*([kKMGT]?i?B)")
UNITS = {"B": 1, "kB": 1e3, "KB": 1e3, "KiB": 1024, "MB": 1e6, "MiB": 1024 ** 2, "GB": 1e9, "GiB": 1024 ** 3,
         "TB": 1e12, "TiB": 1024 ** 4}


@dataclass
class Machine:
    """What a tidy reads and changes on the machine; tests replace each part."""
    home: Path = field(default_factory=Path.home)
    scratch: Path = field(default_factory=lambda: Path(f"/private/tmp/claude-{os.getuid()}"))
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run
    disk_free: Callable[[str], int] = lambda path: shutil.disk_usage(path).free
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)
    remove_tree: Callable[[Path], None] = shutil.rmtree

    @property
    def window(self) -> Path:
        return self.home / ".kdcube/devmain-watch/WINDOW"


def _reclaimed(text: str) -> int:
    found = RECLAIMED.search(text or "")
    return int(float(found.group(1)) * UNITS.get(found.group(2), 1)) if found else 0


def _tree_kib(machine: Machine, path: Path) -> int:
    done = machine.run(["du", "-sk", str(path)], capture_output=True, text=True, timeout=180)
    first = (done.stdout.split() or ["0"])[0]
    return int(first) if first.isdigit() else 0


def window_open(machine: Machine) -> str:
    """Why the tidy must not act now ("" when it may): another window's lock, or a running runtime command."""
    if machine.window.exists():
        return "window_lock"
    done = machine.run(["ps", "-axo", "command="], capture_output=True, text=True, timeout=30)
    if any(WINDOW_PROCESS.search(line) for line in done.stdout.splitlines() if "devmain_" not in line):
        return "window_process"
    return ""


def _take_window(machine: Machine, project: str, item: str, minutes: int = 30) -> Optional[str]:
    """Write the watch's WINDOW lock for the tidy, only when none exists; the line, or None when another took it."""
    start = machine.now()
    line = (f"{project} {item} {start.strftime('%Y-%m-%dT%H:%M:%SZ')} "
            f"{(start + dt.timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%SZ')}\n")
    machine.window.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(machine.window, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w") as handle:
        handle.write(line)
    return line


def _give_window(machine: Machine, line: str) -> None:
    """Remove the lock only while it is still the tidy's own line."""
    try:
        if machine.window.read_text() == line:
            machine.window.unlink()
    except OSError as error:
        log("window", "release_failed", error=type(error).__name__)


# ---- the four rules ---------------------------------------------------------------------------------------------

def docker_build_cache(machine: Machine, live: bool) -> dict:
    if not live:
        return {"rule": "docker_build_cache", "would": f"keep the newest {BUILD_CACHE_KEEP}"}
    done = machine.run(["docker", "builder", "prune", "-f", "--reserved-space", BUILD_CACHE_KEEP],
                       capture_output=True, text=True, timeout=DOCKER_TIMEOUT_S)
    freed = _reclaimed(done.stdout)
    log("docker_build_cache", "removed" if done.returncode == 0 else "failed", exit=done.returncode, bytes=freed)
    return {"rule": "docker_build_cache", "exit": done.returncode, "bytes": freed}


def dangling_images(machine: Machine, live: bool) -> dict:
    if not live:
        done = machine.run(["docker", "images", "-q", "--filter", "dangling=true"], capture_output=True, text=True,
                           timeout=60)
        return {"rule": "dangling_images", "would": len(done.stdout.split())}
    done = machine.run(["docker", "image", "prune", "-f"], capture_output=True, text=True, timeout=DOCKER_TIMEOUT_S)
    freed = _reclaimed(done.stdout)
    log("dangling_images", "removed" if done.returncode == 0 else "failed", exit=done.returncode, bytes=freed)
    return {"rule": "dangling_images", "exit": done.returncode, "bytes": freed}


def _in_use_sources(machine: Machine) -> set[Path]:
    """The source folders a launchd agent runs from now (its plist's WorkingDirectory)."""
    used: set[Path] = set()
    for label in LAUNCH_AGENTS:
        plist = machine.home / "Library/LaunchAgents" / f"{label}.plist"
        try:
            import plistlib

            folder = plistlib.loads(plist.read_bytes()).get("WorkingDirectory") or ""
        except (OSError, ValueError):
            continue
        for parent in [Path(folder), *Path(folder).parents]:
            used.add(parent.resolve())
    return used


def old_sources(machine: Machine) -> list[Path]:
    used = _in_use_sources(machine)
    found: list[Path] = []
    for relative in SOURCE_ROOTS:
        root = machine.home / relative
        if not root.is_dir():
            continue
        folders = sorted((p for p in root.iterdir() if p.is_dir() and not p.is_symlink()),
                         key=lambda p: p.stat().st_mtime, reverse=True)
        found += [p for p in folders[KEEP_SOURCES:] if p.resolve() not in used]
    return found


def _open_paths(machine: Machine) -> Optional[list[Path]]:
    """Every path a process has open or works in (lsof), or None when that is not known: a failed, timed-out or empty
    lsof (the scratchpad rule then removes nothing)."""
    try:
        done = machine.run(["lsof", "-Fn"], capture_output=True, text=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError) as error:
        log("idle_scratchpads", "skipped", code="tidy_open_files_unknown", error=type(error).__name__)
        return None
    paths = [Path(line[1:]) for line in done.stdout.splitlines() if line.startswith("n/")]
    if done.returncode != 0 or not paths:
        log("idle_scratchpads", "skipped", code="tidy_open_files_unknown", exit=done.returncode)
        return None
    return paths


def _session_active(machine: Machine, workspace: str, session: str, cutoff: float) -> bool:
    """A session whose transcript was written since the cutoff is still running (or was, recently)."""
    homes = [machine.home / ".claude", *sorted((machine.home / ".claude-accounts").glob("*"))]
    for home in homes:
        transcript = home / "projects" / workspace / f"{session}.jsonl"
        try:
            if transcript.stat().st_mtime >= cutoff:
                return True
        except OSError:
            continue
    return False


def _newest_write(path: Path) -> float:
    newest = path.stat().st_mtime
    for base, folders, files in os.walk(path):
        for name in folders + files:
            try:
                newest = max(newest, os.lstat(os.path.join(base, name)).st_mtime)
            except OSError:
                continue
    return newest


def idle_scratchpads(machine: Machine) -> list[Path]:
    if not machine.scratch.is_dir():
        return []
    cutoff = machine.now().timestamp() - SCRATCH_IDLE_DAYS * 86400
    found = _open_paths(machine)
    if found is None:
        return []   # fail closed: with open files unknown, nothing is idle
    open_paths = [str(p) for p in found]
    idle: list[Path] = []
    for workspace in sorted(p for p in machine.scratch.iterdir() if p.is_dir() and not p.is_symlink()):
        for session in sorted(p for p in workspace.iterdir() if p.is_dir() and not p.is_symlink()):
            prefixes = {str(session), str(session.resolve())}
            if any(path == prefix or path.startswith(prefix + "/") for path in open_paths for prefix in prefixes):
                continue
            if _session_active(machine, workspace.name, session.name, cutoff):
                continue
            if _newest_write(session) < cutoff:
                idle.append(session)
    return idle


def remove_folders(machine: Machine, rule: str, folders: list[Path], live: bool) -> dict:
    kib = 0
    removed = 0
    for folder in folders:
        size = _tree_kib(machine, folder)
        if not live:
            kib += size
            continue
        try:
            machine.remove_tree(folder)
        except OSError as error:
            log(rule, "failed", path=folder, error=type(error).__name__)
            continue
        removed += 1
        kib += size
        log(rule, "removed", path=folder, kib=size)
    return {"rule": rule, "folders": len(folders), "removed" if live else "would": removed if live else len(folders),
            "bytes": kib * 1024}


# ---- one tidy ---------------------------------------------------------------------------------------------------

def tidy(home: Path, *, live: bool, project: str = WINDOW_PROJECT, item: str = WINDOW_ITEM,
         machine: Optional[Machine] = None) -> dict:
    """One tidy: skipped in a window; else the four rules (or what they would do), one line in tidy.jsonl."""
    machine = machine or Machine()
    at = machine.now().strftime("%Y-%m-%dT%H:%M:%SZ")
    entry: dict = {"at": at, "live": live}
    blocked = window_open(machine)
    line = None
    if not blocked and live:
        line = _take_window(machine, project, item)
        blocked = "" if line else "window_lock"
    if blocked:
        log("tidy", "skipped", reason=blocked)
        entry["skipped"] = blocked
    else:
        before = machine.disk_free(str(machine.home))
        try:
            entry["rules"] = [
                docker_build_cache(machine, live),
                dangling_images(machine, live),
                remove_folders(machine, "old_sources", old_sources(machine), live),
                remove_folders(machine, "idle_scratchpads", idle_scratchpads(machine), live),
            ]
        finally:
            if line:
                _give_window(machine, line)
        after = machine.disk_free(str(machine.home))
        entry.update({"free_before": before, "free_after": after, "freed": after - before})
        log("tidy", "done" if live else "dry_run", freed=after - before, free_gb=round(after / 1e9, 1))
    home.mkdir(parents=True, exist_ok=True)
    with (home / TIDY_FILE).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, default=str) + "\n")
    return entry


def summary(entry: dict) -> str:
    if entry.get("skipped"):
        return f"{entry['at']}: skipped ({entry['skipped']})"
    parts = []
    for rule in entry.get("rules", []):
        size = rule.get("bytes")
        parts.append(f"{rule['rule']}: " + (f"{size / 1e9:.2f} GB" if isinstance(size, int) else str(rule.get("would"))))
    head = "freed" if entry.get("live") else "dry run, would free"
    return f"{entry['at']}: {head} " + "; ".join(parts) + f"; free now {entry.get('free_after', 0) / 1e9:.1f} GB"
