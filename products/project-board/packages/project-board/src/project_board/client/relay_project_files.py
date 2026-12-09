"""The project's files, viewed and edited on the board, served by the project's PM Center serving machine.

The operator, 9 Dec 2026, on the coordinator's proposal that the project files' view and edit become ordinary PM Center
reads and writes served by the chosen serving machine, with the edit logic run by that machine's relay and no agent
involved: "this makes sense. lets do that"; and "this is another resources of pm service wich we either way have
(machine serving pm center data)". So there is no second serving path: a person's page asks
``project.core.view.request`` with one of the two tools below, the board checks the file is on the project's list and
passes it to the serving machine's resident, and the resident answers with ``project.core.view.publish`` or ``fail``.

- **Read** (:data:`FILE_READ_TOOL`): the file at the default branch's newest commit of the resident's own clone, with
  its version (the git blob id). The version is what an edit is checked against; a person never sees it.
- **Write** (:data:`FILE_WRITE_TOOL`): the edit is applied to the newest default branch in a fresh worktree of the
  resident's clone. When the file there is no longer the version the editor opened, nothing is written and the answer
  is ``changed`` with the newer content and its version, so the page shows it and the person reapplies; nothing is
  merged. Otherwise the commit names the person who asked (the board puts their name in the input, never the page),
  with PM Center's index in the same commit when the file is in a PM Center project, and is pushed per the
  repository's ``file_edits`` policy: ``direct`` onto the default branch (a protected branch falls back to a pull
  request), or ``pull_request``. A push behind a newer commit is retried once, and the version is checked again
  against that commit.

Logs carry codes, ids and sizes only, never the content.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Awaitable, Callable, Mapping

from ..contract.errors import DomainError
from . import relay_core_view
from . import relay_journal_write as jwrite

LOGGER = logging.getLogger("project_board.relay.project_files")

FILE_READ_TOOL = "project_file_read"
FILE_WRITE_TOOL = "project_file_write"
FILE_TOOLS = frozenset({FILE_READ_TOOL, FILE_WRITE_TOOL})
# What a view carries, as the board's answer cap allows (1 MiB, with room for the envelope).
FILE_READ_MAX_BYTES = 512 * 1024
# What one edit carries (the editor's own cap, as before).
FILE_WRITE_MAX_BYTES = 60 * 1024
WRITE_INPUT_MAX_BYTES = 200_000
FILE_EDIT_POLICIES = ("direct", "pull_request")
_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_VERSION = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})?$")


def _refuse(code: str, reason: str, **details: Any) -> DomainError:
    return DomainError(code, reason, status=409, details=details)


def clean_path(value: Any) -> str:
    """A path inside its repository, as the project's list names it; refused when it leaves the repository."""

    given = str(value or "").strip().replace("\\", "/")
    raw = given.rstrip("/")
    path = PurePosixPath(raw)
    if not raw or given.startswith("/") or any(part in ("", ".", "..") for part in path.parts) or raw.startswith(".git/"):
        raise _refuse("project_file_path_invalid", "That file is not a path inside the project's repository.")
    return str(path)


def clean_alias(value: Any) -> str:
    alias = str(value or "").strip()
    if not _ALIAS.fullmatch(alias):
        raise _refuse("project_file_repository_unknown", "That file names no repository of the project.")
    return alias


async def _blob(clone: Path, commit: str, path: str) -> tuple[str, bytes | None]:
    """(version, bytes) of ``path`` at ``commit``; ("", None) when the commit has no such file."""

    try:
        version = (await relay_core_view._git(["rev-parse", "--verify", "--quiet", f"{commit}:{path}"],
                                              cwd=clone)).decode().strip()
    except Exception:  # noqa: BLE001 - no such file at that commit
        return "", None
    if not version:
        return "", None
    kind = (await relay_core_view._git(["cat-file", "-t", version], cwd=clone)).decode().strip()
    if kind != "blob":
        raise _refuse("project_file_path_invalid", "That path is a folder, not a file.")
    return version, await relay_core_view._git(["cat-file", "blob", version], cwd=clone)


