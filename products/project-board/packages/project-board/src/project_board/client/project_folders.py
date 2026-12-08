"""W1245: each project's own folder on a machine, ``~/.kdcube/pb/projects/<project id>/{tools,scratch}``.

The operator, 8 Dec 2026 about 11:55Z, when a project's tool (yt-dlp for the video-transcripts utility) was about to
go into an agent's session scratch folder: "why in your scratch folder", then "i think for project there shoudl be on
machine the 'scratch folder'".

- ``tools/``: the programs a project's utilities need on this machine, shared by the project's agents here, updated
  in place, never installed system-wide. A utility's setup step installs into it.
- ``scratch/``: disposable working files the project's agents share on this machine. Anything not changed for
  :data:`SCRATCH_MAX_AGE_DAYS` days is removed by the relay (:func:`sweep_scratch`), never following a link. A file's
  age is the later of its modification and change times, because an unpack or a copy keeps the source's old
  modification time but no tool can set the change time back (claude-test's review of #1354).
- Neither is an agent's own folder (those stay in ``~/.kdcube/pb/workspaces/<alias>``) nor project data (in git).

The relay makes both folders for every project this machine is switched on for, on each machine read, and sweeps
the scratch folders at most every :data:`SWEEP_SECONDS`. ``pb status`` shows both folders' size per project. Every
outcome is logged with its code; a folder that cannot be made or swept never stops the relay.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Iterable

LOGGER = logging.getLogger("project_board.relay.project_folders")

SCRATCH_MAX_AGE_DAYS = 7
SWEEP_SECONDS = 3600.0
FOLDERS = ("tools", "scratch")
_PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")


def projects_root(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".kdcube" / "pb" / "projects"


def project_id(project_ref: str) -> str:
    """The project id of ``work:project:<id>``, or "" for anything else (never a path of its own)."""

    prefix = "work:project:"
    value = str(project_ref or "")
    found = value[len(prefix):] if value.startswith(prefix) else ""
    return found if _PROJECT_ID.fullmatch(found) else ""


def _changed_at(info: os.stat_result) -> float:
    """When this entry last changed on this machine: the later of its modification and change times. A fresh unpack
    or ``cp -p`` keeps an old modification time, but its change time is the moment it landed here."""

    return max(info.st_mtime, info.st_ctime)


def _log(outcome: str, code: str, step: str, **fields: Any) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items() if value not in (None, ""))
    (LOGGER.info if not code else LOGGER.warning)(
        "Problem Board project folders outcome=%s code=%s step=%s%s", outcome, code or "-", step, extra)


def ensure(project_refs: Iterable[str], *, home: Path | None = None) -> list[Path]:
    """Make each project's folder with ``tools/`` and ``scratch/`` (mode 0700); returns the project folders made now."""

    root = projects_root(home)
    made: list[Path] = []
    for ref in project_refs:
        pid = project_id(ref)
        if not pid:
            if ref:
                _log("skipped", "project_folder_ref_invalid", "ensure")
            continue
        folder = root / pid
        try:
            if all((folder / name).is_dir() for name in FOLDERS):
                continue
            for name in FOLDERS:
                (folder / name).mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
            made.append(folder)
            _log("made", "", "ensure", project=pid)
        except OSError as exc:
            _log("failed", "project_folder_unavailable", "ensure", project=pid, error=type(exc).__name__)
    return made


def sweep_scratch(*, home: Path | None = None, now: float | None = None,
                  max_age_days: float = SCRATCH_MAX_AGE_DAYS) -> dict[str, int]:
    """Remove what no one changed for ``max_age_days`` from every project's ``scratch/``: files and links by their own
    time (a link is removed, never followed), then folders that are empty and themselves that old, so a folder an
    agent just made for a job stays. Age is :func:`_changed_at`. Returns the counts, logged once per project."""

    root = projects_root(home)
    limit = (time.time() if now is None else now) - max_age_days * 86400
    totals = {"files": 0, "bytes": 0, "folders": 0, "failed": 0}
    try:
        projects = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    except FileNotFoundError:
        return totals
    except OSError as exc:
        _log("failed", "project_folders_unreadable", "sweep", error=type(exc).__name__)
        return totals
    for project in projects:
        scratch = project / "scratch"
        if scratch.is_symlink() or not scratch.is_dir():
            continue
        counts = {"files": 0, "bytes": 0, "folders": 0, "failed": 0}
        # Each folder's age before the sweep touches it: removing what is inside a folder changes its own times.
        folder_age: dict[str, float] = {}
        for dirpath, _dirnames, _filenames in os.walk(scratch, followlinks=False):
            try:
                folder_age[dirpath] = _changed_at(Path(dirpath).lstat())
            except OSError:
                continue
        for dirpath, dirnames, filenames in os.walk(scratch, topdown=False, followlinks=False):
            base = Path(dirpath)
            for name in filenames + [d for d in dirnames if (base / d).is_symlink()]:
                path = base / name
                try:
                    info = path.lstat()
                    if _changed_at(info) >= limit:
                        continue
                    path.unlink()
                    counts["files"] += 1
                    counts["bytes"] += info.st_size if stat.S_ISREG(info.st_mode) else 0
                except FileNotFoundError:
                    continue
                except OSError:
                    counts["failed"] += 1
            if base != scratch:
                try:
                    if folder_age.get(dirpath, float("inf")) < limit:
                        base.rmdir()   # only an empty folder that is itself old goes; rmdir refuses a non-empty one
                        counts["folders"] += 1
                except OSError:
                    pass
        if any(counts.values()):
            _log("swept", "project_scratch_sweep_partial" if counts["failed"] else "", "sweep",
                 project=project.name, files=counts["files"], bytes=counts["bytes"], folders=counts["folders"],
                 failed=counts["failed"] or None)
        for key, value in counts.items():
            totals[key] += value
    return totals


def _size(folder: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(folder, followlinks=False):
        for name in filenames:
            try:
                info = (Path(dirpath) / name).lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def report(*, home: Path | None = None) -> list[dict[str, Any]]:
    """Each project folder on this machine with its tools and scratch size in bytes, for ``pb status``."""

    root = projects_root(home)
    try:
        projects = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return []
    return [{"project": p.name, "folder": str(p),
             **{f"{name}_bytes": _size(p / name) if (p / name).is_dir() else 0 for name in FOLDERS}}
            for p in projects]


class ScratchSweeper:
    """At most one sweep every :data:`SWEEP_SECONDS`, for the relay's machine read."""

    def __init__(self, clock: Any = time.monotonic) -> None:
        self._clock = clock
        self._last = float("-inf")

    def due(self) -> bool:
        if self._clock() - self._last < SWEEP_SECONDS:
            return False
        self._last = self._clock()
        return True


__all__ = ["FOLDERS", "SCRATCH_MAX_AGE_DAYS", "SWEEP_SECONDS", "ScratchSweeper", "ensure", "project_id",
           "projects_root", "report", "sweep_scratch"]
