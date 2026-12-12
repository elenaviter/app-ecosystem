"""An agent workspace's AGENTS.md / CLAUDE.md, made only from its project's files (W802).

Operator, 2026-10-13: "workspace must get this in form of AGENTS.md so this
works for other type of agents. and if this is claude agent than simply
additionally also the CLAUDE.md which imports AGENTS.md" (W779), then, after
the first new agent enrolled (W802): "not sure actually why we promise the
CLAUDE.md and AGENTS.md will be written. that is wrong.", "CLAUDE.md /
AGENTS.md made from project file (which we have multiple of them).", "and in
case of new project even NONE" and "the folders must be aliases".

So ``pb worker context`` writes one managed block into the workspace's
AGENTS.md from the project's files list, and only the files present in this
agent's clones: the direction, instructions, facts and environment files (an ``@``
import for Claude, a path to read for Codex) and the further files with their
descriptions (read when the description fits). A Claude Code workspace also
gets a CLAUDE.md whose managed block imports AGENTS.md. Nothing is written at
enrollment, and a project that lists no files (or none present yet) has no
block: an earlier block is removed. A workspace is always ``<root>/<alias>``;
without an alias nothing is written.

Every write is atomic. Text outside the markers belongs to the user and is
never changed; a file left with nothing else is removed. A workspace inside a
git work tree, or one git cannot be asked about, is never written.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

BEGIN = "<!-- problem-board:begin"
END = "<!-- problem-board:end -->"
_BLOCK = re.compile(r"\n*<!-- problem-board:begin [^>]*-->\n.*?\n<!-- problem-board:end -->\n?", re.S)
_BLOCK_BODY = re.compile(r"<!-- problem-board:begin (?P<marker>[^>]*)-->\n(?P<body>.*?)\n<!-- problem-board:end -->", re.S)
# W779's block (the pb rules, "rev=") and its single instructions link are retired by W802.
LEGACY_LINK = Path(".problem-board") / "project-instructions.md"
CLAUDE_RUNTIMES = frozenset({"claude-code"})
# The project's direction file (the goal and how the product must feel, in the words of the people who steer it) is
# imported first, before the instructions: the coordinator's product change of 4 Dec 2026, which added the purpose.
# The product's architecture is the fifth, imported last (operator, 9 Dec 2026: "add it actually to core files").
PURPOSES = (("direction", "Direction"), ("instructions", "Instructions"), ("facts", "Facts"),
            ("environment", "Environment"), ("architecture", "Architecture"))
_KNOWN_PURPOSES = frozenset(purpose for purpose, _label in PURPOSES)


def _present(files: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [row for row in files if str(row.get("state") or "") == "present" and row.get("alias") and row.get("path")]


def _unread(files: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """W1302: files the board's copy could not give, each shown with its code, never dropped."""

    return [row for row in files if str(row.get("state") or "") == "unread" and row.get("code") and row.get("path")]


def render_body(files: Iterable[Mapping[str, Any]], runtime_kind: str) -> str:
    """The block for the files present (in this agent's clones, or W1305 the board's copy); "" when there are none.

    W1305: a row read from the board's copy carries ``import_path`` (its body in the view, W1318), imported in place
    of the clone's path; the heading keeps the Card's path. A row the copy could not give is a line with its code.
    """

    files = list(files)
    present = _present(files)
    unread = _unread(files)
    if not present and not unread:
        return ""
    claude = runtime_kind in CLAUDE_RUNTIMES
    lines = [
        "# Project files (managed by pb from the project card; edit nothing between the markers)",
        "",
        "Read the project's own files before you work. Paths are in this workspace.",
    ]
    if any(row.get("import_path") for row in present):
        commit = next(str(row.get("source_commit") or "") for row in present if row.get("import_path"))
        lines.append(f"The project's own files are read from the board's copy at `{commit[:12]}`, without their "
                     "front matter; your clone is for searching and editing.")
    for purpose, label in PURPOSES:
        row = next((item for item in present if item.get("purpose") == purpose), None)
        if row is None:
            missed = next((item for item in unread if item.get("purpose") == purpose), None)
            if missed is not None:
                lines += ["", f"## {label}: `{missed['alias']}/{missed['path']}`",
                          f"Not read: {missed.get('reason') or 'the file could not be read'} ({missed['code']})."]
            continue
        local = f"{row['alias']}/{row['path']}"
        source = str(row.get("import_path") or local)
        lines += ["", f"## {label}: `{local}`"]
        lines.append(f"@{source}" if claude else f"Read `{source}` at the start of every session.")
    # A purpose this client does not know yet (a newer board) is still read, as a further file, never dropped.
    further = [item for item in present if item.get("purpose") not in _KNOWN_PURPOSES]
    further_unread = [item for item in unread if item.get("purpose") not in _KNOWN_PURPOSES]
    if further or further_unread:
        lines += ["", "## Further files (read one when its description fits the task)"]
        for row in further:
            description = str(row.get("description") or "").strip()
            source = str(row.get("import_path") or f"{row['alias']}/{row['path']}")
            lines.append(f"- `{source}`" + (f": {description}" if description else ""))
        for row in further_unread:
            lines.append(f"- `{row['alias']}/{row['path']}`: not read, {row.get('reason') or 'unreadable'} "
                         f"({row['code']})")
    return "\n".join(lines)


