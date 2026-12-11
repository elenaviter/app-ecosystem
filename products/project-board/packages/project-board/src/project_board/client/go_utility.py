"""Build and cache a Go utility from its recorded repository snapshot."""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from .run_utility import SYSTEM_BIN, _REPO, _git, _refuse

GO_DIRS = (*SYSTEM_BIN, "/usr/local/go/bin")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
PACKAGE = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*")


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def go_record(record: Mapping[str, Any] | None) -> Mapping[str, Any]:
    value = (record or {}).get("go")
    if not isinstance(value, Mapping):
        raise _refuse("run_utility_go_unrecorded", "The Utility record must declare its Go commit and package.")
    return value


def _version(value: str) -> tuple[int, ...]:
    match = re.fullmatch(r"(?:go)?(\d+)\.(\d+)(?:\.(\d+))?", value)
    if not match:
        raise _refuse("run_utility_go_toolchain_unavailable", f"Use a stable Go toolchain, found {value!r}.")
    return tuple(int(part or 0) for part in match.groups())


def _check_toolchain(module: str, installed: str) -> None:
    for directive, requested in re.findall(r"^\s*(go|toolchain)[ \t]+([^\s/]+)", module, re.M):
        if requested != "default" and _version(installed) < _version(requested):
            raise _refuse("run_utility_go_toolchain_unavailable",
                          f"The module requires {requested} ({directive}); installed: {installed}. "
                          "Install the required Go version before running the utility.")


