"""Before a push, every PM Center project the pushed commits touch reads current (W1169).

The operator, 6 Dec 2026 about 01:20Z (verbatim on W1169): "GA constantl yfailed (something abot indexing. whats
that indexing is about there even?)". A change to a project's PM Center data must carry that project's updated
committed index, because the serving machine only reads the prebuilt index. The commit hook regenerates it, but only
on clones where it is installed; when an agent pushes without it, the repository's knowledge-index-check fails on
GitHub and mails the operator (about 14 times from 4 to 6 Dec). So ``pb worker push`` checks first, read-only, with
the program the commit hook uses, and refuses a push that would fail that check, naming the project and the fix.

The check uses the ``knowledge`` program of the pushed commit's own package, built from that tree's source when Go is
on the machine and kept per package tree, so a second push of the same package costs nothing. The installed
pm-center wheel's program is only the fallback: it lags the repository's package, and on 11 Dec 2026 it answered a
layout check it did not know yet instead of ``stale``, so two pushes with stale indexes went through and failed on
GitHub (W1169's week). An explicit ``PM_CENTER_KNOWLEDGE`` still wins. The pushed tree is read into a scratch folder
made a git repository, because the program resolves the utilities' records from the repository's root; in a bare
folder it refused every project with utilities, so those pushes went on unchecked as well.

Only the projects the pushed commits touch are checked (every project when the commits change the package itself);
a repository without a PM Center package costs two ``git ls-files`` calls. A project is refused when ``knowledge
index-check`` says its index is older than files in it (reason ``stale``), which is the failure the operator saw.
Any other answer (the program older or newer than the repository's package, the program missing, a tree that
cannot be read) is logged with its code and the push goes on: the repository's own check stays the guard, and a
client never blocks a push on a doubt of its own.
"""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Callable, Sequence

LOGGER = logging.getLogger(__name__)
HOOK_SUFFIX = "/knowledge/hooks/pre-commit"
CHECK_TIMEOUT_SECONDS = 120
BUILD_TIMEOUT_SECONDS = 300
PROGRAM_SOURCE = "./knowledge/backend/cmd/knowledge"


def _go() -> str:
    """The Go toolchain: ``go`` on PATH, else the standard install folder; "" when there is none."""

    found = shutil.which("go")
    if found:
        return found
    standard = Path("/usr/local/go/bin/go")
    return str(standard) if os.access(standard, os.X_OK) else ""


def _program_cache() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "pb" / "knowledge-programs"


def build_pushed_program(package_dir: Path, tree: str, *, cache: Path | None = None,
                         run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """The ``knowledge`` program of the pushed package (``package_dir``, its git tree ``tree``), built from its own
    source and kept under the cache by that tree; "" when Go is missing or the build fails, logged with its code."""

    if not tree or not (package_dir / "go.mod").is_file():
        return ""
    target = (cache or _program_cache()) / tree / "knowledge"
    if target.is_file() and os.access(target, os.X_OK):
        return str(target)
    go = _go()
    if not go:
        LOGGER.warning("pb push index check outcome=fallback code=work_push_index_program_installed step=build "
                       "reason=no_go")
        return ""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f"knowledge.partial.{os.getpid()}")
    env = {**os.environ, "CGO_ENABLED": "0", "GOFLAGS": "-mod=readonly"}
    try:
        built = run([go, "build", "-o", str(partial), PROGRAM_SOURCE], cwd=str(package_dir), env=env,
                    capture_output=True, text=True, timeout=BUILD_TIMEOUT_SECONDS, check=False)
    except (subprocess.SubprocessError, OSError) as exc:
        LOGGER.warning("pb push index check outcome=fallback code=work_push_index_program_installed step=build "
                       "tree=%s reason=%s", tree[:12], type(exc).__name__)
        partial.unlink(missing_ok=True)
        return ""
    if built.returncode != 0 or not partial.is_file():
        LOGGER.warning("pb push index check outcome=fallback code=work_push_index_program_installed step=build "
                       "tree=%s reason=exit_%s", tree[:12], built.returncode)
        partial.unlink(missing_ok=True)
        return ""
    os.replace(partial, target)
    LOGGER.info("pb push index check outcome=built code=- step=build tree=%s", tree[:12])
    return str(target)


def knowledge_program() -> str:
    """The program the commit hook uses: PM_CENTER_KNOWLEDGE if set, else the pm-center wheel's own, else
    ``knowledge`` on PATH; "" when there is none."""

    explicit = os.environ.get("PM_CENTER_KNOWLEDGE", "")
    if explicit and os.access(explicit, os.X_OK):
        return explicit
    try:
        import pm_center  # the pm-center wheel pb depends on

        candidate = Path(pm_center.root()) / "bin" / "knowledge"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    except Exception:  # noqa: BLE001 - no wheel, or one without the program: try PATH next
        pass
    return shutil.which("knowledge") or ""


def _sources(push_args: Sequence[str], remote: str) -> list[str]:
    """The local commits named by the push's refspecs (``src:dst``, ``src``, ``+src:dst``); HEAD when none is named.
    A delete (``:dst``) pushes nothing to check."""

    words = [arg for arg in push_args if not arg.startswith("-")]
    if words and words[0] == remote:
        words = words[1:]
    if not words:
        return ["HEAD"]
    sources = []
    for spec in words:
        src = spec.lstrip("+").split(":", 1)[0]
        if src:
            sources.append(src)
    return sources


