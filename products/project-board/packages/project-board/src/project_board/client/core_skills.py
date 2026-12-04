"""The Core's skills, made available to the agents of a project (W1082 track B3/B4).

Each ``data/skills/<owner>/project/**/SKILL.md`` in the Core's context view (``relay_core_view.context_snapshot``)
is linked into the workspace folder the agent's runtime discovers skills in:

- Claude Code: ``<workspace>/.claude/skills/<name>``;
- Codex: ``<workspace>/.agents/skills/<name>`` (Codex's documented repository skill path, which follows symlinked
  skill folders).

``<name>`` is the skill's own front-matter ``name`` (else its folder name). Every skill is offered to every agent of
the project with its declared owner shown; discovery grants no role, host or execution authority, and no skill is
filtered by role until an owner-to-agent mapping exists (coordinator, W1082 B4 (a)).

pb manages only the links that point into the workspace's ``.pb/context/`` views. A name some other folder or link
already holds is refused and reported, never overwritten; two skills with the same name are both refused and
reported, never renamed, since a different folder name would not tell their ``SKILL.md`` names apart. A link of a
skill that is gone is removed. Replaced views stay a day (``CONTEXT_KEEP_SECONDS``), so a link re-pointed at a newer
view never breaks a skill a running session already loaded.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping

import yaml

from .project_area import _front_matter, _summary

SKILL_DIRS = {"claude-code": PurePosixPath(".claude/skills"), "codex": PurePosixPath(".agents/skills")}
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_SKILLS = 200


@dataclass(frozen=True)
class CoreSkill:
    name: str
    owner: str
    owner_declared: bool
    folder: Path            # the skill's folder in the context view
    local: PurePosixPath    # its SKILL.md, relative to the workspace
    summary: str = ""


@dataclass
class SkillLinks:
    skills: list[CoreSkill] = field(default_factory=list)
    linked: list[str] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)   # (name, code)
    removed: list[str] = field(default_factory=list)
    skill_dir: str = ""


def _declared_owners(data_root: Path) -> set[str]:
    try:
        settings = yaml.safe_load((data_root / "project.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return set()
    knowledge = settings.get("knowledge") if isinstance(settings, Mapping) else None
    owners = knowledge.get("skill_owners") if isinstance(knowledge, Mapping) else None
    return {str(row.get("id")) for row in owners or [] if isinstance(row, Mapping) and row.get("id")}


def core_skills(data_root: Path, workspace: Path) -> list[CoreSkill]:
    """The project skills of the view's ``data/`` folder, in path order."""

    declared = _declared_owners(data_root)
    found: list[CoreSkill] = []
    root = data_root.resolve()
    for path in sorted((data_root / "skills").glob("*/project/**/SKILL.md")):
        if not path.is_file() or root not in path.resolve().parents:
            continue
        owner = path.relative_to(data_root / "skills").parts[0]
        try:
            meta = _front_matter(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            meta = {}
        name = str(meta.get("name") or path.parent.name).strip()
        found.append(CoreSkill(
            name=name, owner=owner, owner_declared=owner in declared, folder=path.parent,
            local=PurePosixPath(os.path.relpath(path, workspace)), summary=_summary(path)))
        if len(found) >= MAX_SKILLS:
            break
    return found


def _inside_workspace(workspace: Path, directory: Path) -> bool:
    """Whether ``directory`` (existing or not) resolves inside ``workspace``, through any symlinked parent.

    Review of #1065: a runtime skill folder that is a symlink out of the workspace is never written or cleaned.
    """

    try:
        directory.resolve().relative_to(workspace.resolve())
    except ValueError:
        return False
    return True


def _managed(link: Path, views: Path) -> bool:
    """A link pb made: a symlink whose target is inside the workspace's context views."""

    if not link.is_symlink():
        return False
    target = Path(os.path.normpath(link.parent / os.readlink(link)))
    return views == target or views in target.parents


def ensure_skill_links(workspace: str | Path, runtime_kind: str, skills: Iterable[CoreSkill]) -> SkillLinks:
    """Link each skill into the runtime's skill folder; remove pb's links to skills that are gone."""

    workspace = Path(workspace)
    result = SkillLinks(skills=list(skills))
    relative = SKILL_DIRS.get(runtime_kind)
    if relative is None:
        return result
    result.skill_dir = str(relative)
    directory = workspace / relative
    views = Path(os.path.normpath(workspace / ".pb" / "context"))
    if not _inside_workspace(workspace, directory):
        result.refused.extend((skill.name, "skill_dir_outside_workspace") for skill in result.skills)
        return result
    counts: dict[str, int] = {}
    for skill in result.skills:
        counts[skill.name] = counts.get(skill.name, 0) + 1
    wanted: dict[str, CoreSkill] = {}
    for skill in result.skills:
        if not _NAME.fullmatch(skill.name):
            result.refused.append((skill.name, "skill_name_invalid"))
        elif counts[skill.name] > 1:
            result.refused.append((skill.name, "skill_name_duplicate"))
        else:
            wanted[skill.name] = skill
    if wanted:
        directory.mkdir(parents=True, exist_ok=True)
    for name, skill in wanted.items():
        link = directory / name
        target = os.path.relpath(skill.folder, directory)
        if link.is_symlink() or link.exists():
            if not _managed(link, views):
                result.refused.append((name, "skill_name_taken"))
                continue
            if os.readlink(link) == target:
                result.linked.append(name)
                continue
        temporary = directory / f".{name}.pb-{os.getpid()}"
        if temporary.is_symlink():
            temporary.unlink()
        os.symlink(target, temporary, target_is_directory=True)
        os.replace(temporary, link)   # re-pointed in one step: a reader sees the old view or the new one
        result.linked.append(name)
    for entry in sorted(directory.iterdir()) if directory.is_dir() else []:
        if entry.name not in wanted and _managed(entry, views):
            entry.unlink()
            result.removed.append(entry.name)
    return result


def remove_skill_links(workspace: str | Path) -> list[str]:
    """Remove every link pb made into the context views (a project whose skills are not read from a Core)."""

    workspace = Path(workspace)
    views = Path(os.path.normpath(workspace / ".pb" / "context"))
    removed: list[str] = []
    for relative in SKILL_DIRS.values():
        directory = workspace / relative
        if not _inside_workspace(workspace, directory):
            continue
        for entry in sorted(directory.iterdir()) if directory.is_dir() else []:
            if _managed(entry, views):
                entry.unlink()
                removed.append(f"{relative}/{entry.name}")
    return removed


def render_skills(links: SkillLinks) -> list[str]:
    """The block's skills section: each skill with its owner, and where (or why not) it is linked."""

    if not links.skills:
        return []
    refused = dict(links.refused)
    lines = ["", "## Project skills (offered to every agent of the project; the owner is who the skill is for)"]
    for skill in links.skills:
        owner = f"owner `{skill.owner}`" + ("" if skill.owner_declared else ", not declared in knowledge.skill_owners")
        if skill.name in refused:
            where = f"not linked ({refused[skill.name]})"
        elif skill.name in links.linked:
            where = f"linked as `{links.skill_dir}/{skill.name}`"
        else:
            where = f"read `{skill.local}`"
        lines.append(f"- `{skill.name}` ({owner}; {where})" + (f": {skill.summary}" if skill.summary else ""))
    return lines


__all__ = ["SKILL_DIRS", "CoreSkill", "SkillLinks", "core_skills", "ensure_skill_links", "remove_skill_links",
           "render_skills"]
