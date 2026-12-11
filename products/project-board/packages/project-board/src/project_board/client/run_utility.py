"""``pb worker run-utility``: run a project utility with the project secrets an admin approved for it.

The values reach only the child process's environment. pb asks the board for them on its own direct call (never the
relay queue, whose answers are files), holds them in memory, never prints, logs or writes them, and masks them in
the child's output before it reaches the terminal: the value as written, its base64 and its hex, also when it is
split across two reads. The approval pins the code: for a ``repo:`` reference the git object of its path in a clean
clone (``git rev-parse HEAD:<path>``), for a ``machine:`` reference the sha256 of the file. pb runs only a program
inside that path that the clone tracks at HEAD, directly or through a system interpreter (found in a fixed list of
system folders, never on the caller's PATH) with no option before the file.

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
# Where an interpreter is taken from: never the caller's PATH, where a shim earlier on it would run instead and read the
# values without touching the pinned code.
SYSTEM_PATH = ("/usr/bin", "/bin")
SYSTEM_BIN = (*SYSTEM_PATH, "/usr/local/bin", "/opt/homebrew/bin")
# zsh reads no startup file; Python ignores PYTHON* variables, the user's site folder and bytecode caches (-B also
# keeps it from writing a __pycache__ into the pinned folder, which would then read as a local change).
INTERPRETER_FLAGS = {"zsh": ("-f",), "python": ("-E", "-s", "-B"), "python3": ("-E", "-s", "-B")}
# pb's own credentials and the variables that make an interpreter run other code than the pinned file. On macOS,
# /usr/bin/python3 and the other developer tools there are xcrun shims: DEVELOPER_DIR and TOOLCHAINS choose which
# toolchain's interpreter they start, so the caller could point them at an interpreter of their own.
INHERITED_CREDENTIALS = frozenset({
    "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "PB_TOKEN", "PB_BEARER",
})
INHERITED_CREDENTIAL_PREFIXES = ("CONNECTION_HUB_", "PB_CARD", "KDCUBE_")
EXECUTION_CONTROLS = frozenset({
    "PATH", "VIRTUAL_ENV", "BASH_ENV", "ENV", "ZDOTDIR", "PYTHONSTARTUP", "PYTHONPATH", "PYTHONHOME",
    "PYTHONINSPECT", "NODE_OPTIONS", "NODE_PATH", "PERL5OPT", "RUBYOPT",
    "DEVELOPER_DIR", "TOOLCHAINS",
    "SHELLOPTS", "BASHOPTS", "PS4", "BASH_XTRACEFD",
})
EXECUTION_CONTROL_PREFIXES = ("BASH_FUNC_", "LD_", "DYLD_", "VIRTUAL_ENV_", "CONDA_", "_CONDA_", "MAMBA_", "_CE_")
SCRUBBED = INHERITED_CREDENTIALS | EXECUTION_CONTROLS
SCRUBBED_PREFIXES = INHERITED_CREDENTIAL_PREFIXES + EXECUTION_CONTROL_PREFIXES
_REPO = re.compile(r"repo:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(.+)")
_MACHINE = re.compile(r"machine:([a-z0-9][a-z0-9-]*)\.(.+)")


@dataclass(frozen=True)
class PinnedCode:
    digest: str
    root: Path        # the file or folder the digest pins
    is_folder: bool
    top: Path | None = None   # the clone a repo: pin was read from; a program in it must be tracked at HEAD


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
        # A file the repository ignores (a *.local.sh, a cache) is code the digest doesn't cover, so it counts too.
        ignored = _git(top, "ls-files", "--others", "--ignored", "--exclude-standard", "--", path).stdout.strip()
        if dirty or untracked or ignored:
            raise _refuse("run_utility_code_changed_locally",
                          f"{path} has local changes or files the repository ignores; commit, restore or remove "
                          "them, so the code that runs is the code approved.")
        return PinnedCode(f"git:{found.stdout.strip()}", (top / path).resolve(), kind == "tree", top.resolve())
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


def system_interpreter(name: str) -> str:
    """The interpreter's absolute path in a system folder; a name is never looked up on the caller's PATH."""

    given = Path(name)
    if given.name not in INTERPRETERS:
        raise _refuse("run_utility_program_not_pinned", "Only the utility's own file runs, or a plain interpreter.")
    folders = [str(given.parent)] if given.is_absolute() else list(SYSTEM_BIN)
    for folder in folders:
        candidate = Path(folder) / given.name
        if folder in SYSTEM_BIN and candidate.is_file() and os.access(candidate, os.X_OK):
            # A file the user could replace (Homebrew's folders are the user's own on a Mac) is not the system's:
            # an agent could put its own interpreter there and read the values without touching the pinned code.
            real = Path(os.path.realpath(candidate))
            if any(os.access(path, os.W_OK) for path in (candidate.parent, real, real.parent)):
                raise _refuse("run_utility_interpreter_writable",
                              f"{candidate} can be changed by this user, so pb won't give it project secrets; use "
                              "an interpreter only an administrator can change, such as one in /usr/bin.")
            return str(candidate)
    raise _refuse("run_utility_interpreter_not_found",
                  f"{given.name} isn't in the system folders ({', '.join(SYSTEM_BIN)}); pb runs only a system "
                  "interpreter, never one found first on your PATH.")


def _tracked(target: Path, pinned: PinnedCode) -> bool:
    if pinned.top is None:
        return True   # a machine: pin is one file, whose own sha256 is the digest
    relative = target.resolve().relative_to(pinned.top).as_posix()
    return _git(pinned.top, "cat-file", "-e", f"HEAD:{relative}").returncode == 0


def _direct_interpreter(target: Path) -> list[str]:
    """Accept an absolute, allowlisted shebang with no caller-supplied flags."""
    try:
        with target.open("rb") as stream:
            line = stream.readline(257)
        words = line[2:].decode("ascii").split() if line.startswith(b"#!") and len(line) <= 256 else []
    except (OSError, UnicodeDecodeError):
        words = []
    if len(words) != 1 or not Path(words[0]).is_absolute() or Path(words[0]).name not in INTERPRETERS:
        raise _refuse(
            "run_utility_shebang_unsupported",
            "A directly run utility needs an absolute system interpreter in its shebang, without arguments or env. "
            "Or specify a supported interpreter before the pinned file.",
        )
    interpreter = words[0]
    return [system_interpreter(interpreter), *INTERPRETER_FLAGS.get(Path(interpreter).name, ())]


def program_argv(command: Sequence[str], pinned: PinnedCode, *, cwd: Path) -> list[str]:
    """Run a tracked pinned file through a checked interpreter and fixed flags."""

    if not command:
        raise _refuse("run_utility_command_missing", "Give the command after --, starting with the utility's file.")
    first = Path(command[0])
    if first.name in INTERPRETERS and len(command) >= 2:
        target = Path(command[1]) if Path(command[1]).is_absolute() else cwd / command[1]
        if command[1].startswith("-") or not _inside(target, pinned):
            raise _refuse("run_utility_program_not_pinned",
                          "The interpreter's first argument must be the utility's own file; no option before it.")
        program = [system_interpreter(command[0]), *INTERPRETER_FLAGS.get(first.name, ())]
        rest = command[2:]
    else:
        target = first if first.is_absolute() else cwd / first
        if not _inside(target, pinned):
            raise _refuse("run_utility_program_not_pinned",
                          "Only the utility's own file runs: the approval pins its code, not other programs.")
        program, rest = [], command[1:]
    if not _tracked(target, pinned):
        raise _refuse("run_utility_program_not_pinned",
                      "Only a file this clone tracks at HEAD runs: the approval pins tracked code, not other files.")
    if not program:
        program = _direct_interpreter(target)
    return [*program, str(target.resolve()), *rest]


def _execution_control(name: str) -> bool:
    return name in EXECUTION_CONTROLS or name.startswith(EXECUTION_CONTROL_PREFIXES)


def _require_secret_environment_names(names: Iterable[str]) -> None:
    if any(_execution_control(name) for name in names):
        raise _refuse(
            "run_utility_secret_name_reserved",
            "A declared secret name controls program execution. Rename it before running this utility.",
        )


def child_environment(base: Mapping[str, str], secrets: Mapping[str, str]) -> dict[str, str]:
    _require_secret_environment_names(secrets)
    env = {key: value for key, value in base.items()
           if key not in SCRUBBED and not key.startswith(SCRUBBED_PREFIXES)}
    return {**env, **secrets, "PATH": os.pathsep.join(SYSTEM_PATH)}


def secret_forms(values: Iterable[str]) -> list[bytes]:
    """Each value as written, as a JSON string writes it, in base64 (standard and URL-safe, with and without padding) and in hex, longest first.

    Base64 also at the other two byte alignments, for a value inside a larger encoded string (Basic auth's
    ``user:token``): the characters that depend on the value alone, when there are at least 8 of them."""

    forms: set[bytes] = set()
    for value in values:
        raw = value.encode("utf-8")
        if not raw:
            continue
        forms.add(raw)
        for encoded in (base64.b64encode(raw), base64.urlsafe_b64encode(raw)):
            forms.update({encoded, encoded.rstrip(b"=")})
        for shift in (0, 1, 2):
            for encode in (base64.b64encode, base64.urlsafe_b64encode):
                encoded = encode(b"\0" * shift + raw)
                middle = encoded[-(-8 * shift // 6):(8 * (shift + len(raw))) // 6]
                if len(middle) >= 8:
                    forms.add(middle)
        hexed = binascii.hexlify(raw)
        forms.update({hexed, hexed.upper()})
        # As a JSON string writes it (a command's result.json, or JSON on its output): escaped quotes, backslashes,
        # control characters, and non-ASCII as \uXXXX by default.
        import json
        for ascii_only in (True, False):
            forms.add(json.dumps(value, ensure_ascii=ascii_only)[1:-1].encode("utf-8"))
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
               stdout: BinaryIO, stderr: BinaryIO, label: str = "pb run-utility") -> int:
    forms = secret_forms(secrets.values())
    try:
        child = subprocess.Popen(list(argv), env=dict(env), cwd=str(cwd), stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE)
    except OSError as exc:
        # The message names the program only; it was not given a value.
        stderr.write(f"{label}: the utility didn't start ({exc.strerror or 'unknown error'}).\n".encode())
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


RESULT_MAX_BYTES = 64 * 1024


def show_result(path: Path, secrets: Mapping[str, str], stdout: BinaryIO) -> None:
    """W1250: a command's ``result.json``, shown after its output with the same masking; a missing file shows
    nothing, and one that is too large or isn't JSON is named, not shown."""

    try:
        raw = path.read_bytes()
    except OSError:
        return
    if len(raw) > RESULT_MAX_BYTES:
        stdout.write(f"result.json: {len(raw)} bytes, more than {RESULT_MAX_BYTES}; not shown\n".encode())
        return
    try:
        import json
        json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        stdout.write(b"result.json: not valid JSON; not shown\n")
        return
    masker = Masker(secret_forms(secrets.values()))
    stdout.write(b"result.json:\n" + masker.feed(raw) + masker.flush() + b"\n")
    stdout.flush()