def _touched_projects(git: Callable[..., str], sources: Sequence[str], remote: str) -> tuple[str, list[str]]:
    """The package folder and the projects whose PM Center data the pushed commits change."""

    hooks = [path for path in git("ls-files", "--", f"*{HOOK_SUFFIX}").splitlines() if path.endswith(HOOK_SUFFIX)]
    if not hooks:
        return "", []
    package = hooks[0][: -len(HOOK_SUFFIX)]
    projects = []
    for line in git("ls-files", "--", "*/data/project.yaml", "data/project.yaml").splitlines():
        root = line[: -len("data/project.yaml")].rstrip("/") or "."
        if root == package:
            continue
        prefix = "" if root == "." else root + "/"
        if git("ls-files", "--", f"{prefix}data/index/manifest.json"):
            projects.append(root)
    if not projects:
        return package, []
    changed: set[str] = set()
    for source in sources:
        changed.update(p for p in git("log", "--format=", "--name-only", source, "--not", f"--remotes={remote}").splitlines() if p)
    package_changed = any(p.startswith(package + "/") and "/data/index/" not in p for p in changed)
    touched = []
    for root in projects:
        prefix = "" if root == "." else root + "/"
        if package_changed or any(p.startswith(prefix + "data/") and not p.startswith(prefix + "data/index/") for p in changed):
            touched.append(root)
    return package, touched


def _extract(top: Path, source: str, paths: Sequence[str], into: Path) -> None:
    """The pushed commit's tree for ``paths``, written under ``into`` (read from git, the working tree untouched)."""

    archive = subprocess.run(["git", "-C", str(top), "archive", "--format=tar", source, "--", *paths],
                             capture_output=True, timeout=CHECK_TIMEOUT_SECONDS, check=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        try:
            tar.extractall(into, filter="data")
        except TypeError:  # a Python without extraction filters: git's own archive of the pushed tree
            tar.extractall(into)
    # The program finds the repository's root by git, and resolves the utilities' records from it; without a root
    # it refuses every project with utilities (utility_unrecorded), so the push went on unchecked (12 Dec 2026).
    subprocess.run(["git", "init", "-q", str(into)], capture_output=True, timeout=CHECK_TIMEOUT_SECONDS, check=True)


def stale_projects(push_args: Sequence[str], remote: str, git: Callable[..., str], *,
                   program: str | None = None, run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                   build: Callable[[Path, str], str] = build_pushed_program) -> list[dict[str, str]]:
    """The touched projects whose committed index is stale at the pushed commit, each with the fix command.

    Read-only: the pushed tree is read from git into a scratch folder, never from the working tree, so the answer
    is the repository check's answer for what is pushed.
    """

    top = git("rev-parse", "--show-toplevel")
    if not top:
        return []
    sources = _sources(push_args, remote)
    package, touched = _touched_projects(git, sources, remote)
    if not touched:
        return []
    explicit = os.environ.get("PM_CENTER_KNOWLEDGE", "")
    explicit = program if program is not None else (explicit if explicit and os.access(explicit, os.X_OK) else "")
    installed = "" if program is not None else knowledge_program()
    stale: list[dict[str, str]] = []
    for source in sources:
        with tempfile.TemporaryDirectory(prefix="pb-push-index-") as scratch:
            try:
                _extract(Path(top), source, [package, *touched], Path(scratch))
            except (subprocess.SubprocessError, OSError, tarfile.TarError) as exc:
                LOGGER.warning("pb push index check outcome=unchecked code=work_push_index_unchecked step=extract "
                               "source=%s reason=%s", source, type(exc).__name__)
                continue
            # W1169: the pushed package's own program first, so the answer is the repository check's answer
            program = explicit or build(Path(scratch) / package, git("rev-parse", f"{source}:{package}")) or installed
            if not program:
                LOGGER.warning("pb push index check outcome=unchecked code=work_push_index_unchecked step=program "
                               "projects=%s reason=no_program", ",".join(touched))
                continue
            for root in touched:
                try:
                    answer = run([program, "index-check", "--package", package, "--project-root", root],
                                 cwd=scratch, capture_output=True, text=True, timeout=CHECK_TIMEOUT_SECONDS, check=False)
                    found = json.loads((answer.stdout or "").strip().splitlines()[-1]) if answer.stdout.strip() else {}
                except (subprocess.SubprocessError, OSError, ValueError, IndexError) as exc:
                    LOGGER.warning("pb push index check outcome=unchecked code=work_push_index_unchecked step=check "
                                   "project=%s reason=%s", root, type(exc).__name__)
                    continue
                if found.get("state") == "current":
                    continue
                if found.get("code") == "core_index_stale" and found.get("reason") == "stale":
                    stale.append({"project": root, "package": package, "files": ", ".join(found.get("files") or [])[:300],
                                  "fix": f"{program} index-update --package {package} --project-root {root}"})
                    continue
                LOGGER.warning("pb push index check outcome=unchecked code=work_push_index_unchecked step=check "
                               "project=%s answer=%s reason=%s", root, str(found.get("code") or "-")[:64],
                               str(found.get("reason") or "-")[:64])
    return stale


__all__ = ["build_pushed_program", "knowledge_program", "stale_projects"]
