"""W1236: ``pb keyring unlock``, one command that unlocks a headless Linux machine's password store after a restart.

The operator, 8 Dec 2026 about 10:00Z: "as far as i understand there's the script you made. yes? and if we already have
client there. why cant that be something like pb keyring unlock or what". Until now a person pasted a long shell line
(``prerequisites.KEYRING_UNLOCK_LINE``) after every restart, and the store locked again when that terminal closed.

The command asks for the store password (never shown, stored, logged or passed on a command line), starts the login
keyring daemon unlocked in its own session (``setsid -f``) so it stays open after the terminal closes, checks that pb's
own keyring probe sees the store usable, and restarts this machine's relay. It never resets a store: a lost password is
the person's alone to reset (W1012). On a machine with an active desktop session it changes nothing and says how to
unlock there, because replacing the desktop's own keyring would break that session.

Written in Python, not Go (the 7 Dec direction asks for a reason): the check must be pb's own Python keyring probe,
the backend the relay uses, and the restart is pb's relay service; Go would run Python for both.
"""

from __future__ import annotations

import getpass
import logging
import os
import platform
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from ..contract.errors import DomainError
from .prerequisites import KEYRING_DESKTOP_FIX, Probes, graphical_session_active

logger = logging.getLogger(__name__)

PROMPT = "Password store password (not shown): "
DAEMON = "gnome-keyring-daemon"
UNITS = ("gnome-keyring-daemon.socket", "gnome-keyring-daemon.service")
USABLE_WAIT_SECONDS = 10.0
STEP_TIMEOUT_SECONDS = 10.0


def _log(outcome: str, code: str, step: str, **fields: Any) -> None:
    extra = " ".join(f"{key}={value}" for key, value in fields.items())
    logger.info("Problem Board keyring unlock outcome=%s code=%s step=%s%s", outcome, code or "-", step,
                f" {extra}" if extra else "")


def _session_env(uid: int) -> dict[str, str]:
    """This user's environment, with the session bus a daemon registers on (an ssh login may not name it)."""

    env = dict(os.environ)
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        bus = Path(f"/run/user/{uid}/bus")
        if bus.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    return env


def unlock(
    *,
    restart_relay: Callable[[], dict[str, Any]] | None,
    probes: Probes | None = None,
    read_password: Callable[[str], str] = getpass.getpass,
    run: Callable[..., Any] = subprocess.run,
    kill: Callable[[int, int], None] = os.kill,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Unlock this machine's login store and restart its relay; the result's ``message`` is the one sentence said."""

    probes = probes or Probes()
    if probes.system() != "Linux":
        _log("skipped", "keyring_unlock_not_linux", "system", system=probes.system())
        return {"state": "not_needed",
                "message": "This machine's password store isn't a Linux login store, so there is nothing to unlock here."}
    usable, detail = probes.keyring_state()
    if usable:
        _log("skipped", "keyring_already_usable", "check")
        return {"state": "already_usable", "message": "The password store is already unlocked; nothing changed."}
    if graphical_session_active(probes):
        _log("refused", "keyring_unlock_desktop_session", "check")
        raise DomainError("keyring_unlock_desktop_session", f"Nothing changed: {KEYRING_DESKTOP_FIX}.", status=409)
    if not probes.which(DAEMON):
        _log("refused", "keyring_unlock_daemon_missing", "check")
        raise DomainError("keyring_unlock_daemon_missing",
                          f"Nothing changed: {DAEMON} isn't installed here. `pb status` names the package to install.",
                          status=409)
    password = read_password(PROMPT)
    if not password:
        _log("skipped", "keyring_unlock_empty_password", "prompt")
        return {"state": "nothing_changed", "message": "The password was empty, so nothing changed."}
    uid = int(probes.uid())
    env = _session_env(uid)
    try:
        # A systemd user unit, or a daemon left from an earlier login, would keep the Secret Service name on a locked
        # store (W558). Each leftover daemon is ended by its exact PID.
        run(["systemctl", "--user", "stop", *UNITS], capture_output=True, text=True, timeout=STEP_TIMEOUT_SECONDS,
            check=False, env=env, stdin=subprocess.DEVNULL)
        found = run(["pgrep", "-u", str(uid), "-x", "gnome-keyring-d"], capture_output=True, text=True,
                    timeout=STEP_TIMEOUT_SECONDS, check=False, stdin=subprocess.DEVNULL)
        for pid in str(getattr(found, "stdout", "") or "").split():
            if pid.isdigit():
                try:
                    kill(int(pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
        # setsid -f: the daemon runs in its own session, so closing this terminal doesn't end it (the store would lock
        # again). The password goes on its standard input only. Its output goes to /dev/null, as the shell line did:
        # the forked daemon inherits those descriptors, and pipes would keep this call waiting until its timeout.
        # setsid -f returns once it has forked, so its code says only that the fork happened; whether the store is
        # unlocked is decided by pb's own probe below.
        started = run(["setsid", "-f", DAEMON, "--replace", "--unlock", "--components=secrets"],
                      input=password.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                      timeout=STEP_TIMEOUT_SECONDS, check=False, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _log("failed", "keyring_unlock_start_failed", "start", error=type(exc).__name__)
        raise DomainError("keyring_unlock_start_failed",
                          f"The password store didn't start ({type(exc).__name__}); nothing was reset. "
                          "Run pb keyring unlock again.", status=500) from exc
    finally:
        password = ""   # noqa: F841 - this name no longer holds it (other copies are the interpreter's to free)
    if getattr(started, "returncode", 1) != 0:
        _log("failed", "keyring_unlock_start_failed", "start", returncode=getattr(started, "returncode", ""))
        raise DomainError("keyring_unlock_start_failed",
                          "The password store didn't start; nothing was reset. Run pb keyring unlock again.",
                          status=500)
    deadline = clock() + USABLE_WAIT_SECONDS
    while True:
        usable, detail = probes.keyring_state()
        if usable or clock() >= deadline:
            break
        sleep(0.5)
    if not usable:
        _log("failed", "keyring_unlock_still_locked", "check", detail=detail.replace(" ", "_")[:80])
        raise DomainError("keyring_unlock_still_locked",
                          "The store is still locked, so the password may be wrong; nothing was reset. "
                          "Run pb keyring unlock again and type it carefully.", status=409)
    if restart_relay is None:
        _log("unlocked", "keyring_unlock_no_relay_service", "relay")
        return {"state": "unlocked", "relay": "not_installed",
                "message": "The password store is unlocked and stays open after you close this terminal; this "
                           "machine has no relay service, so start the relay as you usually do."}
    try:
        restart_relay()
    except DomainError as exc:
        _log("unlocked", exc.code, "relay")
        return {"state": "unlocked", "relay": "restart_failed", "relay_code": exc.code,
                "message": f"The password store is unlocked, but the relay didn't restart ({exc.code}); run "
                           "pb relay-service restart."}
    _log("unlocked", "", "relay")
    return {"state": "unlocked", "relay": "restarted",
            "message": "The password store is unlocked and stays open after you close this terminal, and this "
                       "machine's relay restarted, so its agents reach the board again."}


__all__ = ["PROMPT", "unlock"]
