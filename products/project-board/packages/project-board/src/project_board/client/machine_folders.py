"""A machine's folders, as a person picks one for PM Center's content (W1154).

A person sets up a project whose knowledge lives on one machine only (a folder with no upstream) from the screen: they
open that machine's folders, pick one or make the project's own, and PM Center is then served from it in place
(``relay_resident._host_source``). This module is the machine's side of that picker. It only reads and creates
folders inside the machine's approved roots (``allowed_roots`` in the host config), the same fence that serving
checks, so a folder offered here is one the machine will serve.

- :func:`list_folders` with no folder lists the approved roots; with a folder, its subfolders. Hidden folders are
  left out, a link that leads outside the roots is left out, and at most :data:`LIST_LIMIT` rows are returned
  (``truncated`` says when there were more).
- :func:`create_folder` makes one new folder directly under a listed folder and answers its path. A folder that
  already exists with that name is answered as it is, so a repeated request changes nothing.

Every refusal is a :class:`DomainError` with one code. Nothing here is reached from the board yet: how the board's
request reaches the machine, and its answer comes back, is the next step of W1154.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Sequence

from ..contract.errors import DomainError
from .host_config import is_inside

LIST_LIMIT = 200
NAME_MAX = 64
# A folder name a person can type: letters, digits, space, dot, dash and underscore; never a path, never hidden.
_NAME = re.compile(rf"^[A-Za-z0-9][A-Za-z0-9 ._-]{{0,{NAME_MAX - 1}}}$")


def _roots(allowed_roots: Sequence[str]) -> list[Path]:
    roots: list[Path] = []
    for root in allowed_roots or ():
        if not root:
            continue
        try:
            resolved = Path(root).expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            continue   # a configured root missing on disk offers nothing; serving refuses it the same way
        if resolved.is_dir() and resolved not in roots:
            roots.append(resolved)
    if not roots:
        raise DomainError("work_machine_folder_no_roots",
                          "This machine has no approved folder to keep a project in.", status=409)
    return roots


def _inside(folder: str, roots: list[Path]) -> Path:
    """``folder`` resolved, refused unless it exists, is a folder, and lies inside an approved root."""

    try:
        resolved = Path(folder).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise DomainError("work_machine_folder_missing", "That folder is not on this machine.", status=404) from None
    if not any(is_inside(resolved, root) for root in roots):
        raise DomainError("work_machine_folder_outside_roots",
                          "That folder is outside the folders this machine may use.", status=403)
    if not resolved.is_dir():
        raise DomainError("work_machine_folder_missing", "That is not a folder on this machine.", status=404)
    return resolved


def list_folders(allowed_roots: Sequence[str], folder: str = "") -> dict[str, Any]:
    """The approved roots (no ``folder``), or the subfolders of ``folder``: ``{folder, folders, truncated}``."""

    roots = _roots(allowed_roots)
    if not folder:
        rows = [{"name": root.name or str(root), "path": str(root)} for root in roots]
        return {"folder": "", "folders": rows[:LIST_LIMIT], "truncated": len(rows) > LIST_LIMIT}
    base = _inside(folder, roots)
    try:
        entries = sorted(os.scandir(base), key=lambda entry: entry.name.casefold())
    except OSError:
        raise DomainError("work_machine_folder_unreadable", "This machine cannot read that folder.",
                          status=403) from None
    rows: list[dict[str, str]] = []
    truncated = False
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if not entry.is_dir():   # follows a link: a link to a folder counts, if it stays inside the roots
                continue
        except OSError:
            continue
        path = Path(entry.path)
        if entry.is_symlink() and not any(is_inside(path, root) for root in roots):
            continue
        if len(rows) == LIST_LIMIT:
            truncated = True
            break
        rows.append({"name": entry.name, "path": str(path)})
    return {"folder": str(base), "folders": rows, "truncated": truncated}


def create_folder(allowed_roots: Sequence[str], parent: str, name: str) -> dict[str, Any]:
    """Make ``name`` directly under ``parent`` (inside an approved root): ``{path, created}``."""

    roots = _roots(allowed_roots)
    label = " ".join(str(name or "").split())
    if not _NAME.fullmatch(label) or label in {".", ".."}:
        raise DomainError("work_machine_folder_name_invalid",
                          f"A folder name is 1 to {NAME_MAX} letters, digits, spaces, dots, dashes or underscores.",
                          status=422)
    base = _inside(parent, roots)
    target = base / label
    if target.is_symlink():
        raise DomainError("work_machine_folder_outside_roots",
                          "That folder is outside the folders this machine may use.", status=403)
    if target.is_dir():
        return {"path": str(target), "created": False}
    if target.exists():
        raise DomainError("work_machine_folder_name_taken", "Something that is not a folder already has that name.",
                          status=409)
    try:
        target.mkdir()
    except FileExistsError:
        if target.is_dir() and not target.is_symlink():
            return {"path": str(target), "created": False}   # made at the same moment by a repeated request
        raise DomainError("work_machine_folder_name_taken", "Something that is not a folder already has that name.",
                          status=409) from None
    except OSError:
        raise DomainError("work_machine_folder_unreadable", "This machine cannot make a folder there.",
                          status=403) from None
    return {"path": str(target), "created": True}
