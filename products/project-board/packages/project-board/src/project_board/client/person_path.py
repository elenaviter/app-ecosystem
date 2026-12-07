"""W1177: the relay finds the person's programs as their login shell would.

A relay started by launchd (macOS) or systemd (Linux) gets only the system folders on its ``PATH``. On dev-main, on
7 Dec 2026, Run and the terminal therefore failed with ``work_agent_run_runtime_missing``: Claude Code was in
``~/.local/bin`` and tmux in ``/opt/homebrew/bin``, both outside that ``PATH``.

:func:`person_path` is the ``PATH`` the relay uses to find programs and to start tmux and agents:

1. the person's login shell's own ``PATH``, read once by running it as a login, interactive shell with no input and
   a short timeout, and taking only the text between two markers, so a shell that prints a banner can't change it;
2. then the relay's own ``PATH``;
3. then the usual install folders that exist on this machine (``~/.local/bin``, Homebrew's, ``/usr/local/bin``).

Folders are absolute and kept once each, in that order. Nothing of the shell's output but that one value is kept,
and the value is never logged.
"""

from __future__ import annotations

import logging
import os
import pwd
import signal
import subprocess
from pathlib import Path
from typing import Callable, Mapping

LOGGER = logging.getLogger(__name__)

START, END = "__PB_PERSON_PATH__", "__PB_PERSON_PATH_END__"
SHELL_SECONDS = 10
WELL_KNOWN = ("~/.local/bin", "/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin",
              "/home/linuxbrew/.linuxbrew/bin", "~/bin")

_cache: dict[str, str] = {}


def login_shell() -> str:
    """The person's login shell: $SHELL when it is a real file, else the account's shell, else /bin/sh."""

    shell = os.environ.get("SHELL") or ""
    if not (os.path.isabs(shell) and os.path.isfile(shell)):
        try:
            shell = pwd.getpwuid(os.getuid()).pw_shell or ""
        except KeyError:
            shell = ""
    return shell if os.path.isabs(shell) and os.path.isfile(shell) else "/bin/sh"


def _print_path(shell: str) -> str:
    if os.path.basename(shell) == "fish":
        return f"printf '{START}%s{END}' (string join : $PATH)"
    return f"printf '{START}%s{END}' \"$PATH\""


def _run_in_own_group(argv, *, timeout: float, **kwargs) -> "subprocess.CompletedProcess[str]":
    """Runs the shell in a session of its own; on a timeout its whole process group is killed, so whatever its startup
    files started (an agent, a tmux attach) never stays behind on the relay (claude-e-main, review of #1254)."""

    process = subprocess.Popen(argv, start_new_session=True, **kwargs)
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.communicate()
        raise
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def login_shell_path(shell: str, *, run: Callable[..., "subprocess.CompletedProcess[str]"] | None = None,
                     environ: Mapping[str, str] | None = None) -> str:
    """The PATH the person's login shell sets up, or "" when it can't be read in time."""

    run = run or _run_in_own_group
    env = dict(environ if environ is not None else os.environ)
    env.update({"TERM": "dumb"})
    for flags in (["-l", "-i"], ["-l"]):
        try:
            result = run([shell, *flags, "-c", _print_path(shell)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=SHELL_SECONDS, env=env)
        except (OSError, subprocess.SubprocessError):
            continue
        out = result.stdout or ""
        if START in out and END in out.split(START, 1)[1]:
            value = out.split(START, 1)[1].split(END, 1)[0].strip()
            if value:
                return value
    return ""


def merge(*paths: str, home: str | None = None) -> str:
    """The folders of these PATH values, absolute ones only, each once, in order."""

    seen: list[str] = []
    for value in paths:
        for folder in (value or "").split(os.pathsep):
            folder = os.path.expanduser(folder) if home is None else folder.replace("~", home, 1)
            if folder and os.path.isabs(folder) and folder not in seen:
                seen.append(folder)
    return os.pathsep.join(seen)


def person_path(*, run: Callable[..., "subprocess.CompletedProcess[str]"] | None = None,
                environ: Mapping[str, str] | None = None, shell: str | None = None, refresh: bool = False) -> str:
    """The PATH to find and start the person's programs with (cached for the relay's life; ``refresh`` reads again)."""

    if not refresh and "value" in _cache and run is None and environ is None and shell is None:
        return _cache["value"]
    env = environ if environ is not None else os.environ
    own = str(env.get("PATH") or "/usr/bin:/bin")
    from_shell = login_shell_path(shell or login_shell(), run=run, environ=env)
    home = str(env.get("HOME") or Path.home())
    known = os.pathsep.join(folder.replace("~", home, 1) for folder in WELL_KNOWN
                            if os.path.isdir(folder.replace("~", home, 1)))
    value = merge(from_shell, own, known)
    LOGGER.info("Problem Board person PATH outcome=%s folders=%d", "login_shell" if from_shell else "fallback",
                len(value.split(os.pathsep)) if value else 0)
    if run is None and environ is None and shell is None:
        _cache["value"] = value
    return value


def subprocess_env(**extra: str) -> dict[str, str]:
    """The relay's environment with the person's PATH, for tmux and the programs it starts."""

    return {**os.environ, "PATH": person_path(), **extra}


__all__ = ["END", "START", "WELL_KNOWN", "login_shell", "login_shell_path", "merge", "person_path", "subprocess_env"]
