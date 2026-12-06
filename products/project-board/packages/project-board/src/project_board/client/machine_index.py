"""The index step for places a project keeps on this machine (W1165 4b).

A project can keep its knowledge (its content place, ``host:``) and PM Center's guide (its built-in origin) in folders
on the serving machine. A git working tree gets its index from the package's commit hook, as any repository does; a
plain folder has no commit, so nothing would index it. The resident's background pass runs this step for each such
place before it warms, and a person's read never runs it.

- **A plain folder:** ``index-check`` first, then ``index-update`` only when the check reads the index stale. The
  program holds the folder's own index lock for each, so an agent indexing the same folder waits rather than
  interleaving.
- **A git working tree:** ``index-check`` only. Its index comes with its commits; a stale one is logged and left for
  its writer, never rewritten here.
- **With the serving machine's own index folder** (``index_out``, W1165; a package that names ``index_out``): the
  content folder, plain or a git working tree, is only read. ``index-check --index-out`` against the current
  generation, then ``index-update --index-out`` only when it reads stale: a new complete generation in the resident's
  own folder, built progressively and named current in one step. Nothing is written into the person's folder.

Every outcome is logged with its code and the place's kind, never its path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

LOGGER = logging.getLogger("project_board.relay.resident")

# The program waits up to two minutes for a folder's lock (indexLockWait); the step allows that plus the work.
INDEX_TIMEOUT_SECONDS = 300.0
STALE_CODE = "core_index_stale"
# with the serving machine's own index folder, a folder with no generation yet is built too: a brand-new project folder
# has no index at all, and its first build is this step's to make (W1165; spark1's walk, 6 Dec: every read answered
# core_index_missing because only a stale index was built)
MISSING_CODE = "core_index_missing"


@dataclass(frozen=True)
class MachinePlace:
    """One place to index: its kind (``content`` or ``builtins``) and its folder on this machine.

    ``content`` is a project folder (its knowledge in ``data/``); ``builtins`` is a built-in origin's data folder.
    """

    kind: str
    folder: Path
    # the serving machine's own folder for this place's index generations (W1165); None: the place's own index/
    index_out: Path | None = None


def is_git_tree(folder: Path) -> bool:
    """Whether the folder lies inside a git working tree."""

    try:
        answer = subprocess.run(["git", "-C", str(folder), "rev-parse", "--is-inside-work-tree"], capture_output=True,
                                text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return answer.returncode == 0 and answer.stdout.strip() == "true"


def _arguments(program: str, package_root: str, operation: str, place: MachinePlace,
               hash_cache: Path | None, host: str = "") -> list[str]:
    args = [program, operation, "--package", package_root]
    if place.kind == "builtins":
        return [*args, "--builtins", "--origin", str(place.folder)]
    args += ["--project-root", str(place.folder)]
    if place.index_out is not None:
        args += ["--index-out", str(place.index_out)]
    if hash_cache is not None and operation == "index-check":
        args += ["--hash-cache", str(hash_cache)]
    if host and operation == "index-update":
        # W1162: the writer checks the project's links into a guide kept on a machine only on that machine, so this
        # machine names itself; a guide kept on another machine is then refused, never read at a matching path here
        args += ["--host", host]
    return args


def _answer(process: subprocess.CompletedProcess) -> dict[str, Any]:
    lines = (process.stdout or "").strip().splitlines()
    try:
        found = json.loads(lines[-1]) if lines else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


Run = Callable[..., subprocess.CompletedProcess]


def index_place(place: MachinePlace, *, program: str, package_root: str, hash_cache: Path | None = None,
                project_ref: str = "", host: str = "", run: Run = subprocess.run) -> str:
    """Bring one machine place's index current, as this module describes; return the outcome's code.

    The codes: ``current`` (nothing to do), ``updated`` (a plain folder reindexed), ``stale_in_git`` (a git working
    tree whose index its writer has not committed yet), or the program's refusal code.
    """

    # with its own index folder the serving machine builds a git working tree's index too: it writes only there
    write = place.index_out is not None or not is_git_tree(place.folder)

    def call(operation: str) -> tuple[int, dict[str, Any]]:
        process = run(_arguments(program, package_root, operation, place, hash_cache, host), capture_output=True,
                      text=True, timeout=INDEX_TIMEOUT_SECONDS, check=False)
        return process.returncode, _answer(process)

    try:
        status, found = call("index-check")
        if status == 0 and found.get("state") == "current":
            code = "current"
        elif str(found.get("code") or "") not in ({STALE_CODE, MISSING_CODE} if place.index_out is not None else {STALE_CODE}):
            code = str(found.get("code") or "index_check_failed")
        elif not write:
            code = "stale_in_git"
        else:
            status, found = call("index-update")
            code = "updated" if status == 0 else str(found.get("code") or "index_update_failed")
    except subprocess.TimeoutExpired:
        code = "index_timeout"
    except (OSError, subprocess.SubprocessError) as exc:
        code = "index_program_failed"
        LOGGER.warning("Problem Board resident outcome=failed code=%s step=index project=%s place=%s error=%s", code,
                       project_ref or "-", place.kind, type(exc).__name__)
        return code
    if code in {"current", "updated"}:
        LOGGER.info("Problem Board resident outcome=%s code=- step=index project=%s place=%s folder=%s", code,
                    project_ref or "-", place.kind, "own" if place.index_out is not None else "plain" if write else "git")
    else:
        LOGGER.warning("Problem Board resident outcome=refused code=%s step=index project=%s place=%s folder=%s", code,
                       project_ref or "-", place.kind, "plain" if write else "git")
    return code


async def index_places(places: list[MachinePlace], *, program: str, package_root: str, cache_root: Path | None = None,
                       project_ref: str = "", host: str = "", run: Run = subprocess.run) -> dict[str, str]:
    """Run :func:`index_place` for each place in turn, off the event loop; each place's code by its kind."""

    codes: dict[str, str] = {}
    for place in places:
        cache = cache_root / f"{place.kind}-hashes.json" if cache_root is not None else None
        codes[place.kind] = await asyncio.to_thread(index_place, place, program=program, package_root=package_root,
                                                    hash_cache=cache, project_ref=project_ref, host=host, run=run)
    return codes
