"""``pb worker run-utility``: run a project utility with the project secrets an admin approved for it.

The values reach only the child process's environment. pb asks the board for them on its own direct call (never the
relay queue, whose answers are files), holds them in memory, never prints, logs or writes them, and masks them in
the child's output before it reaches the terminal: the value as written, its base64 and its hex, also when it is
split across two reads. The approval pins the code: for a ``repo:`` reference the git object of its path in a clean
clone (``git rev-parse HEAD:<path>``), for a ``machine:`` reference the sha256 of the file. pb runs only a program
inside that path, directly or through a plain interpreter with no option before the file.

What stays possible, and what the approval sentence says: a program that reads a value can reveal it like any
program; a call outside the pinned path is not pinned.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Mapping, Sequence

from ..contract.errors import DomainError

ISSUE = "project.utility.secrets.issue"
REQUEST = "project.utility.secrets.request"
WAITING_CODES = frozenset({"work_utility_secrets_not_approved", "work_utility_secrets_code_changed"})
MASK = b"[secret]"
INTERPRETERS = frozenset({"sh", "bash", "zsh", "python", "python3", "node"})
# pb's own credentials and the variables that make an interpreter run other code than the pinned file.
SCRUBBED = frozenset({
    "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "PB_TOKEN", "PB_BEARER",
    "BASH_ENV", "ENV", "ZDOTDIR", "PYTHONSTARTUP", "PYTHONPATH", "PYTHONHOME", "PYTHONINSPECT", "NODE_OPTIONS",
    "NODE_PATH", "PERL5OPT", "RUBYOPT", "LD_PRELOAD", "LD_LIBRARY_PATH",
})
SCRUBBED_PREFIXES = ("DYLD_", "CONNECTION_HUB_", "PB_CARD", "KDCUBE_")
_REPO = re.compile(r"repo:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(.+)")
_MACHINE = re.compile(r"machine:([a-z0-9][a-z0-9-]*)\.(.+)")


@dataclass(frozen=True)
class PinnedCode:
    digest: str
    root: Path        # the file or folder the digest pins
    is_folder: bool


def _refuse(code: str, message: str) -> DomainError:
    return DomainError(code, message, status=400)


def _git(clone: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True, timeout=30, check=False)


def pin_code(code: str, *, clone: Path, host_id: str) -> PinnedCode:
    """The digest the approval names, and the path it covers. A dirty path is refused: it is not what was pinned."""

    repo = _REPO.fullmatch(code)
    if repo:
        owner, name, path = repo.groups()
        path = path.strip("/")
        origin = _git(clone, "remote", "get-url", "origin").stdout.strip().lower()
        if not re.search(rf"[:/]{re.escape(owner.lower())}/{re.escape(name.lower())}(\.git)?/?$", origin):
            raise _refuse("run_utility_wrong_clone",
                          f"Run it from a clone of {owner}/{name} (or name one with --clone).")
        top = Path(_git(clone, "rev-parse", "--show-toplevel").stdout.strip() or clone)
        found = _git(top, "rev-parse", f"HEAD:{path}")
        kind = _git(top, "cat-file", "-t", f"HEAD:{path}").stdout.strip()
        if found.returncode != 0 or kind not in ("blob", "tree"):
            raise _refuse("run_utility_code_missing", f"{path} isn't in this clone's HEAD.")
        dirty = _git(top, "diff", "--quiet", "HEAD", "--", path).returncode != 0
        untracked = _git(top, "ls-files", "--others", "--exclude-standard", "--", path).stdout.strip()
        if dirty or untracked:
            raise _refuse("run_utility_code_changed_locally",
                          f"{path} has local changes; commit or restore them, "
                          "so the code that runs is the code approved.")
        return PinnedCode(f"git:{found.stdout.strip()}", (top / path).resolve(), kind == "tree")
    machine = _MACHINE.fullmatch(code)
    if machine:
        host, path = machine.groups()
        if host_id and host != host_id:
            raise _refuse("run_utility_wrong_machine", f"This utility's code is kept on {host}; run it there.")
        target = Path(os.path.expanduser(path)).resolve()
        if not target.is_file():
            raise _refuse("run_utility_code_missing", f"{path} isn't a file on this machine.")
        return PinnedCode("sha256:" + hashlib.sha256(target.read_bytes()).hexdigest(), target, False)
    raise _refuse("run_utility_code_invalid", "The utility's code is repo:<owner>/<repository>/<path> or "
                                              "machine:<machine id>.<path>.")


def _inside(path: Path, pinned: PinnedCode) -> bool:
    resolved = path.resolve()
    return resolved == pinned.root or (pinned.is_folder and pinned.root in resolved.parents)


def program_argv(command: Sequence[str], pinned: PinnedCode, *, cwd: Path) -> list[str]:
    """The pinned file run directly, or a plain interpreter followed at once by the pinned file. zsh runs with -f, so
    no startup file runs before the program."""

    if not command:
        raise _refuse("run_utility_command_missing", "Give the command after --, starting with the utility's file.")
    first = Path(command[0])
    if first.name in INTERPRETERS and len(command) >= 2:
        target = Path(command[1]) if Path(command[1]).is_absolute() else cwd / command[1]
        if command[1].startswith("-") or not _inside(target, pinned):
            raise _refuse("run_utility_program_not_pinned",
                          "The interpreter's first argument must be the utility's own file; no option before it.")
        flags = ["-f"] if first.name == "zsh" else []
        return [command[0], *flags, str(target.resolve()), *command[2:]]
    target = first if first.is_absolute() else cwd / first
    if not _inside(target, pinned):
        raise _refuse("run_utility_program_not_pinned",
                      "Only the utility's own file runs: the approval pins its code, not other programs.")
    return [str(target.resolve()), *command[1:]]


def child_environment(base: Mapping[str, str], secrets: Mapping[str, str]) -> dict[str, str]:
    env = {key: value for key, value in base.items()
           if key not in SCRUBBED and not key.startswith(SCRUBBED_PREFIXES)}
    env.update(secrets)
    return env


def secret_forms(values: Iterable[str]) -> list[bytes]:
    """Each value as written, in base64 (standard and URL-safe, with and without padding) and in hex, longest first."""

    forms: set[bytes] = set()
    for value in values:
        raw = value.encode("utf-8")
        if not raw:
            continue
        forms.add(raw)
        for encoded in (base64.b64encode(raw), base64.urlsafe_b64encode(raw)):
            forms.update({encoded, encoded.rstrip(b"=")})
        hexed = binascii.hexlify(raw)
        forms.update({hexed, hexed.upper()})
    return sorted((form for form in forms if form), key=len, reverse=True)


class Masker:
    """Masks every form in a byte stream, also across reads: it holds back fewer bytes than the longest form, so a
    form that starts in what it emits is always whole in its buffer."""

    def __init__(self, forms: Sequence[bytes]) -> None:
        self.forms = list(forms)
        self.keep = max((len(form) for form in self.forms), default=1) - 1
        self.buffer = b""

    def _mask(self, data: bytes) -> bytes:
        for form in self.forms:
            data = data.replace(form, MASK)
        return data

    def feed(self, data: bytes) -> bytes:
        self.buffer = self._mask(self.buffer + data)
        if len(self.buffer) <= self.keep:
            return b""
        cut = len(self.buffer) - self.keep
        out, self.buffer = self.buffer[:cut], self.buffer[cut:]
        return out

    def flush(self) -> bytes:
        out, self.buffer = self._mask(self.buffer), b""
        return out


def _pump(source: BinaryIO, sink: BinaryIO, masker: Masker) -> None:
    while True:
        data = os.read(source.fileno(), 65536)
        if not data:
            break
        out = masker.feed(data)
        if out:
            sink.write(out)
            sink.flush()
    rest = masker.flush()
    if rest:
        sink.write(rest)
        sink.flush()


def run_masked(argv: Sequence[str], *, env: Mapping[str, str], cwd: Path, secrets: Mapping[str, str],
               stdout: BinaryIO, stderr: BinaryIO) -> int:
    forms = secret_forms(secrets.values())
    try:
        child = subprocess.Popen(list(argv), env=dict(env), cwd=str(cwd), stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE)
    except OSError as exc:
        # The message names the program only; it was not given a value.
        stderr.write(f"pb run-utility: the utility didn't start ({exc.strerror or 'unknown error'}).\n".encode())
        return 127
    pumps = [threading.Thread(target=_pump, args=(child.stdout, stdout, Masker(forms)), daemon=True),
             threading.Thread(target=_pump, args=(child.stderr, stderr, Masker(forms)), daemon=True)]
    for pump in pumps:
        pump.start()
    code = child.wait()
    for pump in pumps:
        pump.join()
    return code


Call = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]


def run_utility(*, utility_id: str, code: str, secrets: Sequence[str], command: Sequence[str], call: Call,
                clone: Path, cwd: Path, host_id: str, environ: Mapping[str, str],
                stdout: BinaryIO, stderr: BinaryIO) -> int:
    """Pin the code, get the approved values (or ask for the approval), and run the program with them."""

    def say(text: str) -> None:
        stderr.write(f"pb run-utility: {text}\n".encode())
        stderr.flush()

    try:
        pinned = pin_code(code, clone=clone, host_id=host_id)
        argv = program_argv(command, pinned, cwd=cwd)
    except DomainError as exc:
        say(f"{exc} ({exc.code})")
        return 2
    try:
        answer = call(ISSUE, {"utility_id": utility_id, "digest": pinned.digest})
    except DomainError as exc:
        if exc.code not in WAITING_CODES:
            say(f"{exc} ({exc.code})")
            return 1
        try:
            call(REQUEST, {"utility_id": utility_id, "code": code, "digest": pinned.digest,
                           "secrets": sorted(set(secrets))})
        except DomainError as asked:
            say(f"{asked} ({asked.code})")
            return 1
        say(f"waiting for a project admin to approve {utility_id} at {pinned.digest} in the Project dialog "
            f"(secrets: {', '.join(sorted(set(secrets)))}); run it again once it is approved.")
        return 3
    values = answer.get("secrets") if isinstance(answer, Mapping) else None
    if not isinstance(values, Mapping) or not values:
        say("the board answered without the approved secrets (run_utility_answer_invalid).")
        return 1
    values = {str(name): str(value) for name, value in values.items()}
    try:
        return run_masked(argv, env=child_environment(environ, values), cwd=cwd, secrets=values,
                          stdout=stdout, stderr=stderr)
    finally:
        values.clear()


__all__ = ["Masker", "PinnedCode", "child_environment", "pin_code", "program_argv", "run_masked", "run_utility",
           "secret_forms"]
