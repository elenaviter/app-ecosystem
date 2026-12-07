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
import sys
from pathlib import Path
from typing import Sequence

PROGRAM = "project-board-client"
PROGRAM_ENV = "PROJECT_BOARD_CLIENT_PROGRAM"
CLIENT_COMMANDS = frozenset({"agents"})


def client_program() -> str:
    """The project-board-client program: PROJECT_BOARD_CLIENT_PROGRAM when it names one, else the package's own,
    else on PATH; "" when there is none."""

    explicit = os.environ.get(PROGRAM_ENV, "")
    if explicit and os.access(explicit, os.X_OK):
        return explicit
    try:
        import project_board_client  # type: ignore[import-not-found]  # one wheel per platform

        candidate = Path(project_board_client.root()) / "bin" / PROGRAM
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    except Exception:  # noqa: BLE001 - no package, or one without the program: try PATH next
        pass
    return shutil.which(PROGRAM) or ""


def _json_wanted(argv: Sequence[str]) -> bool:
    words = list(argv)
    return "--format=json" in words or any(a == "--format" and b == "json" for a, b in zip(words, words[1:]))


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


__all__ = ["CLIENT_COMMANDS", "PROGRAM", "PROGRAM_ENV", "client_program", "run_client"]
