"""Move a project card's files into its knowledge package's project area (W1066 part 2).

The design note on W1066 and its amendments (reviewed by claude-app@e-home):

- **Only a ``git:`` location** is migrated (amendment 1, F1): a ``host:`` package is readable on one machine only,
  so its project keeps the card's files (``work_relay_knowledge_migration_host_location``).
- **The plan** (the default) maps every card file to its place in the package's adopting layout and refuses, before
  anything is written, what it cannot move whole: a dirty package tree, a target that exists, a listed file missing
  from the clone, a file it has no place for (a ``SKILL.md`` or a non-Markdown file other than the hosts index).
- **Apply** writes the pages and the tree nodes on a new branch of the package's repository and commits; the agent
  pushes it and opens the change request with the commands it prints. It never touches the card.
- **Nothing is lost:** each target records its source and line range in the manifest; :func:`verify` proves the
  target bodies, joined in order with each rewritten link turned back, equal each source.
- **Retire** (after the change request merged): every target must be on the repository's merged branch; then the
  card's files list is emptied (``project.set_files`` with ``[]``), which makes pb read the package (part 1).

The package's full checks run in its own pipeline (capture, index, catalog, check), which the knowledge keeper runs
on the change request; this module writes front matter that matches the package's article schema by construction.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping

import yaml

from ..contract.errors import DomainError
from .knowledge_location import HOSTS_INDEX, PACKAGE_DATA, PACKAGE_HOSTS_INDEX, parse_location
from .project_area import INSTRUCTIONS, PROJECT_AREA

NOTE = "moved from the project card's files (W1066)"
_LINK = re.compile(r"(\[[^\]]*\]\()([^)\s#]+)((?:#[^)]*)?\))")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:")  # repo:, https:, mailto:, ... never rewritten (review F1)
_PAGE = re.compile(r"^(?P<lead>\s*(?:-\s+)?page:\s*)(?P<page>[^\s#]+)(?P<tail>.*)$", re.M)
_SLUG = re.compile(r"[^a-z0-9]+")
TREE = PurePosixPath("ontology/product-tree")
TREE_ID = PurePosixPath("product-tree")  # a tree node's id path, inside the ontology component
NODES = {
    PurePosixPath("project"): ("Project", "What this project keeps for its agents: instructions, facts and environment."),
    PurePosixPath("project/facts"): ("Facts", "The project's facts, one subject per page."),
    PurePosixPath("project/environment"): ("Environment", "How to work on the project's machines."),
    PurePosixPath("project/environment/hosts"): ("Hosts", "The project's hosts index and the files each host needs."),
}


def refused(code: str, message: str, **details: Any) -> DomainError:
    return DomainError(code, message, status=409, details=details)


def slug(text: str, fallback: str = "page") -> str:
    value = _SLUG.sub("-", str(text).lower()).strip("-")[:60].strip("-")
    return value or fallback


@dataclass
class Target:
    path: PurePosixPath          # relative to the package data folder
    source: str                  # "<alias>/<path>"
    lines: tuple[int, int]       # 1-based, inclusive, in the source body (front matter removed)
    title: str
    summary: str
    body: str
    kind: str = "wiki"           # wiki | file
    rewrites: list[tuple[str, str]] = field(default_factory=list)  # (old fragment, new fragment), exact text


@dataclass
class Plan:
    data: Path                   # the package data folder in this workspace
    clone: Path                  # the repository clone holding it
    namespace: str
    sources: dict[str, str]      # "<alias>/<path>" -> source body (front matter removed)
    commits: dict[str, str]      # "<alias>/<path>" -> the clone's commit
    targets: list[Target]
    nodes: list[PurePosixPath]   # tree nodes to create, parents first
    refusals: list[dict[str, str]]


def _split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end >= 0:
            try:
                meta = yaml.safe_load(text[4:end]) or {}
            except yaml.YAMLError:
                meta = {}
            return (meta if isinstance(meta, dict) else {}), text[end + 5:]
    return {}, text


def _title(body: str, fallback: str) -> str:
    for line in body.splitlines():
        if line.startswith("#"):
            return line.lstrip("#").strip() or fallback
    return fallback


def _summary(body: str, fallback: str) -> str:
    for line in body.splitlines():
        text = line.strip()
        if text and not text.startswith(("#", "|", "-", "*", ">", "```")):
            return " ".join(text.split())[:200]
    return fallback


def _git(clone: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(clone), check=True, capture_output=True, text=True).stdout


def _namespace(project_root: Path) -> str:
    """The package's knowledge namespace from its settings, ``data/project.yaml`` (W1082 track A, section 2).

    A package laid out before the settings moved under data/ keeps them at the project root; that is read only
    when data/ holds none.
    """

    value: Any = {}
    for settings in (project_root / "data" / "project.yaml", project_root / "project.yaml"):
        try:
            value = yaml.safe_load(settings.read_text(encoding="utf-8")) or {}
        except OSError:
            continue
        except yaml.YAMLError:
            return "knowledge"
        break
    knowledge = value.get("knowledge") if isinstance(value, dict) else None
    namespace = str((knowledge or {}).get("namespace") or "knowledge") if isinstance(knowledge, dict) else "knowledge"
    return namespace if re.match(r"^[a-z][a-z0-9-]*$", namespace) else "knowledge"


def _facts_targets(source: str, body: str) -> list[Target]:
    """One page per ``## `` section; the text before the first one is the overview. Bodies stay verbatim."""

    lines = body.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.startswith("## ")]
    pieces: list[tuple[int, int, str]] = []
    first = starts[0] if starts else len(lines)
    if "".join(lines[:first]).strip():
        pieces.append((0, first, ""))
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        pieces.append((start, end, lines[start][3:].strip()))
    if not pieces:
        pieces.append((0, len(lines), ""))
    targets, used = [], set()
    for start, end, heading in pieces:
        name = slug(heading, "overview") if heading else "overview"
        while name in used:
            name += "-2"
        used.add(name)
        text = "".join(lines[start:end])
        title = heading or _title(text, "Facts")
        targets.append(Target(PROJECT_AREA / "facts" / f"{name}.md", source, (start + 1, max(start + 1, end)), title,
                              _summary(text.split("\n", 1)[1] if heading and "\n" in text else text, title), text))
    # The pieces cover every line exactly once: the overview may start at 0, then each section to the next.
    if pieces[0][0] != 0 and "".join(lines[:pieces[0][0]]).strip() == "":
        targets[0].body = "".join(lines[:pieces[0][0]]) + targets[0].body
        targets[0].lines = (1, targets[0].lines[1])
    return targets