def run_utility(*, utility_id: str, code: str, secrets: Sequence[str], command: Sequence[str], call: Call,
                clone: Path, cwd: Path, host_id: str, environ: Mapping[str, str],
                stdout: BinaryIO, stderr: BinaryIO, extra_env: Mapping[str, str] | None = None,
                result_path: Path | None = None, label: str = "pb run-utility",
                go: Mapping[str, Any] | None = None) -> int:
    """Pin the code, get the approved values (or ask for the approval), and run the program with them.

    W1250 (``pb do``): ``extra_env`` adds the command's own variables, never a secret's name; ``result_path`` is the
    ``result.json`` shown after the run, masked like the output. A command that reads no secret needs no approval:
    its pinned code runs as the agent could run it, with no value to protect."""

    def say(text: str) -> None:
        stderr.write(f"{label}: {text}\n".encode())
        stderr.flush()

    try:
        _require_secret_environment_names(secrets)
        if go is None:
            pinned = pin_code(code, clone=clone, host_id=host_id)
            digest = pinned.digest
            argv = program_argv(command, pinned, cwd=cwd)
        else:
            from .go_utility import go_program

            binary, digest, cached = go_program(code, go, clone, with_secrets=bool(secrets))
            argv = [binary, *command]
            say("Go utility cache hit." if cached else "Go utility built.")
    except DomainError as exc:
        say(f"{exc} ({exc.code})")
        return 2
    # The command's own variables, filtered like the inherited environment, and never a secret's name.
    extra = {str(k): str(v) for k, v in (extra_env or {}).items()
             if k not in set(secrets) and k not in SCRUBBED and not str(k).startswith(SCRUBBED_PREFIXES)}
    if not secrets:
        code_ = run_masked(argv, env=child_environment({**environ, **extra}, {}), cwd=cwd, secrets={},
                           stdout=stdout, stderr=stderr, label=label)
        if result_path is not None:
            show_result(result_path, {}, stdout)
        return code_
    try:
        answer = call(ISSUE, {"utility_id": utility_id, "digest": digest})
    except DomainError as exc:
        if exc.code not in WAITING_CODES:
            say(f"{exc} ({exc.code})")
            return 1
        try:
            call(REQUEST, {"utility_id": utility_id, "code": code, "digest": digest,
                           "secrets": sorted(set(secrets))})
        except DomainError as asked:
            say(f"{asked} ({asked.code})")
            return 1
        say(f"waiting for a project admin to approve {utility_id} at {digest} in the Project dialog "
            f"(secrets: {', '.join(sorted(set(secrets)))}); run it again once it is approved.")
        return 3
    values = answer.get("secrets") if isinstance(answer, Mapping) else None
    if not isinstance(values, Mapping) or not values:
        say("the board answered without the approved secrets (run_utility_answer_invalid).")
        return 1
    values = {str(name): str(value) for name, value in values.items()}
    try:
        env = child_environment({**environ, **extra}, values)
        code_ = run_masked(argv, env=env, cwd=cwd, secrets=values, stdout=stdout, stderr=stderr, label=label)
        if result_path is not None:
            show_result(result_path, values, stdout)
        return code_
    except DomainError as exc:
        say(f"{exc} ({exc.code})")
        return 2
    finally:
        values.clear()


__all__ = ["Masker", "PinnedCode", "child_environment", "pin_code", "program_argv", "run_masked", "run_utility",
           "secret_forms", "show_result"]