def _compiler_version(go: str, root: Path, identity: str, env: Mapping[str, str]) -> str:
    stamp = root / f"compiler-{identity}"
    if stamp.is_file() and not stamp.is_symlink():
        return stamp.read_text().strip()
    try:
        version = subprocess.run([go, "env", "GOVERSION"], env=env, capture_output=True, text=True,
                                 check=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise _refuse("run_utility_go_toolchain_unavailable",
                      f"Could not inspect the Go installation at {go}; install a working Go toolchain.") from exc
    _version(version)
    with tempfile.TemporaryDirectory(dir=root, prefix="compiler-") as directory:
        staged = Path(directory) / "version"
        staged.write_text(version + "\n")
        staged.replace(stamp)
    return version


def go_program(code: str, record: Mapping[str, Any], clone: Path, *,
               with_secrets: bool, cache: Path | None = None) -> tuple[str, str, bool]:
    """Return the executable, approval digest and whether the binary was cached."""
    commit = str(record.get("commit") or "")
    package = str(record.get("package", "."))
    repo = _REPO.fullmatch(code)
    if not repo or not COMMIT.fullmatch(commit) or (package != "." and not PACKAGE.fullmatch(package)):
        raise _refuse("run_utility_go_record_invalid",
                      "Record a repository module, full Git commit and module-relative Go package.")
    owner, name, path = repo.groups()
    path = path.strip("/")
    if not path or any(part in ("", ".", "..") for part in path.split("/")):
        raise _refuse("run_utility_go_record_invalid", "Record a module folder inside the repository.")
    origin = _git(clone, "remote", "get-url", "origin").stdout.strip()
    if not re.search(rf"[:/]{re.escape(owner)}/{re.escape(name)}(?:\.git)?/?$", origin, re.I):
        raise _refuse("run_utility_wrong_clone", f"Run it from a clone of {owner}/{name} (or name one with --clone).")
    objects = subprocess.run(["git", "-C", str(clone), "cat-file", "--batch-check"],
                             input=f"{commit}\n{commit}:{path}\n", text=True, capture_output=True,
                             timeout=30, check=False)
    rows = [line.split() for line in objects.stdout.splitlines()]
    if (objects.returncode or len(rows) != 2 or len(rows[0]) != 3 or rows[0][1] != "commit"
            or len(rows[1]) != 3 or rows[1][1] != "tree"):
        raise _refuse("run_utility_go_source_missing", "Fetch the recorded commit and check its Go module folder.")
    tree = rows[1][0]

    go = None if with_secrets else shutil.which("go")
    go = go or shutil.which("go", path=os.pathsep.join(GO_DIRS))
    if not go:
        location = "a system bin directory" if with_secrets else "your PATH or a system bin directory"
        raise _refuse("run_utility_go_toolchain_unavailable", f"Install Go in {location}, then run this utility again.")
    compiler = Path(go).resolve()
    if with_secrets and any(os.access(p, os.W_OK) for p in (Path(go).parent, compiler, compiler.parent)):
        raise _refuse("run_utility_go_toolchain_writable",
                      "Use a Go installation that only an administrator can change for utilities with project secrets.")

    root = cache if cache is not None else Path.home() / ".cache" / "problem-board" / "go-utilities"
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = root.lstat()
        if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
            raise OSError("the cache directory must be private")
        env = {
            "PATH": os.pathsep.join(("/usr/bin", "/bin")),
            "GOTOOLCHAIN": "local", "GOENV": "off", "GOFLAGS": "", "GOWORK": "off",
            "GOPROXY": "off", "GOSUMDB": "off", "CGO_ENABLED": "0",
        }
        compiler_id = _digest(str(compiler), hashlib.sha256(compiler.read_bytes()).hexdigest(),
                              platform.system(), platform.machine())
        version = _compiler_version(go, root, compiler_id, env)
        source = _digest("go-utility-v1", tree, package)
        key = _digest(source, compiler_id, version, "vendor-if-present:trimpath:cgo-off")
        entry = root / key
        binary = entry / "utility"
        receipt = entry / "sha256"
        # The executable and its receipt appear together, after a successful build.
        import fcntl

        with (root / f"{key}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if (not entry.is_symlink() and binary.is_file() and not binary.is_symlink()
                    and receipt.is_file() and not receipt.is_symlink()
                    and hashlib.sha256(binary.read_bytes()).hexdigest() == receipt.read_text().strip()):
                return str(binary), f"sha256:{source}", True
            if entry.exists() or entry.is_symlink():
                raise _refuse("run_utility_go_cache_invalid", f"Remove the invalid Go utility cache entry {entry} and retry.")
            with tempfile.TemporaryDirectory(dir=root, prefix="build-") as directory:
                temp = Path(directory)
                module = temp / "module"
                module.mkdir()
                archived = subprocess.run(["git", "-C", str(clone), "archive", tree],
                                          capture_output=True, check=True, timeout=30)
                with tarfile.open(fileobj=io.BytesIO(archived.stdout)) as archive:
                    for member in archive:
                        relative = PurePosixPath(member.name)
                        if relative.is_absolute() or ".." in relative.parts:
                            raise _refuse("run_utility_go_source_invalid", "The archived Go module contains an invalid path.")
                        if member.isdir():
                            continue
                        if not member.isfile():
                            raise _refuse("run_utility_go_source_invalid", "The Go module must contain ordinary files.")
                        target = module / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        stream = archive.extractfile(member)
                        if stream is None:
                            raise OSError("archive member missing")
                        with stream, target.open("xb") as output:
                            shutil.copyfileobj(stream, output)
                manifest = module / "go.mod"
                if not manifest.is_file():
                    raise _refuse("run_utility_go_source_invalid", "The recorded module folder needs a go.mod.")
                _check_toolchain(manifest.read_text(), version)
                result = temp / "result"
                result.mkdir()
                output = result / "utility"
                run = subprocess.run(
                    [go, "build", "-trimpath", "-buildvcs=false", "-o", str(output),
                     "." if package == "." else f"./{package}"],
                    cwd=module, env={**env, "GOFLAGS": "-mod=vendor" if (module / "vendor").is_dir() else "",
                                     "GOCACHE": str(temp / "objects"), "GOMODCACHE": str(temp / "modules"),
                                     "GOPATH": str(temp / "gopath")},
                    capture_output=True, timeout=180,
                )
                if run.returncode or not output.is_file() or not os.access(output, os.X_OK):
                    error = run.stderr.decode(errors="replace").strip()
                    raise _refuse("run_utility_go_build_failed", f"Go utility build failed. {error[-1200:]}")
                (result / "sha256").write_text(hashlib.sha256(output.read_bytes()).hexdigest() + "\n")
                result.rename(entry)
        return str(binary), f"sha256:{source}", False
    except (OSError, UnicodeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        raise _refuse("run_utility_go_build_failed", f"Could not prepare the recorded Go utility: {exc}") from exc
