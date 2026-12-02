"""Move an agent's first project into its own folder, once (W1060).

Operator, 2 Dec: "<root>/<alias>/ for that "common" use and
<root>/<alias>/<project-A>/ AGENTS.md(A) clones wt/ rv/ scratch/ ... for per
project ... this could be easily migrated from what we have now".

Further projects use ``<alias>/<project>/`` from the start. The first project
lived in ``<alias>/``; this moves its repository clones, ``wt/``, ``rv/`` and
``scratch/`` into ``<alias>/<project>/``, repairs every moved Git worktree link,
takes that project's files block out of the common folder, and records the
``per_project`` layout. Without ``apply`` it only reports the plan. It refuses,
moving nothing, when a worktree has uncommitted changes (work in progress) or a
target name already exists in the project folder.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Iterable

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
    return {"common": str(root), "project_folder": str(folder), "moves": moves, "refusals": refusals}


def apply_migration(common: str | Path, project_ref: str, repository_aliases: Iterable[str]) -> dict[str, Any]:
    """Move the first project into ``<alias>/<project>/`` as planned; refuse whole when the plan refuses."""

    plan = migration_plan(common, project_ref, repository_aliases)
    if plan["refusals"]:
        raise DomainError(
            "work_relay_workspace_migration_refused",
            "Nothing was moved: commit or finish the work in progress and clear the named paths, then run again.",
            status=409,
            details={"refusals": plan["refusals"]},
        )
    root, folder = Path(plan["common"]), Path(plan["project_folder"])
    moved = set(plan["moves"])
    # Every clone in the common folder, moved or not: a clone that stays (another
    # repository) can still have worktrees under the moved wt/ or rv/. Record each
    # clone's worktrees before anything moves; the repair needs their new paths.
    links = {entry.name: _worktrees(entry) for entry in sorted(root.iterdir())
             if entry.is_dir() and _is_clone(entry)}
    folder.mkdir(parents=True, exist_ok=True)
    for name in plan["moves"]:
        os.replace(root / name, folder / name)
    repaired: list[str] = []
    for name, paths in links.items():
        clone = folder / name if name in moved else root / name
        new_paths = [_relocated(path, root, folder, moved) for path in paths]
        if not paths and name not in moved:
            continue
        # Fixes both directions: the clone's records of its worktrees, and each worktree's link back.
        _git("worktree", "repair", *[str(path) for path in new_paths], cwd=clone)
        repaired += [str(path) for path, old in zip(new_paths, paths) if path != old]
    from .workspace_instructions import _set

    cleaned = [name for name in ("AGENTS.md", "CLAUDE.md") if (root / name).exists() and _set(root / name, "")]
    return {**plan, "applied": True, "repaired_worktrees": repaired, "common_blocks_removed": cleaned}


__all__ = ["MOVED_FOLDERS", "apply_migration", "migration_plan"]
