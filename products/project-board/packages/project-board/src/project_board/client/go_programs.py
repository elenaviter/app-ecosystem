"""The Go pb (W1198, W1163): the commands it owns, and how the Python pb hands them over.

The operator, 7 Dec 2026 about 15:27Z (relayed on W1198): "remember that we will eventually rebuild pb client in go.
thats indeed it. pb. in go". The Go program (app-ecosystem products/project-board/pb, installed as ``pb-go``) grows
command by command into the whole client. For a command it owns, the Python pb execs it at once, with the same
arguments and before any network or keyring work, so the command works with the board down.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Sequence

PB_GO_ENV = "PB_GO"
GO_COMMANDS = frozenset({"agents"})


def pb_go_program() -> str:
    """The Go pb: PB_GO when it names a program, else the pb-go wheel's own, else ``pb-go`` on PATH; "" when none."""

    explicit = os.environ.get(PB_GO_ENV, "")
    if explicit and os.access(explicit, os.X_OK):
        return explicit
    try:
        import pb_go  # type: ignore[import-not-found]  # the per-platform wheel of pb's Go programs

        candidate = Path(pb_go.root()) / "bin" / "pb-go"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    except Exception:  # noqa: BLE001 - no wheel, or one without the program: try PATH next
        pass
    return shutil.which("pb-go") or ""


def _json_wanted(argv: Sequence[str]) -> bool:
    words = list(argv)
    return "--format=json" in words or any(a == "--format" and b == "json" for a, b in zip(words, words[1:]))


def exec_go(argv: Sequence[str]) -> int:
    """Run the Go pb in place of this process; when it isn't installed, say so and return 1."""

    program = pb_go_program()
    if program:
        os.execv(program, [program, *argv])
    message = "This pb has no Go program (pb-go) on this machine yet; update pb, or set PB_GO to its path."
    if _json_wanted(argv):
        sys.stdout.write(json.dumps({"ok": False, "error": {"code": "pb_go_missing", "message": message}}) + "\n")
    else:
        sys.stdout.write(f"ERROR pb_go_missing\n{message}\n")
    return 1


__all__ = ["GO_COMMANDS", "PB_GO_ENV", "exec_go", "pb_go_program"]