def plan_migration(workspace: str, files: Mapping[str, Any], knowledge: Mapping[str, Any]) -> Plan:
    """What moving the card's files into the package would write, and every reason it cannot."""

    location = str(knowledge.get("location") or "").strip()
    if not location:
        raise refused("work_relay_knowledge_migration_no_location", "The card names no knowledge package.")
    parsed = parse_location(location)
    if parsed.kind != "git":
        raise refused("work_relay_knowledge_migration_host_location",
                      "A package in a folder on one host is readable there only, so its project keeps the card's "
                      "files (W1066 amendment 1).", location=location)
    clone = Path(workspace) / parsed.alias
    project_root = clone / parsed.path
    data = project_root / PACKAGE_DATA   # the knowledge root (W1082 finding 1)
    if not (clone / ".git").exists() or not data.is_dir():
        raise refused("work_relay_knowledge_migration_package_not_here",
                      "The package's folder is not in this agent's clone; clone and pull the repository first.",
                      location=location)
    refusals: list[dict[str, str]] = []
    if not (data / TREE / "node.md").is_file():
        refusals.append({"path": str(TREE / "node.md"), "reason": "package_tree_missing"})
    if _git(clone, "status", "--porcelain", "--", parsed.path).strip():
        refusals.append({"path": parsed.path, "reason": "package_tree_dirty"})
    namespace = _namespace(project_root)
    rows = [row for row in files.get("files") or [] if isinstance(row, Mapping)]
    if not rows:
        raise refused("work_relay_knowledge_migration_no_files", "The card lists no project files to move.")
    sources: dict[str, str] = {}
    commits: dict[str, str] = {}
    targets: list[Target] = []
    host_pages: dict[str, str] = {}
    further_names: set[str] = set()
    for row in rows:
        alias, path = str(row.get("alias") or ""), str(row.get("path") or "")
        key = f"{alias}/{path}"
        local = Path(workspace) / alias / path
        if not local.is_file():
            refusals.append({"path": key, "reason": "listed_file_missing"})
            continue
        text = local.read_text(encoding="utf-8")
        meta, body = _split_front_matter(text)
        sources[key] = body
        try:
            commits[key] = _git(Path(workspace) / alias, "rev-parse", "HEAD").strip()
        except (OSError, subprocess.CalledProcessError):
            commits[key] = ""
        purpose = str(row.get("purpose") or "")
        description = " ".join(str(row.get("description") or "").split())
        stem = PurePosixPath(path).stem
        line_count = max(1, len(body.splitlines()))
        if PurePosixPath(path).parts[-2:] == HOSTS_INDEX.parts:
            targets.append(Target(PACKAGE_HOSTS_INDEX, key, (1, line_count), "Hosts index", "", text, kind="file"))
            sources[key] = text
            try:
                index = yaml.safe_load(text) or {}
            except yaml.YAMLError:
                index = {}
            for host in index.get("hosts") or [] if isinstance(index, dict) else []:
                page = str((host or {}).get("page") or "") if isinstance(host, Mapping) else ""
                host_id = str((host or {}).get("host_id") or "") if isinstance(host, Mapping) else ""
                if page and host_id and page.endswith(".md"):
                    host_pages[str(PurePosixPath(path).parent / page)] = host_id
            continue
        if purpose == "instructions":
            target = INSTRUCTIONS
        elif purpose == "facts":
            targets += _facts_targets(key, body)
            continue
        elif purpose == "environment":
            target = PROJECT_AREA / "environment" / "overview.md"
        elif path in host_pages:
            target = PROJECT_AREA / "environment" / f"{host_pages[path]}.md"
        elif PurePosixPath(path).name == "SKILL.md" or PurePosixPath(path).suffix != ".md":
            refusals.append({"path": key, "reason": "no_place_in_the_package"})
            continue
        else:
            name = slug(stem)
            while name in further_names or name == "instructions":
                name += "-2"
            further_names.add(name)
            target = PROJECT_AREA / f"{name}.md"
        title = str(meta.get("title") or "") or _title(body, stem)
        summary = description or str(meta.get("summary") or "") or _summary(body, title)
        targets.append(Target(target, key, (1, line_count), title, summary, body))
    # Host pages the index names but the card does not list are moved with it.
    for page, host_id in host_pages.items():
        alias = next((t.source.split("/", 1)[0] for t in targets if t.path == PACKAGE_HOSTS_INDEX), "")
        key = f"{alias}/{page}"
        if key in sources:
            continue
        local = Path(workspace) / alias / page
        if local.is_file():
            meta, body = _split_front_matter(local.read_text(encoding="utf-8"))
            sources[key] = body
            try:
                commits[key] = _git(Path(workspace) / alias, "rev-parse", "HEAD").strip()
            except (OSError, subprocess.CalledProcessError):
                commits[key] = ""
            title = str(meta.get("title") or "") or _title(body, host_id)
            targets.append(Target(PROJECT_AREA / "environment" / f"{host_id}.md", key,
                                  (1, max(1, len(body.splitlines()))), title, _summary(body, title), body))
    seen: set[PurePosixPath] = set()
    for target in targets:
        if target.path in seen:
            refusals.append({"path": str(target.path), "reason": "two_sources_one_target"})
        seen.add(target.path)
        if (data / target.path).exists():
            refusals.append({"path": str(target.path), "reason": "target_exists"})
    if INSTRUCTIONS not in seen:
        refusals.append({"path": str(INSTRUCTIONS), "reason": "no_instructions_file_on_the_card"})
    _rewrite_links(Path(workspace), data, clone, targets)
    _rewrite_index_pages(targets, host_pages)
    needed = {PurePosixPath("project")}
    for target in targets:
        parent = target.path.parent.relative_to("wiki")
        while str(parent) not in ("", "."):
            needed.add(parent)
            parent = parent.parent
    nodes = [node for node in sorted(needed, key=lambda p: (len(p.parts), str(p)))
             if not (data / TREE / node / "node.md").exists()]
    for node in nodes:
        if node not in NODES:
            refusals.append({"path": str(TREE / node), "reason": "no_node_for_this_folder"})
    return Plan(data, clone, namespace, sources, commits, targets, nodes, refusals)


