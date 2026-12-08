"""W1219 step 3: the board's built-in skills, installed once in each agent's account profile.

The operator, 7 Dec 2026 23:29-23:31Z (W1219): "the skills must be installed by board on machine in the agent
profile"; "board skills - in the account profile on machine (claude account, codex account). per project - in the per
agent". The coordinator and the keeper, 8 Dec 03:34-03:37Z, confirmed the design and its amendment:

- **The source** is the board's copy of PM Center's built-ins this machine holds (``builtins_cache``, W1219 step 1),
  checked against its own ``skills/verified.yaml`` exactly as before (``core_skills_verified(builtin=True)``). So a
  project with no PM Center data gets them too.
- **The profile** is the account profile of the agent running ``pb worker context``: its own ``CLAUDE_CONFIG_DIR``
  (else ``~/.claude``) for Claude Code, and ``$HOME/.agents/skills`` for Codex (Codex's documented user folder; it
  names no ``CODEX_HOME`` folder). A profile no agent here runs with is never touched (W975). The agent's own
  session writes it, so its machine user is the one whose ``$HOME`` that is.
- **One home per skill, and the project's own version wins (W1190).** Neither runtime lets a project skill win over
  a user skill of the same name. Claude Code's skills page (code.claude.com/docs/en/skills, "Resolve skills that
  share a name", read 8 Dec 2026): "Enterprise over personal, and personal over project. With deploy in both
  ~/.claude/skills/ and the project's .claude/skills/, /deploy runs the personal one." Codex's skills page (read the
  same day): "If two skills share the same name, Codex doesn't merge them; both can appear in skill selectors." So a
  built-in skill goes into a profile only while no project served through that profile has its own skill of that
  name. While one does, the built-in is *withheld* from the profile: the project's version is linked in its own
  workspaces, and the built-in in the workspaces of the profile's other projects (``cli._project_files_block``).
- **It stays current.** Each pass records this workspace's project skill names in the profile's record
  (:data:`RECORD`), drops workspaces that are gone, and moves a built-in into or out of the profile as those names
  change. Each move is logged with the name and both places.
- **The same safety as the workspace links.** pb manages only links that point into the board's copy
  (``pm-center-builtins/``). A name some other folder or link holds (the person's own skill, or pb's own
  problem-board-worker) is refused and reported, never overwritten. An unverified skill is never linked, and a
  skill gone from a newer copy loses its link. The copy before the current one stays (``builtins_cache``), so a
  running session's skill doesn't break.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping

from .core_skills import _NAME, SHIPPED_NAMES, CoreSkill

LOGGER = logging.getLogger(__name__)
RECORD = ".pb-builtins.json"   # in the profile's skills folder: each workspace's project skill names, and the state
MAX_WORKSPACES = 200


@dataclass
class AccountSkills:
    directory: str = ""                                            # the profile's skills folder
    linked: list[str] = field(default_factory=list)                # installed in the profile
    withheld: list[str] = field(default_factory=list)              # a project served here has its own of the name
    refused: list[tuple[str, str]] = field(default_factory=list)   # (name, code)
    removed: list[str] = field(default_factory=list)
    code: str = ""                                                 # why nothing was installed ("" when it ran)


def account_skill_dir(runtime_kind: str, *, environ: Mapping[str, str] | None = None,
                      home: str | Path | None = None) -> Path | None:
    """The account profile's skills folder this runtime loads user skills from, or None for another runtime."""

    if runtime_kind == "claude-code":
        from .procedures import claude_config_root

        return claude_config_root(home, None, environ=environ) / "skills"
    if runtime_kind == "codex":
        return (Path(home).expanduser() if home is not None else Path.home()) / ".agents" / "skills"
    return None


def _managed(link: Path, root: Path) -> bool:
    """A link pb made into the board's copy: a symlink whose target is inside ``root`` (``pm-center-builtins``)."""

    if not link.is_symlink():
        return False
    target = Path(os.path.normpath(link.parent / os.readlink(link)))
    return root == target or root in target.parents