def render_package_body(area: Any, runtime_kind: str, *, location: str, commit: str = "", branch: str = "") -> str:
    """W1066: the block for a project whose files live in its knowledge package's project area.

    W1082 track B: read at ``commit`` of the Core's default branch ``branch``, which the block names.
    """

    claude = runtime_kind in CLAUDE_RUNTIMES
    lines = [
        "# Project files (managed by pb from the project's knowledge package; edit nothing between the markers)",
        "",
        f"The project keeps its files in its knowledge package, `{location}`, project area. Paths are in this workspace.",
    ]
    if commit:
        lines.append(f"Read at commit `{commit}` of the Core's default branch `{branch}`; pb worker context reads the "
                     "newest one again.")
    lines += ["", "## Read first"]
    for item in area.read_first:
        local = f"{area.local_root}/{item.path}"
        lines.append(f"@{local}" if claude else f"Read `{local}` at the start of every session.")
    if area.further:
        lines += ["", "## Further files (read one when its summary fits the task)"]
        for item in area.further:
            lines.append(f"- `{area.local_root}/{item.path}`" + (f": {item.summary}" if item.summary else ""))
    return "\n".join(lines)


def render_package_absent_body(*, location: str, state: str, reason: str, code: str = "core_unreadable") -> str:
    """W1066: the one block for a project whose files are in a package this agent cannot read here.

    W1082 track B: it names its code, so the person and the log say the same thing.
    """

    return "\n".join([
        "# Project files (managed by pb from the project's knowledge package; edit nothing between the markers)",
        "",
        f"The project keeps its files in its knowledge package, `{location}`, which is not readable here "
        f"(`{state}`, {code}): {reason}",
        "Ask the project's coordinator before working without them.",
    ])


def render_package_uninitialized_body(*, location: str, code: str) -> str:
    """W1082 track B: a configured Core that holds no instructions yet, and the step that gives it them."""

    step = ("initialize the Core first (the package's `knowledge init`), then migrate the project's Card files"
            if code == "core_not_initialized" else
            "migrate the project's Card files into it (`data/wiki/project/instructions.md`)")
    return "\n".join([
        "# Project files (managed by pb from the project's knowledge package; edit nothing between the markers)",
        "",
        f"The project's Core, `{location}`, holds no instructions yet ({code}): {step}.",
        "Ask the project's coordinator before working without them.",
    ])