def _rewrite_links(workspace: Path, data: Path, clone: Path, targets: list[Target]) -> None:
    """Point each relative body link at the same file from the page's new place.

    A moved file's link goes to its new page; a file inside the package's repository gets a relative path; a file
    in another repository of the workspace gets the project's own ``repo:<alias>/<path>`` form, so no link climbs
    out of the package's repository (review F2). A link with a scheme (``repo:``, ``https:``, ...) or an absolute
    path is left as written (review F1).
    """

    moved: dict[Path, Path] = {}
    for t in targets:  # a split file's links go to its first page
        moved.setdefault((workspace / t.source).resolve(), data / t.path)
    root, clone_root = workspace.resolve(), clone.resolve()
    for target in targets:
        if target.kind != "wiki":
            continue
        source_dir = (workspace / target.source).resolve().parent
        new_dir = (data / target.path).parent

        def replace(match: re.Match) -> str:
            old = match.group(2)
            if _SCHEME.match(old) or old.startswith("/"):
                return match.group(0)
            resolved = (source_dir / old).resolve()
            destination = moved.get(resolved)
            if destination is not None:
                new = os.path.relpath(destination, new_dir).replace(os.sep, "/")
            else:
                try:
                    resolved.relative_to(clone_root)
                    new = os.path.relpath(resolved, new_dir.resolve()).replace(os.sep, "/")
                except ValueError:
                    try:
                        inside = resolved.relative_to(root)
                    except ValueError:
                        return match.group(0)  # outside the workspace: leave it as written
                    new = f"repo:{inside.as_posix()}"
            if new == old:
                return match.group(0)
            target.rewrites.append((f"]({old}", f"]({new}"))
            return f"{match.group(1)}{new}{match.group(3)}"

        target.body = _LINK.sub(replace, target.body)


