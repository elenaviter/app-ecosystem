"""A project's files read from its knowledge package's project area (W1066).

Once a project's card lists no project files and its knowledge location is set, the project area of the
package is where an agent reads them (W1066 design note and amendment 1, reviewed by claude-app@e-home):

- read first: ``wiki/project/instructions.md``, and the pages the first section of that page links. This is the
  interim read-first set of the package's adopting guide (``adopting-the-package.md`` §4) until ``project.yaml``
  declares one;
- further: every other page under ``wiki/project/`` and every ``SKILL.md`` under ``skills/*/project/``, each with
  its front-matter ``summary`` as the description.

Only a ``git:`` location is read here: the package is a folder of this agent's clone. A ``host:`` location is
never migrated (amendment 1, F1), so a project with one keeps its card files.

It reads files and writes nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

import yaml

from .knowledge_location import PACKAGE_DATA

PROJECT_AREA = PurePosixPath("wiki/project")
INSTRUCTIONS = PROJECT_AREA / "instructions.md"
MAX_FURTHER = 200
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s#]+)(?:#[^)]*)?\)")
_HEADING = re.compile(r"^#{1,6}\s")


@dataclass(frozen=True)
class AreaItem:
    path: PurePosixPath  # relative to the package root
    summary: str = ""


@dataclass(frozen=True)
class ProjectArea:
    root: Path              # the package's knowledge root (``<project root>/data``) in this agent's workspace
    local_root: PurePosixPath  # the same, relative to the workspace (``<alias>/<path>/data``)
    read_first: tuple[AreaItem, ...]
    further: tuple[AreaItem, ...]


def git_package_root(workspace: str, knowledge: Mapping[str, Any]) -> tuple[Path, PurePosixPath] | None:
    """The package folder of a ``git:`` location in this agent's workspace, or None (another kind, or unset)."""

    location = str(knowledge.get("location") or "").strip()
    if not workspace or not location.startswith("git:"):
        return None
    alias, sep, path = location[4:].partition("/")
    path = path.strip("/")
    if not sep or not alias or not path or ".." in PurePosixPath(path).parts:
        return None
    local = PurePosixPath(alias) / path
    return Path(workspace) / local, local


def _front_matter(text: str) -> dict[str, Any]:
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 4)
    if end < 0:
        return {}
    try:
        value = yaml.safe_load(text[4:end]) or {}
    except yaml.YAMLError:
        return {}
    return value if isinstance(value, dict) else {}


def _summary(path: Path) -> str:
    try:
        value = _front_matter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return ""
    # A Core skill's front matter names it ``description`` (adopting-the-package.md, section 5).
    return " ".join(str(value.get("summary") or value.get("description") or "").split())[:300]


def _first_section(text: str) -> str:
    """The body after the front matter, up to the second heading (the first section, title included)."""

    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        text = text[end + 4:] if end >= 0 else text
    lines, headings = [], 0
    for line in text.splitlines():
        if _HEADING.match(line):
            headings += 1
            if headings > 1:
                break
        lines.append(line)
    return "\n".join(lines)


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def read_project_area(workspace: str, knowledge: Mapping[str, Any]) -> ProjectArea | None:
    """The project area of a ``git:`` package present in this workspace; None when there is none to read."""

    located = git_package_root(workspace, knowledge)
    if located is None:
        return None
    project_root, project_local = located
    # The knowledge sits under data/ in the project root (W1082 finding 1); paths are relative to it.
    return read_area_at(project_root / PACKAGE_DATA, project_local / PACKAGE_DATA)


def read_area_at(root: Path, local_root: PurePosixPath) -> ProjectArea | None:
    """The project area of the knowledge root ``root`` (shown to agents as ``local_root``); None without one.

    W1082 track B reads it from the Core's context view at a commit, never from a working tree.
    """

    instructions = root / INSTRUCTIONS
    if not instructions.is_file():
        return None
    first: list[AreaItem] = [AreaItem(INSTRUCTIONS, _summary(instructions))]
    seen = {INSTRUCTIONS}
    try:
        section = _first_section(instructions.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        section = ""
    for target in _LINK.findall(section):
        if "://" in target or target.startswith("/"):
            continue
        candidate = (instructions.parent / target)
        if not candidate.suffix == ".md" or not candidate.is_file() or not _inside(root, candidate):
            continue
        relative = PurePosixPath(candidate.resolve().relative_to(root.resolve()).as_posix())
        if relative not in seen:
            seen.add(relative)
            first.append(AreaItem(relative, _summary(candidate)))
    further: list[AreaItem] = []
    candidates = sorted((root / PROJECT_AREA).rglob("*.md")) + sorted((root / "skills").glob("*/project/**/SKILL.md"))
    for candidate in candidates:
        if not candidate.is_file() or not _inside(root, candidate):
            continue
        relative = PurePosixPath(candidate.resolve().relative_to(root.resolve()).as_posix())
        if relative in seen:
            continue
        seen.add(relative)
        further.append(AreaItem(relative, _summary(candidate)))
        if len(further) >= MAX_FURTHER:
            break
    return ProjectArea(root=root, local_root=local_root, read_first=tuple(first), further=tuple(further))


__all__ = ["INSTRUCTIONS", "PROJECT_AREA", "AreaItem", "ProjectArea", "git_package_root", "read_area_at", "read_project_area"]
