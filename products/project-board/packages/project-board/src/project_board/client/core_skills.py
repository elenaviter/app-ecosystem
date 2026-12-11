"""The Core's skills, made available to the agents of a project (W1082 track B3/B4, W1190).

Each ``data/skills/**/SKILL.md`` in the Core's context view (``relay_core_view.context_snapshot``), at its product-tree
path (``skills/<tree path>/<skill>/``, the tree reshape of 8 Dec 2026), is linked into the workspace folder the agent's
runtime discovers skills in, once the project's keeper has verified it:

- Claude Code: ``<workspace>/.claude/skills/<name>``;
- Codex: ``<workspace>/.agents/skills/<name>`` (Codex's documented repository skill path, which follows symlinked
  skill folders).

``<name>`` is the skill's own front-matter ``name`` (else its folder name). Its owner is its front-matter ``owner``; a
data place still in the old layout (``skills/<owner>/<tree path>/<skill>/``, no ``owner`` line) gives it by its first
folder, logged with code ``skill_owner_from_folder``, so pb and the data move in either order. That fallback goes once
every data place has moved. Every skill is offered to every agent of the project with its declared owner shown; discovery grants no role, host or execution authority, and no skill is
filtered by role until an owner-to-agent mapping exists (coordinator, W1082 B4 (a)).

W1190 (the operator, 7 Dec 2026: "their content must be verified thoug and aligned"; the coordinator's decision (a)):
a linked skill becomes the agent's instructions, so only a verified one is linked. The keeper verifies a skill and
records it in the data place's ledger ``data/skills/verified.yaml``, read from the same Core view commit as the skills,
never from a clone's working tree; an entry names the skill by its ``id`` and its folder (relative to ``data/skills``)
and holds the folder's digest (:func:`folder_digest`): every file's relative path and bytes, in path order. A skill is
verified only while its folder still has that digest, so any change returns it to unverified by itself. A folder that
holds a symlink is never verified, and an entry whose folder is gone is reported and applied to nothing.

pb manages only the links that point into the workspace's ``.pb/context/`` views. A name some other folder or link
already holds is refused and reported, never overwritten; two skills with the same name are both refused and
reported, never renamed, since a different folder name would not tell their ``SKILL.md`` names apart. A link of a
skill that is gone is removed. Replaced views stay a day (``CONTEXT_KEEP_SECONDS``), so a link re-pointed at a newer
view never breaks a skill a running session already loaded.

W1190, the built-in skills (the operator, 7 Dec 2026: "preinstalled (those that the board temas will receive with
the board installation …)"; the coordinator's decision of 13:30Z): the package's own skills are read where the data
place binds its built-ins, in the same context view (``relay_core_view.CoreContext.builtins_root``), and verified
against the package's own ledger ``<built-ins>/skills/verified.yaml``, which the keeper keeps. A project skill of the
same name wins: the built-in one is reported as shadowed and never linked.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping

import yaml

from .project_area import _front_matter, _summary

SKILL_DIRS = {"claude-code": PurePosixPath(".claude/skills"), "codex": PurePosixPath(".agents/skills")}
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_SKILLS = 200
LEDGER = PurePosixPath("skills/verified.yaml")   # relative to the data place's data/
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
LOGGER = logging.getLogger(__name__)

# Why a skill is not linked (W1190), each also a sentence in the block.
UNVERIFIED_REASONS = {
    "skill_unverified": "not verified: no entry in the data place's skills/verified.yaml",
    "skill_changed_since_verified": "changed since it was verified: its folder no longer has the recorded digest",
    "skill_folder_has_link": "its folder holds a link, so it is never verified",
    "skill_folder_unreadable": "its folder could not be read",
    "skill_ledger_unreadable": "the data place's skills/verified.yaml could not be read",
    "skill_name_shipped_by_pb": "pb installs the skill of this name itself, from its release (pb procedure install)",
    "skill_shadowed_by_project": "the project has its own skill of this name, which is the one used",
    "skill_account_refused": "a folder or link of this name is already in this agent's account profile, and pb never "
                             "overwrites it",
}
# The skills pb ships and installs with its release; a data place's copy of one is never linked over it (W1190).
SHIPPED_NAMES = frozenset({"problem-board-worker"})


@dataclass(frozen=True)
class CoreSkill:
    name: str
    owner: str
    owner_declared: bool
    folder: Path            # the skill's folder in the context view
    local: PurePosixPath    # its SKILL.md, relative to the workspace
    summary: str = ""
    skill_id: str = ""      # its front-matter id (knowledge:skill:...)
    relative: str = ""      # its folder, relative to data/skills
    digest: str = ""        # folder_digest(folder), or "" when the folder holds a link or cannot be read
    verified: bool = False
    code: str = "skill_unverified"   # why it is not verified; "" when it is
    builtin: bool = False   # W1190: one of the package's built-in skills, not the project's own


@dataclass
class SkillLinks:
    skills: list[CoreSkill] = field(default_factory=list)
    linked: list[str] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)   # (name, code)
    removed: list[str] = field(default_factory=list)
    skill_dir: str = ""
    orphans: list[str] = field(default_factory=list)   # ledger entries whose folder is gone (W1190)
    builtins_place: str = ""   # W1190: where the built-in skills were read (``<repository>:<path>``)
    builtins_code: str = ""    # W1190: why they were not ("" when read, or when the project declares none)
    builtin_orphans: list[str] = field(default_factory=list)
    account_dir: str = ""      # W1219 step 3: the account profile's skills folder the built-ins were installed in


class FolderHasLink(Exception):
    pass


def folder_digest(folder: Path) -> str:
    """The skill folder's digest: sha256 over each file's relative path and the sha256 of its bytes, in path order.

    Every entry under the folder counts; a symlink anywhere in it (a file or a folder) raises :class:`FolderHasLink`,
    so a verified skill can never read a file outside its folder.
    """

    rows: list[tuple[str, str]] = []
    for current, folders, files in os.walk(folder, followlinks=False):
        here = Path(current)
        for name in folders + files:
            if (here / name).is_symlink():
                raise FolderHasLink(str((here / name).relative_to(folder)))
        for name in files:
            path = here / name
            rows.append((path.relative_to(folder).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()))
    total = hashlib.sha256()
    for relative, digest in sorted(rows):
        total.update(f"{relative}\0{digest}\n".encode("utf-8"))
    return total.hexdigest()


def read_ledger(data_root: Path) -> tuple[dict[tuple[str, str], str], bool]:
    """The ledger's entries as {(skill id, folder): digest}, and whether it could be read (absent counts as read)."""

    path = data_root / LEDGER
    if not path.exists():
        return {}, True
    try:
        if path.is_symlink():
            raise ValueError("ledger is a link")
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return {}, False
    rows = document.get("skills") if isinstance(document, Mapping) else None
    if not isinstance(rows, list):
        return {}, isinstance(document, Mapping) and "skills" not in document
    entries: dict[tuple[str, str], str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        skill_id, folder, digest = (str(row.get(key) or "").strip() for key in ("id", "folder", "sha256"))
        if skill_id and folder and _DIGEST.fullmatch(digest):
            entries[(skill_id, folder.strip("/"))] = digest
    return entries, True


def _declared_owners(data_root: Path) -> set[str]:
    try:
        settings = yaml.safe_load((data_root / "project.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return set()
    knowledge = settings.get("knowledge") if isinstance(settings, Mapping) else None
    owners = knowledge.get("skill_owners") if isinstance(knowledge, Mapping) else None
    return {str(row.get("id")) for row in owners or [] if isinstance(row, Mapping) and row.get("id")}


def core_skills(data_root: Path, workspace: Path) -> list[CoreSkill]:
    """The project skills of the view's ``data/`` folder, in path order, each with its verification (W1190)."""

    skills, _orphans = core_skills_verified(data_root, workspace)
    return skills


def core_skills_verified(data_root: Path, workspace: Path, *, builtin: bool = False,
                         ) -> tuple[list[CoreSkill], list[str]]:
    """The skills, each checked against the ledger, and the ledger entries whose folder is gone.

    ``builtin``: ``data_root`` is the package's built-ins folder (W1190); its owners are the package's, so none is
    reported as undeclared.
    """

    declared = _declared_owners(data_root)
    ledger, ledger_ok = read_ledger(data_root)
    found: list[CoreSkill] = []
    skills_root = data_root / "skills"
    root = data_root.resolve()
    seen_folders: set[str] = set()
    for path in sorted(skills_root.glob("*/**/SKILL.md")):
        if path.is_symlink() or not path.is_file() or root not in path.resolve().parents:
            continue
        try:
            meta = _front_matter(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            meta = {}
        owner = str(meta.get("owner") or "").strip()
        if not owner:
            # the old layout, skills/<owner>/<tree path>/<skill>/: the owner is the first folder, until it has moved
            owner = path.relative_to(skills_root).parts[0]
            LOGGER.info("Problem Board core skill outcome=read code=skill_owner_from_folder folder=%s",
                        path.parent.relative_to(skills_root).as_posix())
        name = str(meta.get("name") or path.parent.name).strip()
        skill_id = str(meta.get("id") or "").strip()
        relative = path.parent.relative_to(skills_root).as_posix()
        seen_folders.add(relative)
        digest, code = "", ""
        try:
            digest = folder_digest(path.parent)
        except FolderHasLink:
            code = "skill_folder_has_link"
        except OSError:
            code = "skill_folder_unreadable"
        if not code and name in SHIPPED_NAMES:
            code = "skill_name_shipped_by_pb"
        if not code:
            if not ledger_ok:
                code = "skill_ledger_unreadable"
            elif (skill_id, relative) not in ledger:
                code = "skill_unverified"
            elif ledger[(skill_id, relative)] != digest:
                code = "skill_changed_since_verified"
        found.append(CoreSkill(
            name=name, owner=owner, owner_declared=builtin or owner in declared, folder=path.parent,
            local=PurePosixPath(os.path.relpath(path, workspace)), summary=_summary(path), skill_id=skill_id,
            relative=relative, digest=digest, verified=not code, code=code, builtin=builtin))
        if len(found) >= MAX_SKILLS:
            break
    orphans = sorted(f"{skill_id} ({folder})" for skill_id, folder in ledger if folder not in seen_folders)
    return found, orphans


def with_builtin_skills(project: list[CoreSkill], builtin: list[CoreSkill]) -> list[CoreSkill]:
    """The project's skills, then the built-in ones; a built-in skill whose name a project skill has is shadowed.

    A project skill of the name wins whether or not it is verified yet, so a team's own version never flips back to
    the built-in one while it waits for the keeper (W1190).
    """

    names = {skill.name for skill in project}
    shadowed = [replace(skill, verified=False, code="skill_shadowed_by_project") if skill.name in names else skill
                for skill in builtin]
    return [*project, *shadowed]


def _inside_workspace(workspace: Path, directory: Path) -> bool:
    """Whether ``directory`` (existing or not) resolves inside ``workspace``, through any symlinked parent.

    Review of #1065: a runtime skill folder that is a symlink out of the workspace is never written or cleaned.
    """

    try:
        directory.resolve().relative_to(workspace.resolve())
    except ValueError:
        return False
    return True


def _managed(link: Path, views: Path, extra_roots: Iterable[Path] = ()) -> bool:
    """A link pb made: a symlink whose target is inside the workspace's context views, or inside the board's copy of
    the built-ins (``extra_roots``, W1219 step 3)."""

    if not link.is_symlink():
        return False
    target = Path(os.path.normpath(link.parent / os.readlink(link)))
    return any(root == target or root in target.parents for root in (views, *extra_roots))


def ensure_skill_links(workspace: str | Path, runtime_kind: str, skills: Iterable[CoreSkill], *,
                       extra_roots: Iterable[Path] = ()) -> SkillLinks:
    """Link each skill into the runtime's skill folder; remove pb's links to skills that are gone.

    ``extra_roots``: further places pb's links may point into (the board's copy of the built-ins, W1219 step 3)."""

    extra_roots = tuple(extra_roots)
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
        if skill.code != "skill_shadowed_by_project":   # W1190: never linked, so never a duplicate either
            counts[skill.name] = counts.get(skill.name, 0) + 1
    wanted: dict[str, CoreSkill] = {}
    for skill in result.skills:
        if not skill.verified:
            continue   # W1190: never linked; an earlier link of it is removed below with the skills that are gone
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
            if not _managed(link, views, extra_roots):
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
        if entry.name not in wanted and _managed(entry, views, extra_roots):
            entry.unlink()
            result.removed.append(entry.name)
    for skill in result.skills:
        if not skill.verified and skill.code != "skill_in_account_profile":
            LOGGER.info("pb worker context step=skills outcome=not_linked code=%s skill=%s digest=%s", skill.code,
                        skill.skill_id or skill.name, skill.digest[:12])
    LOGGER.info("pb worker context step=skills outcome=linked runtime=%s linked=%d not_verified=%d refused=%d "
                "removed=%d", runtime_kind, len(result.linked), sum(not s.verified for s in result.skills),
                len(result.refused), len(result.removed))
    return result


def remove_skill_links(workspace: str | Path, *, extra_roots: Iterable[Path] = ()) -> list[str]:
    """Remove every link pb made into the context views, or into ``extra_roots`` (a project whose skills are not read
    from a Core)."""

    workspace = Path(workspace)
    extra_roots = tuple(extra_roots)
    views = Path(os.path.normpath(workspace / ".pb" / "context"))
    removed: list[str] = []
    for relative in SKILL_DIRS.values():
        directory = workspace / relative
        if not _inside_workspace(workspace, directory):
            continue
        for entry in sorted(directory.iterdir()) if directory.is_dir() else []:
            if _managed(entry, views, extra_roots):
                entry.unlink()
                removed.append(f"{relative}/{entry.name}")
    return removed


def render_skills(links: SkillLinks) -> list[str]:
    """The block's skills section: each skill with its owner, and where (or why not) it is linked."""

    builtin = [skill for skill in links.skills if skill.builtin]
    project = [skill for skill in links.skills if not skill.builtin]
    if not links.skills and not links.orphans and not links.builtins_code and not links.builtin_orphans:
        return []
    refused = dict(links.refused)
    lines = ["", "## Project skills (offered to every agent of the project; the owner is who the skill is for)",
             "",
             "A skill is installed once the project's keeper has verified it in the data place's "
             "`skills/verified.yaml`; a changed skill waits for the keeper again."]
    lines.extend(_skill_line(skill, links, refused) for skill in project)
    for orphan in links.orphans:
        lines.append(f"- ledger entry `{orphan}`: its folder is not in the data place; applied to nothing")
    if builtin or links.builtins_code or links.builtin_orphans:
        lines.extend(["", "### Built-in skills (the package's own, offered to every agent of the project)", ""])
        if links.builtins_code:
            from .relay_core_view import BUILTINS_REASONS

            reason = BUILTINS_REASONS.get(links.builtins_code, links.builtins_code)
            place = f" (`{links.builtins_place}`)" if links.builtins_place else ""
            lines.append(f"Not on this machine{place}: {reason} ({links.builtins_code}).")
        elif links.account_dir:
            # W1219 step 3: the board's skills live once in the agent's account profile
            lines.append(f"Read from {links.builtins_place}. Each is installed once the keeper has verified it in "
                         f"the built-ins' `skills/verified.yaml`, in this agent's account profile (`{links.account_dir}`)"
                         "; a project skill of the same name wins, in this workspace.")
        else:
            lines.append(f"Read from `{links.builtins_place}` at the same commit. Each is installed once the keeper "
                         "has verified it in the built-ins' `skills/verified.yaml`; a project skill of the same "
                         "name wins.")
        lines.extend(_skill_line(skill, links, refused) for skill in builtin)
        for orphan in links.builtin_orphans:
            lines.append(f"- ledger entry `{orphan}`: its folder is not in the built-ins; applied to nothing")
    return lines


def _skill_line(skill: CoreSkill, links: SkillLinks, refused: Mapping[str, str]) -> str:
    """One skill's line: its owner, and where (or why not) it is linked."""

    owner = f"owner `{skill.owner}`" + ("" if skill.owner_declared else ", not declared in knowledge.skill_owners")
    if skill.code == "skill_in_account_profile":
        where = f"installed in this agent's account profile as `{links.account_dir}/{skill.name}`"
    elif skill.code == "skill_shadowed_by_project":
        where = "the project's version, in this workspace, is the one used (skill_shadowed_by_project)"
    elif not skill.verified:
        where = f"not installed: {UNVERIFIED_REASONS.get(skill.code, skill.code)} ({skill.code}"
        where += f"; folder `{skill.relative}`, digest `{skill.digest}`)" if skill.digest else ")"
    elif skill.name in refused:
        where = f"not linked ({refused[skill.name]})"
    elif skill.name in links.linked:
        where = f"linked as `{links.skill_dir}/{skill.name}`"
    else:
        where = f"read `{skill.local}`"
    return f"- `{skill.name}` ({owner}; {where})" + (f": {skill.summary}" if skill.summary else "")


__all__ = ["LEDGER", "SHIPPED_NAMES", "SKILL_DIRS", "UNVERIFIED_REASONS", "CoreSkill", "FolderHasLink", "SkillLinks", "core_skills",
           "core_skills_verified", "with_builtin_skills", "ensure_skill_links", "folder_digest", "read_ledger", "remove_skill_links",
           "render_skills"]
