"""W1218 part 2: the serving machine applies one agent's journal write to the project's journal.

The agent asks ``project.core.view.request`` with the agent-only tool ``journal_write``. The board passes it to the
project's serving machine with the author it read from the asking Card. This module applies it:

- **Which journal.** The project's declared journal roots (``project.yaml`` ``journals``, at the newest commit
  served). A new entry goes to the root it names, else the first. An edit goes to the root holding its path.
- **A root in a repository.** The decision, 8 Dec 2026, from the coordinator: "the serving machine commits and pushes
  to the journal repository's default branch, with the index in the same commit; the operator ruled no pull request
  for knowledge writes [...] If the push is refused (branch protection), fall back to (b), a branch and PR the keeper
  merges, logged with its code."
  - The serving machine fetches the newest default branch and applies the write in a fresh worktree of its own
    clone. When the file sits in a PM Center project (a folder with ``data/project.yaml`` and ``data/index/``), it
    runs PM Center's ``knowledge index-update`` and stages ``data/index/`` into the same commit.
  - It commits as this machine's Card identity, with the agent as co-author, and pushes over HTTPS with the Card's
    GitHub key.
  - A push behind a newer commit is retried once on the newest commit. An edit is then checked against that
    commit's bytes.
  - A push the repository refuses (a protected branch, a ruleset) goes to a branch ``journal/<date>-<slug>-<id>``
    with a pull request.
- **A root kept on this machine.** The file is written in place under a lock.
- **Answer:** the path, the new version, and the commit, branch or pull request. Logs carry codes and ids, never the
  text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Awaitable, Callable, Mapping

import yaml

from ..contract.errors import DomainError
from . import journal_write as jw
from . import relay_core_view

LOGGER = logging.getLogger("project_board.relay.journal_write")

JOURNAL_WRITE_TOOL = "journal_write"
# The board's cap on an agent's journal write (AGENT_WRITE_MAX_INPUT_BYTES): under the Data Bus's smallest package limit.
WRITE_INPUT_MAX_BYTES = 200_000
PUSH_ATTEMPTS = 2
INDEX_TIMEOUT_SECONDS = 180
_LOCKS: dict[str, asyncio.Lock] = {}
_PROTECTED = re.compile(r"protected branch|GH006|GH013|rule violations|Changes must be made through a pull request",
                        re.I)
_BEHIND = re.compile(r"non-fast-forward|fetch first|\[rejected\]|failed to push some refs", re.I)

TokenFor = Callable[[str], Callable[[], Awaitable[str]]]


def _refuse(code: str, reason: str, **details: Any) -> DomainError:
    return DomainError(code, reason, status=409, details=details)


def _lock(key: str) -> asyncio.Lock:
    return _LOCKS.setdefault(key, asyncio.Lock())


def pick_root(roots: list[Mapping[str, Any]], value: Mapping[str, Any]) -> Mapping[str, Any]:
    """The declared root a write goes to: for an edit, the one holding its path; for a new entry, the one named, else
    the first."""

    declared = [row for row in roots if isinstance(row, Mapping) and str(row.get("path") or "")]
    if not declared:
        raise _refuse("journal_write_no_journal", "This project declares no journal to write to.")
    # The keeper, 8 Dec 2026: journals follow the product tree; a project whose journals node is declared keeps its
    # older dated folders for history, and nothing new goes there, so a write is refused in them.
    nodes = [row for row in declared if entry_folder(row)]

    def writable(row: Mapping[str, Any]) -> Mapping[str, Any]:
        if nodes and not entry_folder(row):
            raise _refuse("journal_write_root_history",
                          "That journal folder is kept for history; write in the project's journals node instead.",
                          root=str(row.get("path") or ""))
        return row

    if str(value.get("mode") or "") == "edit":
        rel = jw.safe_relative(str(value.get("path") or ""))
        repository = str(value.get("repository") or "")
        holding = [row for row in declared if rel.is_relative_to(PurePosixPath(str(row["path"])))
                   and (not repository or repository == str(row.get("repository") or ""))]
        if not holding:
            raise _refuse("journal_write_path_unknown", "That path is in none of the project's journals.")
        # the deepest root holding the path (a node folder may sit inside an older root)
        return writable(max(holding, key=lambda row: len(PurePosixPath(str(row["path"])).parts)))
    named = str(value.get("root") or "")
    if named:
        for row in declared:
            if str(row["path"]) == named:
                if entry_folder(row) and not covers(row, str(value.get("node") or "")):
                    other = next((r for r in nodes if covers(r, str(value.get("node") or ""))), None)
                    if other is not None:
                        raise _refuse("journal_write_node_outside_home",
                                      f"That journal doesn't hold this node; {other['path']} does.",
                                      root=named, covering_root=str(other["path"]))
                return writable(row)
        raise _refuse("journal_write_root_unknown", "The project declares no journal at that path.")
    # the journals node whose home holds the entry's node, the most specific first; else the first (compose refuses)
    node = str(value.get("node") or "")
    covering = sorted((r for r in nodes if covers(r, node)), key=lambda r: len(_home(PurePosixPath(str(r["path"])))),
                      reverse=True)
    return covering[0] if covering else (nodes[0] if nodes else declared[0])


def entry_folder(root: Mapping[str, Any]) -> bool:
    """Whether a root is a PM Center journals node (``<project>/data/journals/...``): entries sit flat in it."""

    parts = PurePosixPath(str(root.get("path") or "")).parts
    return any(parts[i] == "data" and parts[i + 1] == "journals" for i in range(len(parts) - 1))


def _inside(base: Path, relative: str | PurePosixPath) -> Path:
    """``base / relative``, refused when a link inside the journal would take it outside ``base`` (claude-test's
    review of #1318)."""

    target = base / Path(*PurePosixPath(str(relative)).parts)
    if not target.resolve().is_relative_to(base.resolve()):
        raise _refuse("journal_write_path_invalid", "That path leads outside the journal.")
    return target


def compose(root: Mapping[str, Any], base: Path, value: Mapping[str, Any], *, project_ref: str,
            now: datetime) -> jw.Written:
    """The file to write, relative to ``base`` (the repository or machine folder holding the root)."""

    root_path = PurePosixPath(str(root["path"]))
    author = str(value.get("author") or "")
    if str(value.get("mode") or "") == "edit":
        rel = jw.safe_relative(str(value.get("path") or ""))
        try:
            current = _inside(base, rel).read_bytes()
        except FileNotFoundError:
            raise _refuse("journal_write_entry_missing", "That entry is not in the journal now; search again.") \
                from None
        written = jw.apply_edits(current, version=str(value.get("version") or ""),
                                 edits=list(value.get("edits") or []), now=now)
        return jw.Written(path=str(rel), data=written.data, version=written.version)
    feature = str(value.get("feature") or value.get("topic") or "").strip()
    if not feature:
        raise _refuse("journal_write_feature_missing",
                      "Name the feature whose running entry this starts (--feature, a short slug such as agent-terminal).")
    entry = jw.new_entry(title=str(value.get("title") or ""), node=str(value.get("node") or ""),
                         text=str(value.get("text") or ""), summary=str(value.get("summary") or ""),
                         topic=feature, project_ref=project_ref, author=author, now=now,
                         keywords=list(value.get("keywords") or []), see_also=list(value.get("see_also") or []))
    if entry_folder(root) and not covers(root, str(value.get("node") or "")):
        home = "/".join(_home(root_path)) or "whole"
        raise _refuse("journal_write_node_outside_home",
                      f"This journal holds the {home} part of the product tree; {'/'.join(_tree(str(value.get('node') or ''))) or 'that node'} "
                      "isn't in it.", root=str(root_path), node=str(value.get("node") or ""))
    if entry_folder(root):
        # A journals node's folders are the product tree's nodes, never months: the folder of the node the entry names
        # (the home itself unless the node is deeper), one running entry per feature per month, <feature>-<YYYY-MM>.md
        # (the worker procedure's journaling page, on the operator's rulings of 1 Dec 2026; the keeper, 8 Dec).
        relative = root_path / node_folder(root_path, str(value.get("node") or "")) / \
            f"{jw.slug(feature, limit=60)}-{now.astimezone(timezone.utc).strftime('%Y-%m')}.md"
    else:
        relative = root_path / entry.path
    if _inside(base, relative).exists():
        # First look for this month's entry: when it exists, records are added to it, never a second file.
        raise _refuse("journal_write_entry_exists",
                      f"This month's entry for the feature exists: read it with journal-read {relative}, then add "
                      f"your records with --path {relative} --version <from journal-read> --edits <file>.",
                      path=str(relative))
    return jw.Written(path=str(relative), data=entry.data, version=entry.version, entry_ref=entry.entry_ref)


def _home(root_path: PurePosixPath) -> tuple[str, ...]:
    parts = root_path.parts
    return next((parts[i + 2:] for i in range(len(parts) - 1) if parts[i] == "data" and parts[i + 1] == "journals"), ())


def _tree(node: str) -> tuple[str, ...]:
    return PurePosixPath(str(node or "").split("product-tree/", 1)[-1]).parts if "product-tree/" in str(node) else ()


def covers(root: Mapping[str, Any], node: str) -> bool:
    """Whether a journals node's home holds ``node``: the node is the home's tree or below it."""

    home, tree = _home(PurePosixPath(str(root.get("path") or ""))), _tree(node)
    return bool(tree) and tuple(tree[:len(home)]) == tuple(home)


def node_folder(root_path: PurePosixPath, node: str) -> PurePosixPath:
    """The folder under a journals node's home for ``node``: the part of the node's tree path below the home's own
    (``data/journals/project-board`` with node ``.../product-tree/project-board/agents`` is ``agents``), or the home
    itself for the home's own node. A root at data/journals itself has no home below it, so the node's whole tree path
    is its folder (Quickstart's declared root; claude-test's review of #1325). A node outside the home is refused by
    :func:`compose`, never filed in the home (the keeper, 8 Dec 2026)."""

    home, tree = _home(root_path), _tree(node)
    if tuple(tree[:len(home)]) == tuple(home) and len(tree) > len(home):
        return PurePosixPath(*tree[len(home):])
    return PurePosixPath(".")


def _project_of(base: Path, relative: str) -> Path | None:
    """The PM Center project holding ``relative`` (a folder with data/project.yaml and data/index/), else None."""

    folder = (base / relative).parent
    while True:
        if (folder / "data" / "project.yaml").is_file() and (folder / "data" / "index").is_dir():
            return folder
        if folder == base or base not in folder.parents:
            return None
        folder = folder.parent


async def _index(base: Path, relative: str, *, program: str, package_root: str) -> str:
    """Bring the index of the project holding the file current in ``base``; returns the index folder to stage, or
    "" when the file is in no PM Center project."""

    project = _project_of(base, relative)
    if project is None:
        return ""
    if not program or not package_root:
        raise _refuse("journal_write_index_unavailable",
                      "This machine can't build PM Center's index for the entry; it needs a pb update.")

    def run() -> subprocess.CompletedProcess:
        return subprocess.run([program, "index-update", "--package", package_root, "--project-root", str(project)],
                              capture_output=True, text=True, timeout=INDEX_TIMEOUT_SECONDS, check=False)

    try:
        done = await asyncio.to_thread(run)
    except (OSError, subprocess.SubprocessError) as exc:
        raise _refuse("journal_write_index_failed", "PM Center's index could not be built for the entry.",
                      error=type(exc).__name__) from None
    if done.returncode != 0:
        raise _refuse("journal_write_index_failed", "PM Center's index could not be built for the entry.")
    return str((project / "data" / "index").relative_to(base))


async def _git_result(args: list[str], *, cwd: Path, token: str = "", askpass: Path | None = None
                      ) -> tuple[int, str]:
    """(returncode, stderr) of one git call with the same guarded environment as the console's fetch."""

    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GIT_") and key not in ("GH_TOKEN", "GITHUB_TOKEN")}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_SSH_COMMAND": "false",
                "GIT_ALLOW_PROTOCOL": relay_core_view.GIT_ALLOWED_PROTOCOLS})
    if token and askpass is not None:
        env.update({"GIT_ASKPASS": str(askpass), relay_core_view.TOKEN_ENV: token})
    process = await asyncio.create_subprocess_exec(
        "git", "-c", "credential.helper=", "-c", "core.askPass=", "-c", "core.hooksPath=/dev/null", *args,
        cwd=str(cwd), env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _out, err = await asyncio.wait_for(process.communicate(), relay_core_view.GIT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return 124, "timeout"
    return int(process.returncode or 0), (err or b"").decode("utf-8", errors="replace")[-2000:]


def _open_pull_request(repository: str, key: str, *, head: str, base: str, title: str, body: str) -> str:
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repository}/pulls", method="POST",
        data=json.dumps({"title": title, "head": head, "base": base, "body": body}).encode("utf-8"),
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {key}",
                 "User-Agent": "project-board-resident", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed https host
        answer = json.loads(response.read(65_536).decode("utf-8"))
    return str(answer.get("html_url") or "") if isinstance(answer, Mapping) else ""


def _about(value: Mapping[str, Any], written: jw.Written | None = None) -> dict[str, str]:
    """What the keeper's hand-off names besides the place: the write's kind, node, title and author.

    An edit names no title or node of its own, so they come from the entry's front matter (the keeper's note on
    W1218: an edit's placement request named no title)."""

    front: Mapping[str, Any] = {}
    if written is not None and not (value.get("title") and value.get("node")):
        with contextlib.suppress(Exception):
            text = written.data.decode("utf-8")
            if text.startswith("---\n"):
                loaded = yaml.safe_load(text[4:].split("\n---", 1)[0])
                front = loaded if isinstance(loaded, Mapping) else {}
    tree = front.get("product_tree")
    node = str(value.get("node") or (tree[0] if isinstance(tree, list) and tree else "") or "")
    return {"mode": str(value.get("mode") or "new"), "node": node,
            "title": str(value.get("title") or front.get("title") or ""), "author": str(value.get("author") or ""),
            "author_worker": str(value.get("author_worker") or "")}


def _message(written: jw.Written, value: Mapping[str, Any], request_id: str = "") -> str:
    title = str(value.get("title") or "") or PurePosixPath(written.path).stem
    verb = "Journal edit" if str(value.get("mode") or "") == "edit" else "Journal"
    lines = [f"{verb}: {title[:120]}", "",
             "Written through PM Center by the project's serving machine (W1218)."]
    if request_id:
        # A repeat of a slow write can be recognised by its request (claude-test's review of #1318).
        lines += ["", f"PM-Center-Request: {request_id}"]
    author, worker = str(value.get("author") or ""), str(value.get("author_worker") or "")
    if author and worker:
        lines += ["", f"Co-Authored-By: {author} <{worker}>"]
    return "\n".join(lines) + "\n"


async def _repository_package(clone: Path, commit: str, root: Mapping[str, Any]) -> str:
    """The PM Center package the journal's own repository holds at ``commit``, for the project the root is in: the
    folder above the built-ins folder that project links, when it is a package (``knowledge/schema`` in it). "" when
    there is none.

    The keeper, 8 Dec 2026 (8c44989e0 stopped the PM Center wheel gate): the committed index is built with the
    clone's own package at that commit, as the commit hook and the gate do (``--package src/project-mgmt@1-0``),
    never with this machine's installed release, whose built-ins digest can differ."""

    builtins = await _linked_builtins(clone, commit, root)
    if not builtins:
        return ""
    package = str(PurePosixPath(builtins).parent)
    try:
        await relay_core_view._git(["cat-file", "-e", f"{commit}:{package}/knowledge/schema"], cwd=clone)
    except Exception:  # noqa: BLE001 - not a package folder
        return ""
    return package


async def _linked_builtins(clone: Path, commit: str, root: Mapping[str, Any]) -> str:
    """The built-ins folder the root's project links in the same repository, at ``commit``; "" when none."""

    project = await _project_folder(clone, commit, root)
    if not project:
        return ""
    with contextlib.suppress(Exception):
        raw = await relay_core_view._git(["show", f"{commit}:{project}/data/project.yaml"], cwd=clone)
        loaded = yaml.safe_load(raw.decode("utf-8")) or {}
        builtins = loaded.get("builtins") if isinstance(loaded, Mapping) else None
        if isinstance(builtins, Mapping):
            label = str(builtins.get("repository") or "")
            place = str(builtins.get("path") or "").strip("/")
            if place and ".." not in PurePosixPath(place).parts and label in ("", str(root.get("repository") or "")):
                return place
    return ""


async def _project_folder(clone: Path, commit: str, root: Mapping[str, Any]) -> str:
    """The PM Center project folder (with data/project.yaml) holding the root, at ``commit``; "" when none."""

    root_path = PurePosixPath(str(root.get("path") or ""))
    for folder in [root_path, *root_path.parents]:
        if str(folder) in ("", "."):
            continue
        try:
            await relay_core_view._git(["cat-file", "-e", f"{commit}:{folder}/data/project.yaml"], cwd=clone)
        except Exception:  # noqa: BLE001 - not this folder
            continue
        return str(folder)
    return ""


async def _sparse_paths(clone: Path, commit: str, root: Mapping[str, Any]) -> list[str]:
    """The folders a write needs checked out (the coordinator's timing ask, 8 Dec 2026: a full worktree of the
    applications repository is 12,613 files, 2.9 s; these are about 580, 0.5 s): the PM Center project holding the
    journal root, and the built-ins folder its settings link in the same repository (index-update reads it; without it
    the index is refused, builtins_origin_unavailable). A root outside any project is checked out by itself."""

    root_path = PurePosixPath(str(root.get("path") or ""))
    folder = await _project_folder(clone, commit, root)
    if folder:
        paths = [f"/{folder}/"]
        builtins = await _linked_builtins(clone, commit, root)
        package = await _repository_package(clone, commit, root)
        if package:
            # the package itself, for index-update's --package (its test data aside)
            paths += [f"/{package}/", f"!/{package}/testdata/"]
        elif builtins:
            paths.append(f"/{builtins}/")
        else:
            with contextlib.suppress(Exception):
                raw = await relay_core_view._git(["show", f"{commit}:{folder}/data/project.yaml"], cwd=clone)
                if b"builtins:" in raw:
                    # index-update will refuse (builtins_origin_unavailable); the log says why (claude-test's review)
                    LOGGER.warning("Problem Board journal write outcome=sparse code=journal_write_builtins_elsewhere "
                                   "project=%s", folder)
        return paths
    LOGGER.info("Problem Board journal write outcome=sparse code=journal_write_root_outside_project root=%s", root_path)
    return [f"/{root_path}/"] if str(root_path) not in ("", ".") else []


async def _checkout(clone: Path, work: Path, commit: str, root: Mapping[str, Any]) -> None:
    """A worktree of ``commit`` with only the folders the write needs (:func:`_sparse_paths`); all of it when they
    can't be named."""

    paths = await _sparse_paths(clone, commit, root)
    if not paths:
        await relay_core_view._git(["worktree", "add", "--detach", "--quiet", str(work), commit], cwd=clone,
                                   output=False)
        return
    await relay_core_view._git(["worktree", "add", "--detach", "--quiet", "--no-checkout", str(work), commit],
                               cwd=clone, output=False)
    # The worktree's own sparse file, and sparse mode for this checkout only: `git sparse-checkout set` would switch
    # on extensions.worktreeConfig in the clone's shared config, for good (claude-test's review of #1330). The index's
    # skip-worktree bits then keep the rest of the tree in the commit.
    git_dir = Path((await relay_core_view._git(["rev-parse", "--absolute-git-dir"], cwd=work)).decode().strip())
    (git_dir / "info").mkdir(parents=True, exist_ok=True)
    (git_dir / "info" / "sparse-checkout").write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")
    await relay_core_view._git(["-c", "core.sparseCheckout=true", "-c", "core.sparseCheckoutCone=false", "checkout",
                                "--quiet", "--detach", commit], cwd=work, output=False)


class _Steps:
    """Milliseconds per step of one write, for its log line (reads log theirs; writes logged steps=-)."""

    def __init__(self) -> None:
        self._at, self.parts = time.monotonic(), []

    def mark(self, name: str) -> None:
        now = time.monotonic()
        self.parts.append(f"{name}:{int((now - self._at) * 1000)}")
        self._at = now

    def __str__(self) -> str:
        return ",".join(self.parts) or "-"


async def write_in_repository(*, clone: Path, repository: str, root: Mapping[str, Any], value: Mapping[str, Any],
                              state_root: Path, project_id: str, project_ref: str, request_id: str,
                              token: Callable[[], Awaitable[str]] | None, program: str = "", package_root: str = "",
                              now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                              open_pull_request: Callable[..., str] = _open_pull_request) -> dict[str, Any]:
    """Apply the write to the newest default branch, commit with its index, and push (or open a pull request)."""

    steps = _Steps()
    async with _lock(str(clone.resolve())):
        steps.mark("lock")
        secret = await token() if token is not None else ""
        askpass = relay_core_view._askpass(state_root) if secret else None
        steps.mark("token")
        work = state_root / "journal-writes" / request_id
        for attempt in range(1, PUSH_ATTEMPTS + 1):
            commit, branch = await relay_core_view._fetch_newest(
                clone=clone, core_path="", state_root=state_root, project_id=project_id, token=token,
                expected_repository=repository)
            effective = (await relay_core_view._git(["remote", "get-url", "origin"], cwd=clone)).decode().strip()
            steps.mark("fetch")
            shutil.rmtree(work, ignore_errors=True)
            work.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            await _checkout(clone, work, commit, root)
            steps.mark("worktree")
            try:
                written = await asyncio.to_thread(compose, root, work, value, project_ref=project_ref, now=now())
                target = _inside(work, written.path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(written.data)
                steps.mark("compose")
                own = await _repository_package(clone, commit, root)
                if own:
                    LOGGER.info("Problem Board journal write outcome=package code=- project=%s request=%s package=%s",
                                project_ref, request_id, own)
                index = await _index(work, written.path, program=program,
                                     package_root=str(work / own) if own else package_root)
                steps.mark("index")
                await relay_core_view._git(["add", "--", written.path, *([index] if index else [])], cwd=work,
                                           output=False)
                await _commit(work, _message(written, value, request_id))
                steps.mark("commit")
                code, err = await _git_result(["push", "--quiet", effective, f"HEAD:refs/heads/{branch}"],
                                              cwd=work, token=secret, askpass=askpass)
                steps.mark("push")
                if code == 0:
                    pushed = (await relay_core_view._git(["rev-parse", "HEAD"], cwd=work)).decode().strip()
                    LOGGER.info("Problem Board journal write outcome=pushed code=- project=%s request=%s commit=%s "
                                "steps=%s", project_ref, request_id, pushed[:12], steps)
                    return {"outcome": "pushed", "path": written.path, "repository": str(root.get("repository")),
                            "version": written.version, "commit": pushed, "branch": branch,
                            "entry_ref": written.entry_ref, **_about(value, written)}
                if _PROTECTED.search(err):
                    return await _pull_request(work, effective, written, value, repository=repository,
                                               base=branch, secret=secret, askpass=askpass, project_ref=project_ref,
                                               request_id=request_id, root=root, now=now(),
                                               open_pull_request=open_pull_request)
                if _BEHIND.search(err) and attempt < PUSH_ATTEMPTS:
                    LOGGER.info("Problem Board journal write outcome=retry code=journal_write_push_behind project=%s "
                                "request=%s", project_ref, request_id)
                    continue
                LOGGER.warning("Problem Board journal write outcome=failed code=journal_write_push_failed project=%s "
                               "request=%s steps=%s", project_ref, request_id, steps)
                raise _refuse("journal_write_push_failed", "The journal's repository did not take the entry; try again.")
            finally:
                with contextlib.suppress(Exception):
                    await relay_core_view._git(["worktree", "remove", "--force", str(work)], cwd=clone, output=False)
                shutil.rmtree(work, ignore_errors=True)
    raise _refuse("journal_write_push_failed", "The journal's repository did not take the entry; try again.")


async def _commit(work: Path, message: str) -> None:
    process = await asyncio.create_subprocess_exec(
        "git", "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-F", "-", cwd=str(work),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _out, err = await asyncio.wait_for(process.communicate(message.encode("utf-8")), relay_core_view.GIT_TIMEOUT_SECONDS)
    if process.returncode != 0:
        identity = b"identity" in (err or b"").lower() or b"user.email" in (err or b"")
        raise _refuse("journal_write_identity_unknown" if identity else "journal_write_commit_failed",
                      "This machine has no commit identity for the journal's repository yet; try again in a minute."
                      if identity else "The entry could not be committed on this machine.")


async def _pull_request(work: Path, effective: str, written: jw.Written, value: Mapping[str, Any], *,
                        repository: str, base: str, secret: str, askpass: Path | None, project_ref: str,
                        request_id: str, root: Mapping[str, Any], now: datetime,
                        open_pull_request: Callable[..., str]) -> dict[str, Any]:
    head = f"journal/{now.strftime('%Y%m%d')}-{jw.slug(PurePosixPath(written.path).stem, limit=40)}-{request_id[3:11]}"
    code, _err = await _git_result(["push", "--quiet", effective, f"HEAD:refs/heads/{head}"], cwd=work,
                                   token=secret, askpass=askpass)
    if code != 0:
        raise _refuse("journal_write_push_failed", "The journal's repository did not take the entry; try again.")
    title = _message(written, value).splitlines()[0]
    try:
        url = await asyncio.to_thread(open_pull_request, repository, secret, head=head, base=base, title=title,
                                      body="Written through PM Center by the project's serving machine (W1218). "
                                           "The default branch refused a direct push; the keeper merges this.")
    except Exception as exc:  # noqa: BLE001 - the branch is pushed; the keeper can open it by hand
        LOGGER.warning("Problem Board journal write outcome=failed code=journal_write_pr_failed project=%s request=%s "
                       "error=%s", project_ref, request_id, type(exc).__name__)
        url = ""
    LOGGER.warning("Problem Board journal write outcome=pr_opened code=journal_write_push_protected project=%s "
                   "request=%s branch=%s", project_ref, request_id, head)
    return {"outcome": "pr_opened", "path": written.path, "repository": str(root.get("repository")),
            "version": written.version, "branch": head, "pr_url": url, "entry_ref": written.entry_ref,
            **_about(value, written)}


async def write_on_machine(*, folder: Path, root: Mapping[str, Any], value: Mapping[str, Any], project_ref: str,
                           request_id: str, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
                           ) -> dict[str, Any]:
    """A root kept on this machine (``host`` in the root): the file is written in place, atomically, under a lock.
    ``folder`` is the folder the root's path is relative to."""

    async with _lock(str(folder.resolve())):
        written = await asyncio.to_thread(compose, root, folder, value, project_ref=project_ref, now=now())
        target = _inside(folder, written.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{target.name}.{os.getpid()}.part")
        partial.write_bytes(written.data)
        os.replace(partial, target)
    LOGGER.info("Problem Board journal write outcome=written code=- project=%s request=%s", project_ref, request_id)
    return {"outcome": "written", "path": written.path, "host": str(root.get("host") or ""),
            "version": written.version, "entry_ref": written.entry_ref, **_about(value, written)}


def entry_version_at(repositories: Mapping[str, str], pins: Mapping[str, Any], answer: Mapping[str, Any]) -> str:
    """The version (sha256 of the bytes) of the entry a ``journal_read`` answered, at the commit it was read at, so
    the agent can edit it; "" when it can't be read here."""

    content = answer.get("structuredContent") if isinstance(answer.get("structuredContent"), Mapping) else {}
    label, path = str(content.get("repository") or ""), str(content.get("path") or "")
    clone = repositories.get(label) if label else None
    # The Core's own repository is pinned under "core"; a linked one under its label.
    pin = next((p for p in pins.values() if isinstance(p, Mapping) and str(p.get("repository") or "") == label), None)
    if not clone or not path or not pin:
        return ""
    try:
        data = subprocess.run(["git", "show", f"{pin['commit']}:{path}"], cwd=clone, capture_output=True,
                              timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return jw.entry_version(data.stdout) if data.returncode == 0 else ""


__all__ = ["JOURNAL_WRITE_TOOL", "WRITE_INPUT_MAX_BYTES", "compose", "entry_version_at", "pick_root",
           "write_in_repository", "write_on_machine"]