def _git_refusal(path: Path) -> str:
    """The named state that refuses this folder, or "" to write; fails closed when git cannot answer."""

    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        result = subprocess.run(
            ["git", "-C", str(probe), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "workspace_git_check_failed"
    if result.returncode == 0 and result.stdout.strip() == "true":
        return "workspace_is_git_worktree"
    return ""


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        if path.exists():
            os.chmod(temporary, path.stat().st_mode & 0o777)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _without_block(text: str) -> str:
    return _BLOCK.sub("\n", text).strip("\n")


def _set(path: Path, block: str) -> bool:
    """Put ``block`` (or no block) into ``path``; user text stays; an empty file is removed. True when changed."""

    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    user = _without_block(existing)
    if block:
        updated = (user + "\n\n" if user else "") + block + "\n"
    else:
        updated = (user + "\n") if user else ""
    if updated == existing:
        return False
    if updated:
        _atomic_write(path, updated)
    else:
        path.unlink(missing_ok=True)
    return True


def _block(marker: str, body: str) -> str:
    return f"{BEGIN} {marker} -->\n{body}\n{END}"


def workspace_refusal(workspace: str | Path, alias: str) -> str:
    """Why pb must not change this workspace's managed files, or "" (the alias-folder and Git-worktree guards).

    Review of #1065: checked before pb changes anything in the workspace, skill links included.
    """

    root = Path(workspace)
    # W1060: the agent's own folder, or one project's folder directly inside it.
    if not alias or (root.name != alias and root.parent.name != alias):
        return "workspace_is_not_an_alias_folder"
    return _git_refusal(root)


def ensure_project_files_block(
    workspace: str | Path, *, alias: str, runtime_kind: str, project_id: str, files_revision: int,
    files: Iterable[Mapping[str, Any]], body: str | None = None, knowledge_revision: int | None = None,
) -> dict[str, Any]:
    """Write, refresh or remove the workspace's managed block from the project's files; report what changed.

    W1066: ``body`` replaces the card's rendering when the files come from the knowledge package; its marker
    then also names the section's revision, so a change of package refreshes the block.
    """

    root = Path(workspace)
    # W1060: the agent's own folder, or one project's folder directly inside it.
    if not alias or (root.name != alias and root.parent.name != alias):
        return {"workspace": str(root), "state": "workspace_is_not_an_alias_folder", "written": []}
    refusal = _git_refusal(root)
    if refusal:
        return {"workspace": str(root), "state": refusal, "written": []}
    body = render_body(files, runtime_kind) if body is None else body
    marker = f"project={project_id} files_revision={int(files_revision)}"
    if knowledge_revision is not None:
        marker += f" knowledge_revision={int(knowledge_revision)}"
    written: list[str] = []
    if (root / LEGACY_LINK).is_symlink():
        (root / LEGACY_LINK).unlink()
        written.append(f"{LEGACY_LINK} (removed)")
    agents = _block(marker, body) if body else ""
    if (root / "AGENTS.md").exists() or agents:
        if _set(root / "AGENTS.md", agents):
            written.append("AGENTS.md" if agents else "AGENTS.md (block removed)")
    claude = _block(marker, "@AGENTS.md") if body and runtime_kind in CLAUDE_RUNTIMES else ""
    if (root / "CLAUDE.md").exists() or claude:
        if _set(root / "CLAUDE.md", claude):
            written.append("CLAUDE.md" if claude else "CLAUDE.md (block removed)")
    return {"workspace": str(root), "state": "written" if body else "none", "written": written}


def remove_unattended_project_blocks(
    workspace: str | Path, *, alias: str, attended_project_ids: set[str]
) -> list[str]:
    """Remove obsolete project imports while preserving user text and other managed blocks."""

    root = Path(workspace)
    if root.is_symlink() or workspace_refusal(root, alias):
        return []

    def keep(match: re.Match[str]) -> str:
        marker = match.group("marker").split()
        if marker and marker[0].startswith("project=") and marker[0][8:] not in attended_project_ids:
            return ""
        return match.group(0)

    written = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        path = root / name
        if path.is_symlink() or not path.is_file():
            continue
        existing = path.read_text(encoding="utf-8")
        updated = _BLOCK_BODY.sub(keep, existing)
        if updated == existing:
            continue
        if updated.strip():
            _atomic_write(path, updated)
        else:
            path.unlink()
        written.append(name)
    return written


def remove_legacy_rules(workspace: str | Path) -> dict[str, Any]:
    """Remove only W779's pb-rules blocks and instructions link; a project-files block stays."""

    root = Path(workspace)
    refusal = _git_refusal(root)
    if refusal:
        return {"workspace": str(root), "state": refusal, "written": []}
    written: list[str] = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        path = root / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        legacy = [m for m in _BLOCK_BODY.finditer(text) if m.group("marker").startswith("rev=")]
        if not legacy:
            continue
        kept = text
        for match in legacy:
            kept = kept.replace(match.group(0), "")
        kept = re.sub(r"\n{3,}", "\n\n", kept).strip("\n")
        if kept:
            _atomic_write(path, kept + "\n")
        else:
            path.unlink()
        written.append(f"{name} (pb rules block removed)")
    if (root / LEGACY_LINK).is_symlink():
        (root / LEGACY_LINK).unlink()
        written.append(f"{LEGACY_LINK} (removed)")
    return {"workspace": str(root), "state": "ok", "written": written}


__all__ = ["ensure_project_files_block", "remove_legacy_rules", "render_body"]