def _read_record(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_record(path: Path, value: Mapping) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_text(json.dumps(dict(value), sort_keys=True, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def install(directory: Path, builtins_root: Path, skills: Iterable[CoreSkill], *, workspace: str,
            project_names: Iterable[str]) -> AccountSkills:
    """Install the verified built-in ``skills`` into the profile's skills folder ``directory``.

    ``project_names`` are the names of this workspace's own project skills (verified or not: the project's version
    wins while it waits for the keeper, W1190). The caller holds no lock; this takes the profile folder's.
    """

    from .relay_core_view import directory_lock

    directory, root = Path(directory), Path(os.path.normpath(builtins_root))
    result = AccountSkills(directory=str(directory))
    skills = [skill for skill in skills if skill.builtin]
    directory.mkdir(parents=True, exist_ok=True)
    with directory_lock(directory):
        record_path = directory / RECORD
        record = _read_record(record_path)
        workspaces = {str(key): sorted({str(name) for name in names if str(name)})
                      for key, names in dict(record.get("workspaces") or {}).items()
                      if isinstance(names, list) and Path(str(key)).is_dir()}
        workspaces[str(workspace)] = sorted({str(name) for name in project_names if str(name)})
        if len(workspaces) > MAX_WORKSPACES:
            workspaces = dict(sorted(workspaces.items())[-MAX_WORKSPACES:])
        shadow = {name for names in workspaces.values() for name in names}
        before_linked = set(record.get("linked") or [])
        wanted: dict[str, CoreSkill] = {}
        for skill in skills:
            if not skill.verified:
                continue
            if skill.name in SHIPPED_NAMES:
                result.refused.append((skill.name, "skill_name_shipped_by_pb"))
            elif not _NAME.fullmatch(skill.name):
                result.refused.append((skill.name, "skill_name_invalid"))
            elif skill.name in shadow:
                result.withheld.append(skill.name)
            else:
                wanted[skill.name] = skill
        for name, skill in wanted.items():
            link = directory / name
            target = str(skill.folder)
            if link.is_symlink() or link.exists():
                if not _managed(link, root):
                    result.refused.append((name, "skill_name_taken"))
                    continue
                if os.readlink(link) == target:
                    result.linked.append(name)
                    continue
            temporary = directory / f".{name}.pb-{os.getpid()}"
            if temporary.is_symlink():
                temporary.unlink()
            os.symlink(target, temporary, target_is_directory=True)
            os.replace(temporary, link)   # re-pointed in one step: a reader sees the old copy or the new one
            result.linked.append(name)
        for entry in sorted(directory.iterdir()):
            if entry.name not in wanted and _managed(entry, root):
                entry.unlink()
                result.removed.append(entry.name)
        for name in sorted(set(result.withheld) & before_linked):
            owners = sorted(key for key, names in workspaces.items() if name in names)
            LOGGER.info("pb worker context step=account_skills outcome=moved_out code=skill_shadowed_by_project "
                        "skill=%s profile=%s project_workspaces=%s", name, directory, ",".join(owners))
        for name in sorted(set(result.linked) - before_linked):
            if name in set(record.get("withheld") or []):
                LOGGER.info("pb worker context step=account_skills outcome=moved_in code=- skill=%s profile=%s",
                            name, directory)
        _write_record(record_path, {"workspaces": workspaces, "linked": sorted(result.linked),
                                    "withheld": sorted(result.withheld)})
    for name, code in result.refused:
        LOGGER.warning("pb worker context step=account_skills outcome=refused code=%s skill=%s profile=%s", code, name,
                       directory)
    LOGGER.info("pb worker context step=account_skills outcome=installed profile=%s linked=%d withheld=%d refused=%d "
                "removed=%d", directory, len(result.linked), len(result.withheld), len(result.refused),
                len(result.removed))
    return result


def loaded_from(runtime_kind: str, workspace: str | Path, *, environ: Mapping[str, str] | None = None,
                home: str | Path | None = None) -> list[dict[str, str]]:
    """Per skill name, the folder this agent's runtime loads it from (the keeper's point 3, W1219 step 3).

    Both places are read: the account profile's skills folder and the workspace's. A name in both is a clash: Claude
    Code loads the account's ("personal over project"), and Codex shows both ("doesn't merge them"). Each clash is
    logged with the name and both places.
    """

    from .core_skills import SKILL_DIRS

    account = account_skill_dir(runtime_kind, environ=environ, home=home)
    relative = SKILL_DIRS.get(runtime_kind)
    if account is None or relative is None:
        return []
    local = Path(workspace) / relative

    def names(folder: Path) -> set[str]:
        try:
            return {entry.name for entry in folder.iterdir()
                    if not entry.name.startswith(".") and (entry / "SKILL.md").is_file()}
        except OSError:
            return set()

    in_account, in_workspace = names(account), names(local)
    rows: list[dict[str, str]] = []
    for name in sorted(in_account | in_workspace):
        row = {"name": name, "loads": str((account if name in in_account else local) / name)}
        if name in in_account and name in in_workspace:
            row["also"] = str(local / name)
            if runtime_kind == "codex":
                row["loads"] = f"{account / name} and {local / name}"
                row["clash"] = "skill_clash_both_shown"
            else:
                row["clash"] = "skill_clash_account_wins"
            LOGGER.warning("pb worker inspect step=skills outcome=clash code=%s skill=%s account=%s workspace=%s",
                           row["clash"], name, account / name, local / name)
        rows.append(row)
    return rows


__all__ = ["RECORD", "AccountSkills", "account_skill_dir", "install", "loaded_from"]