def _rewrite_index_pages(targets: list[Target], host_pages: Mapping[str, str]) -> None:
    """The moved hosts index names each moved host page from its new place (review F3)."""

    index = next((t for t in targets if t.path == PACKAGE_HOSTS_INDEX), None)
    if index is None or not host_pages:
        return
    index_dir = PurePosixPath(index.source.split("/", 1)[1]).parent
    by_name = {str(PurePosixPath(page).relative_to(index_dir)) if PurePosixPath(page).is_relative_to(index_dir)
               else page: host for page, host in host_pages.items()}

    def replace(match: re.Match) -> str:
        host = by_name.get(match.group("page"))
        if not host:
            return match.group(0)
        new = f"../{host}.md"
        target_line = f"{match.group('lead')}{new}{match.group('tail')}"
        index.rewrites.append((match.group(0), target_line))
        return target_line

    index.body = _PAGE.sub(replace, index.body)


def _front_matter(plan: Plan, target: Target, commit: str, today: str) -> str:
    place = target.path.with_suffix("").relative_to("wiki")
    meta = {
        "id": f"{plan.namespace}:wiki:{place.as_posix()}",
        "title": target.title or place.name,
        "summary": target.summary or target.title or place.name,
        "status": "draft",
        "sources": [f"{target.source}@{commit}" if commit else target.source],
        "changed": [{"date": today, "note": NOTE}],
    }
    return "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=100) + "---\n"


def _node_text(plan: Plan, node: PurePosixPath, today: str) -> str:
    title, summary = NODES[node]
    parent = node.parent
    parent_id = f"{plan.namespace}:ontology:{(TREE_ID / parent).as_posix()}" if str(parent) != "." else \
        f"{plan.namespace}:ontology:{TREE_ID.as_posix()}"
    children = sorted(child for child in plan.nodes if child.parent == node)
    links: dict[str, list[str]] = {"broader": [parent_id]}
    if children:
        links["narrower"] = [f"{plan.namespace}:ontology:{(TREE_ID / child).as_posix()}" for child in children]
    meta = {"id": f"{plan.namespace}:ontology:{(TREE_ID / node).as_posix()}", "title": title, "summary": summary,
            "status": "draft", "links": links, "changed": [{"date": today, "note": NOTE}]}
    return "---\n" + yaml.safe_dump(meta, sort_keys=False, width=100) + f"---\n# {title}\n\n{summary}\n"


def _add_narrower(path: Path, child_id: str, today: str) -> None:
    meta, body = _split_front_matter(path.read_text(encoding="utf-8"))
    links = meta.setdefault("links", {})
    narrower = links.setdefault("narrower", [])
    if child_id not in narrower:
        narrower.append(child_id)
    meta.setdefault("changed", []).append({"date": today, "note": NOTE})
    path.write_text("---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=100) + "---\n" + body,
                    encoding="utf-8")