def _text(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _refuse("project_file_not_text", "That file is not text, so it can't be shown here.") from None


async def read_file(*, clone: Path, repository: str, path: str, state_root: Path, project_id: str,
                    token: Callable[[], Awaitable[str]] | None) -> dict[str, Any]:
    """The file at the default branch's newest commit (fetched at most once per window, as console reads are)."""

    commit, _branch = await relay_core_view._fetch_newest_for_reads(
        clone=clone, core_path="", state_root=state_root, project_id=project_id, token=token,
        expected_repository=repository)
    version, data = await _blob(clone, commit, path)
    if data is None:
        raise _refuse("project_file_missing", "That file isn't in the project's repository yet.")
    if len(data) > FILE_READ_MAX_BYTES:
        raise _refuse("project_file_too_large", "That file is too large to show here.", size=len(data))
    return {"content": _text(data), "version": version, "commit": commit}


def commit_message(path: str, requested_by: str, request_id: str) -> str:
    lines = [f"Project file {PurePosixPath(path).name}: edited on the board", "",
             f"Edited in the Project dialog by {requested_by or 'a project member'}, written by the project's PM "
             "Center serving machine."]
    if request_id:
        lines += ["", f"PM-Center-Request: {request_id}"]
    return "\n".join(lines) + "\n"


async def write_file(*, clone: Path, repository: str, path: str, base_version: str, content: str, policy: str,
                     requested_by: str, state_root: Path, project_id: str, project_ref: str, request_id: str,
                     token: Callable[[], Awaitable[str]] | None, program: str = "", package_root: str = "",
                     now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                     open_pull_request: Callable[..., str] = jwrite._open_pull_request) -> dict[str, Any]:
    """Apply one edit to the newest default branch; ``changed`` (with the newer file) when it moved since opened."""

    if not _VERSION.fullmatch(base_version or ""):
        raise _refuse("project_file_version_invalid", "The edit names no version of the file it was opened at.")
    data = content.encode("utf-8")
    if len(data) > FILE_WRITE_MAX_BYTES:
        raise _refuse("project_file_too_large", "An edit here carries at most 60 KB.", size=len(data))
    policy = policy if policy in FILE_EDIT_POLICIES else "pull_request"
    folder = str(PurePosixPath(path).parent)
    root = {"path": "" if folder == "." else folder}
    steps = jwrite._Steps()
    async with jwrite._lock(str(clone.resolve())):
        secret = await token() if token is not None else ""
        askpass = relay_core_view._askpass(state_root) if secret else None
        work = state_root / "file-edits" / request_id
        for attempt in range(1, jwrite.PUSH_ATTEMPTS + 1):
            commit, branch = await relay_core_view._fetch_newest(
                clone=clone, core_path="", state_root=state_root, project_id=project_id, token=token,
                expected_repository=repository)
            steps.mark("fetch")
            current, current_data = await _blob(clone, commit, path)
            if current != base_version:
                LOGGER.info("Problem Board file edit outcome=changed code=project_file_changed project=%s request=%s "
                            "commit=%s", project_ref, request_id, commit[:12])
                return {"outcome": "changed", "content": _text(current_data) if current_data is not None else "",
                        "version": current, "commit": commit}
            if current_data == data:
                return {"outcome": "unchanged", "version": current, "commit": commit}
            effective = (await relay_core_view._git(["remote", "get-url", "origin"], cwd=clone)).decode().strip()
            shutil.rmtree(work, ignore_errors=True)
            work.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            await jwrite._checkout(clone, work, commit, root)
            steps.mark("worktree")
            try:
                target = jwrite._inside(work, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                own = await jwrite._repository_package(clone, commit, root)
                index = await jwrite._index(work, path, program=program,
                                            package_root=str(work / own) if own else package_root)
                steps.mark("index")
                await relay_core_view._git(["add", "--", path, *([index] if index else [])], cwd=work, output=False)
                await jwrite._commit(work, commit_message(path, requested_by, request_id))
                written = (await relay_core_view._git(["rev-parse", "HEAD"], cwd=work)).decode().strip()
                version = (await relay_core_view._git(["rev-parse", f"HEAD:{path}"], cwd=work)).decode().strip()
                steps.mark("commit")
                if policy == "pull_request":
                    return await _pull_request(work, effective, path, repository=repository, base=branch,
                                               secret=secret, askpass=askpass, project_ref=project_ref,
                                               request_id=request_id, requested_by=requested_by, commit=written,
                                               version=version, now=now(), open_pull_request=open_pull_request)
                code, err = await jwrite._git_result(["push", "--quiet", effective, f"HEAD:refs/heads/{branch}"],
                                                     cwd=work, token=secret, askpass=askpass)
                steps.mark("push")
                if code == 0:
                    LOGGER.info("Problem Board file edit outcome=pushed code=- project=%s request=%s commit=%s steps=%s",
                                project_ref, request_id, written[:12], steps)
                    return {"outcome": "committed", "version": version, "commit": written}
                if jwrite._PROTECTED.search(err):
                    return await _pull_request(work, effective, path, repository=repository, base=branch,
                                               secret=secret, askpass=askpass, project_ref=project_ref,
                                               request_id=request_id, requested_by=requested_by, commit=written,
                                               version=version, now=now(), open_pull_request=open_pull_request)
                if jwrite._BEHIND.search(err) and attempt < jwrite.PUSH_ATTEMPTS:
                    LOGGER.info("Problem Board file edit outcome=retry code=project_file_push_behind project=%s "
                                "request=%s", project_ref, request_id)
                    continue
                LOGGER.warning("Problem Board file edit outcome=failed code=project_file_push_failed project=%s "
                               "request=%s steps=%s", project_ref, request_id, steps)
                raise _refuse("project_file_push_failed", "The repository did not take the change; try again.")
            finally:
                with contextlib.suppress(Exception):
                    await relay_core_view._git(["worktree", "remove", "--force", str(work)], cwd=clone, output=False)
                shutil.rmtree(work, ignore_errors=True)
    raise _refuse("project_file_push_failed", "The repository did not take the change; try again.")


async def _pull_request(work: Path, effective: str, path: str, *, repository: str, base: str, secret: str,
                        askpass: Path | None, project_ref: str, request_id: str, requested_by: str, commit: str,
                        version: str, now: datetime, open_pull_request: Callable[..., str]) -> dict[str, Any]:
    head = f"file-edit/{now.strftime('%Y%m%d')}-{request_id[3:15] or 'edit'}"
    code, _err = await jwrite._git_result(["push", "--quiet", effective, f"HEAD:refs/heads/{head}"], cwd=work,
                                          token=secret, askpass=askpass)
    if code != 0:
        raise _refuse("project_file_push_failed", "The repository did not take the change; try again.")
    url = ""
    if repository and secret:
        try:
            url = await asyncio.to_thread(
                open_pull_request, repository, secret, head=head, base=base,
                title=commit_message(path, requested_by, "").splitlines()[0],
                body="Edited in the Project dialog and written by the project's PM Center serving machine. "
                     "Review and merge.")
        except Exception as exc:  # noqa: BLE001 - the branch is pushed; it can be opened by hand
            LOGGER.warning("Problem Board file edit outcome=failed code=project_file_pr_failed project=%s request=%s "
                           "error=%s", project_ref, request_id, type(exc).__name__)
    LOGGER.info("Problem Board file edit outcome=pr_opened code=- project=%s request=%s branch=%s", project_ref,
                request_id, head)
    return {"outcome": "pr_opened", "version": version, "commit": commit, "branch": head, "pr_url": url}


__all__ = ["FILE_EDIT_POLICIES", "FILE_READ_MAX_BYTES", "FILE_READ_TOOL", "FILE_TOOLS", "FILE_WRITE_MAX_BYTES",
           "FILE_WRITE_TOOL", "WRITE_INPUT_MAX_BYTES", "clean_alias", "clean_path", "read_file", "write_file"]
