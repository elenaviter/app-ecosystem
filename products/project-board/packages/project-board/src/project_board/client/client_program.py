"""The project-board-client program (W1198, W1163): the commands it owns, and how pb hands them over.

The project-board-client program grows command by command into the whole client. It is built and published as the
``project-board-client`` package, one wheel per platform, and is not part of this repository. pb only finds the
installed program and, for a command it owns, runs it at once with the same arguments and before any network or
keyring work, so the command works with the board down.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import Mapping, Sequence

PROGRAM = "project-board-client"
PROGRAM_ENV = "PROJECT_BOARD_CLIENT_PROGRAM"
CLIENT_COMMANDS = frozenset({"agents"})
# The pb worker families the program answers byte for byte with this client. pb hands them over while the
# Python handlers stay, so a revert is one commit; a line the program declines (help, an unknown option, a prefix)
# comes back here through PYTHON_CLIENT_ENV, and FALLBACK_ENV, which the program sets then, stops a second handover.
# A family is handed over only when the program lists it in `project-board-client capabilities`.
CLIENT_WORKER_COMMANDS = frozenset({
    "workspace", "scratch", "backup", "claude-profile", "report", "info", "busy-until", "attachment-read", "idle",
    "settle", "renew",
})
# Top-level commands handed over the same way, line by line: only when the program lists them under "commands" in its
# capabilities (version 2), and the lines it declines come back here.
CLIENT_HANDED_COMMANDS = frozenset({"coordinate"})
PYTHON_CLIENT_ENV = "PB_PYTHON_CLIENT"
FALLBACK_ENV = "PB_GO_FALLBACK"
CAPABILITIES_TIMEOUT_SECONDS = 2.0


def client_program() -> str:
    """The project-board-client program: PROJECT_BOARD_CLIENT_PROGRAM when it names one, else the package's own,
    else on PATH; "" when there is none."""

    explicit = os.environ.get(PROGRAM_ENV, "")
    if explicit and os.access(explicit, os.X_OK):
        return explicit
    try:
        import project_board_client  # type: ignore[import-not-found]  # one wheel per platform

        return str(project_board_client.program())   # its ProgramUnavailable names what is missing
    except Exception:  # noqa: BLE001 - no package, or one without the program: try PATH next
        pass
    return shutil.which(PROGRAM) or ""


def _json_wanted(argv: Sequence[str]) -> bool:
    words = list(argv)
    return "--format=json" in words or any(a == "--format" and b == "json" for a, b in zip(words, words[1:]))


def worker_subcommand(argv: Sequence[str]) -> str:
    """The pb worker subcommand of a line, only when it is certain, as the program's routeWorker reads it: before
    "worker" any options, between "worker" and the subcommand only --format with its value. "" otherwise."""

    words = list(argv)
    at = 0
    while at < len(words):   # the leading options, as _top_level_command skips them
        token = words[at]
        if token == "--format":
            at += 2
            continue
        if token.startswith("-"):
            at += 1
            continue
        break
    if at >= len(words) or words[at] != "worker":
        return ""
    rest = words[at + 1:]
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--format" and index + 1 < len(rest):
            index += 2
        elif token.startswith("--format="):
            index += 1
        elif token.startswith("-"):
            return ""        # any other option here could take the next word as its value: not certain
        else:
            return token
    return ""


def handed_command(argv: Sequence[str]) -> str:
    """The top-level command word of a line, as the program's commandIndex reads it: --format with its value and any
    other dash word skipped."""

    words = list(argv)
    at = 0
    while at < len(words):
        token = words[at]
        if token == "--format":
            at += 2
            continue
        if token.startswith("-"):
            at += 1
            continue
        return token
    return ""


def python_client(environ: Mapping[str, str] | None = None) -> str:
    """The pb that runs this client, for the program to send a declined line back to: the launcher a released
    snapshot was started from, else this process's own executable script; "" when neither is a runnable file."""

    env = os.environ if environ is None else environ
    from project_board.client.claude_settings import INVOKED_PB_ENV

    for candidate in (env.get(INVOKED_PB_ENV, ""), os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""):
        if candidate and not candidate.endswith(".py") and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return ""


def hand_worker_over(argv: Sequence[str]) -> bool:
    """Whether this line goes to the program: a carried pb worker family or top-level command that the program lists,
    the program installed, a pb for it to send declined lines back to, and not a line the program has just sent back."""

    if os.environ.pop(FALLBACK_ENV, None) is not None:
        return False         # the program declined this line; the marker is dropped so a child starts afresh
    family = worker_subcommand(argv)
    command = handed_command(argv)
    if family not in CLIENT_WORKER_COMMANDS and command not in CLIENT_HANDED_COMMANDS:
        return False
    program = client_program()
    if not program or not python_client():
        return False
    if family in CLIENT_WORKER_COMMANDS:
        return family in declared_worker_commands(program)
    return command in declared_commands(program)


def declared_worker_commands(program: str) -> frozenset[str]:
    """The pb worker subcommands the program says it answers (`project-board-client capabilities`); empty when it
    can't say: a program from before that command refuses it, and one that fails, hangs or prints something else
    declares nothing. pb then answers the line itself, so a machine that missed a newer program keeps working."""

    return _declared(program, "worker_commands")


def declared_commands(program: str) -> frozenset[str]:
    """The top-level commands the program says it answers line by line (capabilities version 2, "commands"); empty
    for an older program, which lists none, so pb answers those lines itself."""

    return _declared(program, "commands")


def _declared(program: str, key: str) -> frozenset[str]:
    try:
        done = subprocess.run(
            [program, "capabilities"], capture_output=True, text=True, timeout=CAPABILITIES_TIMEOUT_SECONDS,
            check=False,
        )
        answer = json.loads(done.stdout) if done.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return frozenset()
    names = answer.get(key) if isinstance(answer, dict) and answer.get("ok") is True else None
    if not isinstance(names, list):
        return frozenset()
    return frozenset(name for name in names if isinstance(name, str))


def run_worker_client(argv: Sequence[str]) -> int:
    """Run the program for a carried pb worker family, with this pb as its fall-back for the lines it declines."""

    os.environ[PYTHON_CLIENT_ENV] = python_client()
    return run_client(argv)


def run_client(argv: Sequence[str]) -> int:
    """Run project-board-client in place of this process; when it isn't installed, say so and return 1."""

    program = client_program()
    if program:
        os.execv(program, [program, *argv])
    message = f"The {PROGRAM} program isn't on this machine yet; update pb, or set {PROGRAM_ENV} to its path."
    if _json_wanted(argv):
        failure = {"code": "project_board_client_missing", "message": message}
        sys.stdout.write(json.dumps({"ok": False, "error": failure}) + "\n")
    else:
        sys.stdout.write(f"ERROR project_board_client_missing\n{message}\n")
    return 1


__all__ = [
    "CLIENT_COMMANDS", "CLIENT_HANDED_COMMANDS", "CLIENT_WORKER_COMMANDS", "FALLBACK_ENV", "PROGRAM", "PROGRAM_ENV",
    "PYTHON_CLIENT_ENV", "client_program", "declared_commands", "declared_worker_commands", "hand_worker_over",
    "handed_command", "python_client", "run_client", "run_worker_client", "worker_subcommand",
]