def plan_report(plan: Plan) -> dict[str, Any]:
    return {
        "package": str(plan.data),
        "namespace": plan.namespace,
        "moves": [{"source": t.source, "lines": f"{t.lines[0]}-{t.lines[1]}", "target": str(t.path),
                   "rewritten_links": len(t.rewrites)} for t in plan.targets],
        "nodes": [str(TREE / node / "node.md") for node in plan.nodes],
        "refusals": plan.refusals,
        "ready": not plan.refusals,
    }


def manifest(plan: Plan) -> dict[str, Any]:
    return {"schema": "pb.knowledge-migration.v1", "namespace": plan.namespace,
            "targets": [{"path": str(t.path), "source": t.source, "lines": list(t.lines), "kind": t.kind,
                         "rewrites": [list(r) for r in t.rewrites]} for t in plan.targets]}


def verify(plan: Plan) -> list[str]:
    """Sources whose text the targets do not reproduce exactly (each rewritten link turned back); [] when none."""

    lost = []
    for source, text in plan.sources.items():
        parts = []
        for target in (t for t in plan.targets if t.source == source):
            body = target.body
            for old, new in reversed(target.rewrites):
                body = body.replace(new, old, 1)
            parts.append(body)
        if "".join(parts) != text:
            lost.append(source)
    return lost


def apply_migration(plan: Plan, *, branch: str, today: str, base: str = "origin/HEAD",
                    author: str = "") -> dict[str, Any]:
    """Write the pages and nodes on ``branch`` in the package's repository and commit; never touches the card.

    The branch starts at ``base`` (the repository's merged branch, fetched): the clone must have exactly that
    commit checked out, so the change request carries only the move (review F4).
    """

    try:
        at_base = _git(plan.clone, "rev-parse", "HEAD").strip() == _git(plan.clone, "rev-parse", base).strip()
    except subprocess.CalledProcessError:
        at_base = False
    if not at_base:
        raise refused("work_relay_knowledge_migration_base",
                      f"Check out {base} (fetched) in the package's clone first; the change request must start there.",
                      base=base)
    if plan.refusals:
        raise refused("work_relay_knowledge_migration_refused", "Nothing was written; clear the named paths first.",
                      refusals=plan.refusals)
    lost = verify(plan)
    if lost:
        raise refused("work_relay_knowledge_migration_lossy", "The planned pages do not reproduce these files.",
                      sources=lost)
    _git(plan.clone, "checkout", "-q", "-b", branch)
    today_date = today
    for node in plan.nodes:
        path = plan.data / TREE / node / "node.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_node_text(plan, node, today_date), encoding="utf-8")
    top = PurePosixPath("project")
    if top in plan.nodes:
        _add_narrower(plan.data / TREE / "node.md", f"{plan.namespace}:ontology:{(TREE_ID / top).as_posix()}", today_date)
    for target in plan.targets:
        path = plan.data / target.path
        path.parent.mkdir(parents=True, exist_ok=True)
        if target.kind == "file":
            path.write_text(target.body, encoding="utf-8")
        else:
            commit = plan.commits.get(target.source, "")
            path.write_text(_front_matter(plan, target, commit, today_date) + target.body, encoding="utf-8")
    relative = plan.data.relative_to(plan.clone)
    _git(plan.clone, "add", "--", str(relative))
    message = (f"Move the project card's files into the knowledge package (W1066)\n\n"
               f"{len(plan.targets)} pages and files from {len(plan.sources)} card files, "
               f"{len(plan.nodes)} new tree nodes. The card is unchanged until this merges and its files retire.")
    args = ["-c", f"user.name={author}"] if author else []
    _git(plan.clone, *args, "commit", "-q", "-m", message)
    return {"branch": branch, "commit": _git(plan.clone, "rev-parse", "HEAD").strip(), "manifest": manifest(plan)}


def merged_targets_missing(plan: Plan, ref: str) -> list[str]:
    """Targets not present at ``ref`` (the repository's merged branch) in this clone."""

    relative = plan.data.relative_to(plan.clone)
    missing = []
    for target in plan.targets:
        try:
            _git(plan.clone, "cat-file", "-e", f"{ref}:{(relative / target.path).as_posix()}")
        except subprocess.CalledProcessError:
            missing.append(str(target.path))
    return missing


__all__ = ["Plan", "Target", "apply_migration", "manifest", "merged_targets_missing", "plan_migration",
           "plan_report", "verify"]
