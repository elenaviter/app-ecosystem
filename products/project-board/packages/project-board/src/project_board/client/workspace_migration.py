"""Move an agent's first project into its own folder, once (W1060).

Operator, 2 Dec: "<root>/<alias>/ for that "common" use and
<root>/<alias>/<project-A>/ AGENTS.md(A) clones wt/ rv/ scratch/ ... for per
project ... this could be easily migrated from what we have now".

Further projects use ``<alias>/<project>/`` from the start. The first project
lived in ``<alias>/``; this moves its repository clones, ``wt/``, ``rv/`` and
``scratch/`` into ``<alias>/<project>/``, repairs every moved Git worktree link,
takes that project's files block out of the common folder, and records the
``per_project`` layout. Without ``apply`` it only reports the plan. It refuses,
moving nothing, when a worktree has uncommitted changes (work in progress), a
target name already exists in the project folder, or a live process works in a
moved path (an agent session or a job would lose its directory mid-run).

A move that fails puts back what had moved, so nothing is half-moved. Once
every move succeeded the layout is recorded, so context follows the clones; a
worktree repair that then fails is reported and the same command run again
repairs it, since a rerun repairs the clones already in the project folder too.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterable

from ..contract.errors import DomainError
from .host_config import project_workspace_folder

MOVED_FOLDERS = ("wt", "rv", "scratch")


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout


def _is_clone(path: Path) -> bool:
    return (path / ".git").exists()


def _worktrees(clone: Path) -> list[Path]:
    """Every linked worktree of ``clone`` (not the clone itself)."""

    paths: list[Path] = []
    for line in _git("worktree", "list", "--porcelain", cwd=clone).splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
            if path.resolve() != clone.resolve():
                paths.append(path)
    return paths


def _dirty(tree: Path) -> bool:
    return bool(_git("status", "--porcelain", "--untracked-files=no", cwd=tree).strip())


def _relocated(path: Path, common: Path, folder: Path, moved: Iterable[str]) -> Path:
    """Where ``path`` lives after the move: under the project folder when it was under a moved entry."""

    try:
        relative = path.resolve().relative_to(common.resolve())
    except ValueError:
        return path
    return folder / relative if relative.parts and relative.parts[0] in set(moved) else path


def _live_processes_under(paths: Iterable[Path]) -> list[dict[str, str]]:
    """Processes of this user whose working directory is under one of ``paths``: PID and program name only."""

    roots = [path.resolve() for path in paths]
    found: list[dict[str, str]] = []
    if sys.platform.startswith("linux") and Path("/proc").is_dir():
        candidates: Iterable[tuple[str, str]] = (
            (entry.name, str(entry / "cwd")) for entry in Path("/proc").iterdir() if entry.name.isdigit()
        )
        for pid, link in candidates:
            if int(pid) == os.getpid():
                continue
            try:
                cwd = Path(os.readlink(link))
                name = (Path("/proc") / pid / "comm").read_text(encoding="utf-8").strip()
            except OSError:
                continue  # another user's process, or gone
            if any(cwd == root or root in cwd.parents for root in roots):
                found.append({"pid": pid, "program": name})
    elif sys.platform == "darwin":
        try:
            out = subprocess.run(["lsof", "-a", "-d", "cwd", "-u", str(os.getuid()), "-Fpcn"],
                                 capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            return found
        pid = name = ""
        for line in out.splitlines():
            if line.startswith("p"):
                pid, name = line[1:], ""
            elif line.startswith("c"):
                name = line[1:]
            elif line.startswith("n") and pid and int(pid) != os.getpid():
                cwd = Path(line[1:])
                if any(cwd == root or root in cwd.parents for root in roots):
                    found.append({"pid": pid, "program": name})
    return found


def migration_plan(common: str | Path, project_ref: str, repository_aliases: Iterable[str]) -> dict[str, Any]:
    """What moving ``project_ref`` into its own folder would do, and why it cannot, if it cannot."""

    root = Path(common)
    folder = Path(project_workspace_folder(root, project_ref))
    moves: list[str] = []
    refusals: list[dict[str, str]] = []
    for alias in sorted({str(a) for a in repository_aliases if str(a or "").strip()}):
        if _is_clone(root / alias):
            moves.append(alias)
    moves += [name for name in MOVED_FOLDERS if (root / name).is_dir()]
    for name in moves:
        if (folder / name).exists():
            refusals.append({"path": name, "reason": "exists_in_project_folder"})
    for alias in [m for m in moves if m not in MOVED_FOLDERS]:
        clone = root / alias
        for tree in [clone, *_worktrees(clone)]:
            if tree.exists() and _dirty(tree):
                refusals.append({"path": str(tree), "reason": "uncommitted_changes"})
    for process in _live_processes_under(root / name for name in moves):
        refusals.append({"path": f"pid {process['pid']} ({process['program']})", "reason": "live_process_inside"})
    return {"common": str(root), "project_folder": str(folder), "moves": moves, "refusals": refusals}


def apply_migration(
    common: str | Path,
    project_ref: str,
    repository_aliases: Iterable[str],
    *,
    record_layout: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Move the first project into ``<alias>/<project>/`` as planned; refuse whole when the plan refuses.

    ``record_layout`` is called once every move succeeded, before the repairs, so
    the layout follows the clones even when a repair must be run again.
    """

    plan = migration_plan(common, project_ref, repository_aliases)
    if plan["refusals"]:
        raise DomainError(
            "work_relay_workspace_migration_refused",
            "Nothing was moved: commit or finish the work in progress, stop every session and job working "
            "in the named paths, and clear them, then run again.",
            status=409,
            details={"refusals": plan["refusals"]},
        )
    root, folder = Path(plan["common"]), Path(plan["project_folder"])
    # What lives in the project folder after the move: this run's moves, and on a
    # rerun what an earlier run moved there, whose worktree links may still be old.
    relocated = set(plan["moves"]) | set(MOVED_FOLDERS)
    clones = {entry.name: entry for entry in sorted(root.iterdir()) if entry.is_dir() and _is_clone(entry)}
    if folder.is_dir():
        for entry in sorted(folder.iterdir()):
            if entry.is_dir() and _is_clone(entry) and entry.name not in clones:
                clones[entry.name] = entry
                relocated.add(entry.name)
    # Every clone, moved or not: a clone that stays (another repository) can still
    # have worktrees under the moved wt/ or rv/. Record each clone's worktrees before
    # anything moves; the repair needs their new paths.
    links = {name: _worktrees(clone) for name, clone in clones.items()}
    folder.mkdir(parents=True, exist_ok=True)
    done: list[str] = []
    try:
        for name in plan["moves"]:
            os.replace(root / name, folder / name)
            done.append(name)
    except OSError as exc:
        for name in reversed(done):
            os.replace(folder / name, root / name)
        raise DomainError(
            "work_relay_workspace_migration_refused",
            "A move failed, and what had moved was put back: nothing changed. Clear the cause and run again.",
            status=409,
            details={"failed": str(exc.filename or ""), "cause": type(exc).__name__},
        ) from exc
    if record_layout is not None:
        record_layout()
    repaired: list[str] = []
    failed: list[dict[str, str]] = []
    for name, paths in links.items():
        clone = folder / name if name in relocated else root / name
        new_paths = [_relocated(path, root, folder, relocated) for path in paths]
        if not paths:
            continue
        try:
            # Fixes both directions: the clone's records of its worktrees, and each worktree's link back.
            _git("worktree", "repair", *[str(path) for path in new_paths], cwd=clone)
        except subprocess.CalledProcessError as exc:
            failed.append({"clone": str(clone), "cause": (exc.stderr or "").strip()[:300]})
            continue
        repaired += [str(path) for path, old in zip(new_paths, paths) if path != old]
    from .workspace_instructions import _set

    cleaned = [name for name in ("AGENTS.md", "CLAUDE.md") if (root / name).exists() and _set(root / name, "")]
    if failed:
        raise DomainError(
            "work_relay_workspace_migration_incomplete",
            "Everything moved and the layout is recorded, but a worktree repair failed: clear the cause "
            "and run the same command again, which repairs it.",
            status=409,
            details={"moved": done, "failed_repairs": failed, "repaired_worktrees": repaired},
        )
    return {**plan, "applied": True, "repaired_worktrees": repaired, "common_blocks_removed": cleaned}


__all__ = ["MOVED_FOLDERS", "apply_migration", "migration_plan"]
