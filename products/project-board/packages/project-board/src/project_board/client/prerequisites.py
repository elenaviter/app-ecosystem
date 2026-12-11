"""What this machine needs before Problem Board runs on it, per operating system (W304).

A stranger's new machine walk (operator, 2026-09-27, Linux Mint over ssh)
found that nothing checked the machine: tmux was missing, the user's services
did not survive logout (linger off) and the keyring was not usable over ssh,
and the person did not know that some fixes need an administrator while any
administrator account on the machine can run them.

`pb status` reports each prerequisite here: found or not, why it is needed,
what still works without it, the exact line that fixes it, and whether that
line needs an administrator. Checks only read: no package is installed, no
keyring entry is written, no setting changes. Every probe is injectable so
tests run on any machine.
"""

from __future__ import annotations

import getpass
import os
import platform
import shutil
import ssl
import subprocess
import sys
import threading
import time

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

SCHEMA = "problem-board.prerequisites.v1"
MIN_PYTHON = (3, 10)
PROBE_TIMEOUT_SECONDS = 3.0
# W558: the keyring probe gives up instead of waiting for a prompt nobody sees.
KEYRING_TIMEOUT_SECONDS = 5.0
ADMIN_NOTE = (
    "Needs an administrator. Any administrator account on this machine can run it, for example "
    "after `su - <admin-user>`; your own account does not need to be one."
)
# The W258 unlock line for a headless Linux session (add-a-worker-host step 6).
# W558: it first stops a systemd user unit (and any leftover daemon) that would
# keep the Secret Service name on a locked store, and it prompts, because a
# silent read looked like nothing happened (mint, 2026-10-05).
KEYRING_UNLOCK_LINE = (
    "printf 'Password store password (not shown): '; read -rs P; echo; "
    "if [ -n \"$P\" ]; then systemctl --user stop gnome-keyring-daemon.socket gnome-keyring-daemon.service 2>/dev/null; "
    "pkill -u \"$USER\" -x gnome-keyring-d; "
    "printf %s \"$P\" | gnome-keyring-daemon --replace --unlock --components=secrets >/dev/null; echo \"done; now run the check\"; "
    "else echo \"the password is empty; nothing changed\"; fi; unset P"
)

# W1012 point 1, at the agent level: on a desktop the unlock line's pkill and
# --replace stop the desktop session's own keyring, and the worker skill hands
# out the fix pb status prints. The desktop text is given only when an active
# graphical session of this user is proven; otherwise both cases are named, so
# a probe failure never yields the server line alone (codex-infra review, 7 Nov).
KEYRING_DESKTOP_FIX = (
    "this machine has an active desktop session: do not run an unlock line here. With the standard login "
    "keyring, log out and log in again with your password; if the store stays locked (automatic login can "
    "leave it so), unlock Login in Passwords and Keys"
)
# W1236 (the operator, 8 Dec 2026: "why cant that be something like pb keyring unlock"): the one command that asks the
# password, unlocks the store so it stays open after the terminal closes, and restarts the relay. The shell line above
# stays for a machine whose pb predates the command (add-a-worker-host step 6).
KEYRING_UNLOCK_COMMAND = "pb keyring unlock"
KEYRING_EITHER_FIX = (
    "on a desktop you use on its own screen, do not run an unlock line: log in there with your password, or "
    "unlock Login in Passwords and Keys. Only on a machine you reach over ssh, run: " + KEYRING_UNLOCK_COMMAND
)
LOGINCTL_OUTPUT_LIMIT = 4096
LOGINCTL_SESSION_LIMIT = 8

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str] | None"]


def _run(command: Sequence[str]) -> "subprocess.CompletedProcess[str] | None":
    try:
        return subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


@dataclass(frozen=True)
class Probes:
    """What the checks read. Tests replace any of them."""

    system: Callable[[], str] = platform.system
    which: Callable[[str], str | None] = shutil.which
    run: Runner = _run
    user: Callable[[], str] = getpass.getuser
    os_release: Callable[[], str] = lambda: _read(Path("/etc/os-release"))
    keyring_state: Callable[[], tuple[bool, str]] = lambda: _keyring_state()
    uid: Callable[[], int] = lambda: os.getuid()
    hashlib_state: Callable[[], tuple[bool, str]] = lambda: hashlib_state()
    home: Callable[[], Path] = Path.home
    now: Callable[[], float] = time.time


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _keyring_state(timeout: float = KEYRING_TIMEOUT_SECONDS) -> tuple[bool, str]:
    """Whether pb's own Python can use a password store now, without writing to it.

    W558 (mint, 2026-10-05): over SSH a locked or missing Secret Service store
    made `pb status` wait forever for an unlock prompt nobody could see. The
    probe never unlocks or creates a store, and it gives up after ``timeout``.
    """

    answer: list[tuple[bool, str]] = []
    probe = threading.Thread(target=lambda: answer.append(_keyring_state_now()), daemon=True)
    probe.start()
    probe.join(timeout)
    if not answer:
        return False, "the Secret Service does not answer in time (a locked store waiting for a prompt)"
    return answer[0]


def _keyring_state_now() -> tuple[bool, str]:
    try:
        import keyring  # noqa: PLC0415 - optional until the client extra is installed
    except Exception:  # noqa: BLE001
        return False, "the keyring package is not installed with pb"
    try:
        backend = keyring.get_keyring()
    except Exception as exc:  # noqa: BLE001
        return False, f"no password store backend ({type(exc).__name__})"
    name = f"{type(backend).__module__}.{type(backend).__name__}"
    if "fail" in name.lower() or "null" in name.lower():
        return False, f"no usable password store ({name})"
    if callable(getattr(backend, "get_preferred_collection", None)):
        # Secret Service (Linux). keyring's get_preferred_collection() unlocks a
        # locked collection, and secretstorage's get_default_collection()
        # creates a missing one: both prompt. Read the default collection and
        # its lock state only.
        try:
            import secretstorage  # noqa: PLC0415 - installed with keyring on Linux
            from secretstorage.collection import Collection  # noqa: PLC0415
            from secretstorage.exceptions import ItemNotFoundException  # noqa: PLC0415

            connection = secretstorage.dbus_init()
            try:
                collection = Collection(connection)
            except ItemNotFoundException:
                return False, "the Secret Service has no default store"
            if collection.is_locked():
                return False, "the login keyring is locked"
        except Exception as exc:  # noqa: BLE001
            return False, f"the Secret Service does not answer ({type(exc).__name__})"
    return True, name


def hashlib_state() -> tuple[bool, str]:
    """Whether pb's own Python builds hashlib's BLAKE2 hashes, and why not.

    W933 (macOS, 2026-10-23): a pyenv Python whose ``_blake2`` module links
    Homebrew's libb2, with libb2 not installed. ``hashlib`` logs a traceback for
    blake2b and blake2s at import, so every pb command started with two, the
    device login included, while ``pb status`` called the machine ready.
    """

    import hashlib  # noqa: PLC0415 - already imported by the time pb runs

    # Import the extension explicitly: OpenSSL advertising these algorithms
    # does not prove that CPython's BLAKE2 implementation can load.
    reason = ""
    try:
        import _blake2  # noqa: F401, PLC0415
    except (ImportError, OSError) as exc:
        reason = " ".join(str(exc).split())[:300] or type(exc).__name__
    failed = []
    for name in ("blake2b", "blake2s"):
        try:
            getattr(hashlib, name)(b"pb prerequisite").digest()
        except Exception as exc:  # noqa: BLE001 - report a broken runtime instead of crashing status
            failed.append(name)
            if not reason:
                reason = " ".join(str(exc).split())[:300] or type(exc).__name__
    if not reason and not failed:
        return True, f"{sys.executable}: _blake2, blake2b and blake2s load"
    names = " and ".join(failed) if failed else "_blake2"
    return False, f"{sys.executable}: {names} unavailable ({reason})"


def _linux_family(os_release: str) -> str:
    text = os_release.lower()
    if any(name in text for name in ("id=debian", "id=ubuntu", "id=linuxmint", "id_like=debian", "id_like=ubuntu", 'id_like="ubuntu')):
        return "debian"
    if any(name in text for name in ("id=fedora", "id_like=fedora", 'id_like="fedora', "id=rhel", 'id_like="rhel')):
        return "fedora"
    return ""


def _package_line(family: str, package: str) -> str:
    if family == "fedora":
        return f"sudo dnf install -y {package}"
    if family == "debian":
        return f"sudo apt install -y {package}"
    return f"install `{package}` with this system's package manager (sudo)"


def _item(
    name: str,
    found: bool,
    *,
    why: str,
    fix: str = "",
    admin: bool = False,
    without: str = "",
    detail: str = "",
    recommended: bool = False,
) -> dict[str, Any]:
    item: dict[str, Any] = {"name": name, "found": bool(found), "why": why}
    if recommended:
        # Worth having, never blocking: a missing one is named under
        # ``recommended``, not ``missing`` (W304 findings 23 and 24).
        item["recommended"] = True
    if detail:
        item["detail"] = detail
    if not found:
        item["fix"] = fix
        item["needs_admin"] = bool(admin)
        if admin:
            item["admin_note"] = ADMIN_NOTE
        if without:
            item["without_it"] = without
    return item


def _python(probes: Probes, family: str) -> dict[str, Any]:
    python = probes.which("python3")
    if not python:
        return _item(
            "python", False, why="pb and its relay run in a Python virtual environment.",
            fix=_package_line(family, "python3 python3-venv") if family else "install Python 3.10 or newer",
            admin=True,
        )
    probe = probes.run([python, "-c", "import sys, venv, ensurepip; print('%d.%d' % sys.version_info[:2])"])
    version = (probe.stdout.strip() if probe is not None and probe.returncode == 0 else "")
    parts = tuple(int(value) for value in version.split(".") if value.isdigit())
    if not version:
        return _item(
            "python", False, why="pb installs into a virtual environment, which needs Python's venv module.",
            fix=_package_line(family, "python3-venv"), admin=True, detail=f"{python} cannot create a virtual environment",
        )
    if parts < MIN_PYTHON:
        return _item(
            "python", False, why="pb needs Python 3.10 or newer.",
            fix="install Python 3.10 or newer", admin=True, detail=f"{python} is {version}",
        )
    return _item("python", True, why="pb and its relay run in a Python virtual environment.", detail=f"{python} {version}")


def _hashlib(probes: Probes, family: str, *, mac: bool) -> dict[str, Any]:
    usable, detail = probes.hashlib_state()
    if "libb2" in detail:
        fix = "brew install libb2" if mac else _package_line(family, "libb2-1" if family == "debian" else "libb2")
        admin = not mac
    else:
        fix = (
            "reinstall this Python so its `_blake2` module loads (pyenv: `pyenv install --force <version>`), "
            "or install pb with another Python"
        )
        admin = False
    return _item(
        "hashlib", usable,
        why="pb runs on Python's standard hashlib, which must build its BLAKE2 hashes.",
        fix=fix, admin=admin, detail=detail,
        without=(
            "Commands that do not use BLAKE2 can still succeed, but hashlib import prints blake2 tracebacks "
            "and operations that need BLAKE2 fail."
        ),
    )


def hashlib_prerequisite(probes: Probes | None = None) -> dict[str, Any]:
    """One diagnostic shared by status and the candidate-owned release smoke."""

    probes = probes or Probes()
    mac = probes.system() == "Darwin"
    return _hashlib(probes, "" if mac else _linux_family(probes.os_release()), mac=mac)


def _git(probes: Probes, family: str, *, mac: bool) -> dict[str, Any]:
    return _item(
        "git", bool(probes.which("git")), why="Agents clone the project's repositories.",
        fix="xcode-select --install" if mac else _package_line(family, "git"), admin=not mac,
    )


def _tmux(probes: Probes, family: str, *, mac: bool) -> dict[str, Any]:
    if mac:
        # Operator, 2026-09-27 (W304 finding 24): on a Mac the person is
        # usually at the machine, and a terminal tab is enough.
        return _item(
            "tmux", bool(probes.which("tmux")),
            why=(
                "Over ssh, each worker agent runs in its own tmux session, so it keeps running when the "
                "connection drops. At the machine, a terminal tab is enough."
            ),
            fix="brew install tmux",
            without="Agents run only while their terminal stays open.",
            recommended=True,
        )
    return _item(
        "tmux", bool(probes.which("tmux")),
        why="Each worker agent runs in its own tmux session, so it keeps running after you close ssh or the terminal.",
        fix=_package_line(family, "tmux"), admin=True,
        without="Agents run only while their terminal stays open.",
    )


def _gh(probes: Probes, family: str, *, mac: bool) -> dict[str, Any]:
    # W304 finding 23: deploy keys push branches; pull requests and review verdicts need gh.
    return _item(
        "gh", bool(probes.which("gh")),
        why=(
            "Agents open their pull requests and post review verdicts with gh, signed in with the GitHub "
            "identity the operator chose (add-a-worker-host step 7)."
        ),
        fix="brew install gh" if mac else _package_line(family, "gh"), admin=not mac,
        without="Agents push their branches, and the coordinator opens their pull requests.",
        recommended=True,
    )


def _linger(probes: Probes) -> dict[str, Any]:
    user = probes.user()
    answer = probes.run(["loginctl", "show-user", user, "--property=Linger", "--value"])
    if answer is None or answer.returncode != 0:
        # No session record yet (never logged in through logind) reads as no.
        found = False
    else:
        found = answer.stdout.strip().lower() == "yes"
    return _item(
        "linger", found,
        why="The relay is a systemd user service; linger keeps it running when you are not logged in.",
        fix=f"sudo loginctl enable-linger {user}", admin=True,
        without="The relay stops when your last session on this machine closes, and mail waits until you log in again.",
    )


def _systemd_user(probes: Probes) -> dict[str, Any]:
    answer = probes.run(["systemctl", "--user", "show-environment"])
    return _item(
        "systemd user manager", answer is not None and answer.returncode == 0,
        why="`pb relay-service install` installs the relay as a systemd user service.",
        fix="log in to this account once through ssh or the console, with linger on, so systemd starts your user manager",
        without="`pb relay-service install` cannot install the relay; `pb relay` still runs in the foreground.",
    )


def graphical_session_active(probes: Probes) -> bool:
    """True only when loginctl proves an active x11 or wayland session of this user's UID.

    Every loginctl call is the bounded probe runner; output and the number of
    sessions read are capped. Anything missing, failing or unclear is False:
    not proven, which is not a claim that the machine is headless.
    """

    try:
        uid = int(probes.uid())
    except (AttributeError, OSError, TypeError, ValueError):
        return False
    answer = probes.run(["loginctl", "show-user", str(uid), "-p", "Sessions", "--value"])
    if answer is None or answer.returncode != 0:
        return False
    sessions = [item for item in str(answer.stdout or "")[:LOGINCTL_OUTPUT_LIMIT].split() if item.isalnum()]
    for session in sessions[:LOGINCTL_SESSION_LIMIT]:
        shown = probes.run(["loginctl", "show-session", session, "-p", "Type", "-p", "Active", "-p", "User"])
        if shown is None or shown.returncode != 0:
            continue
        fields = dict(
            line.split("=", 1)
            for line in str(shown.stdout or "")[:LOGINCTL_OUTPUT_LIMIT].splitlines()
            if "=" in line
        )
        if (
            fields.get("Type", "").strip() in {"x11", "wayland"}
            and fields.get("Active", "").strip() == "yes"
            and fields.get("User", "").strip() == str(uid)
        ):
            return True
    return False


def _keyring(probes: Probes, family: str, *, mac: bool) -> dict[str, Any]:
    usable, detail = probes.keyring_state()
    if mac:
        fix = "unlock the login keychain (open Keychain Access, or sign in to this account on the Mac once)"
        admin = False
    elif "locked" in detail or "does not answer" in detail or "no default store" in detail:
        fix = KEYRING_DESKTOP_FIX if not usable and graphical_session_active(probes) else KEYRING_EITHER_FIX
        admin = False
    else:
        fix = _package_line(family, "gnome-keyring libsecret-1-0") if family == "debian" else _package_line(family, "gnome-keyring")
        admin = True
    return _item(
        "keyring", usable,
        why="Connection Hub keeps each agent's credential in the machine's password store, never in a file.",
        fix=fix, admin=admin, detail=detail,
        without="Agents cannot be authorized on this machine.",
    )


CERT_WARN_DAYS = 30
RENEW_COMMAND = "kdcube secrets backend host-vault renew"


def _certificate_days_left(path: Path, now: float) -> float | None:
    """Days until the certificate at ``path`` expires, or None when it is absent or unreadable."""
    try:
        # ssl._ssl._test_decode_cert is a private stdlib API (no public PEM decoder without a dependency); a Python
        # upgrade could remove it, and then this item reports "not readable" rather than failing pb status.
        decoded = ssl._ssl._test_decode_cert(str(path))  # noqa: SLF001 - stdlib PEM decoder; no key is read
        return (ssl.cert_time_to_seconds(decoded["notAfter"]) - now) / 86400
    except (OSError, KeyError, ValueError, ssl.SSLError):
        return None


def _host_vault_certificates(probes: Probes) -> dict[str, Any] | None:
    """The KDCube host-vault certificates of this machine's runtimes, read from the files only.

    Both expired on one day on a maintainer's host and the platform went down after a restart. Shown only when a
    runtime under ~/.kdcube/kdcube-runtime configures the host vault; never blocks (recommended)."""
    try:
        import yaml  # noqa: PLC0415 - a dependency of the client
    except ImportError:
        return None
    root = probes.home() / ".kdcube" / "kdcube-runtime"
    try:
        assemblies = sorted(root.glob("*/config/assembly.yaml"))
    except OSError:
        return None
    now = probes.now()
    lines: list[str] = []
    due: list[str] = []
    for assembly in assemblies:
        try:
            data = yaml.safe_load(assembly.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        vault = (((data.get("secrets") or {}).get("service") or {}).get("host_vault") or {}) if isinstance(data, dict) else {}
        if not isinstance(vault, dict) or not vault.get("identity_dir"):
            continue
        runtime = assembly.parent.parent
        certificates = [("client", Path(str(vault["identity_dir"])).expanduser() / "host-vault-client.crt")]
        home = (vault.get("local_service") or {}).get("home") if isinstance(vault.get("local_service"), dict) else None
        if home:
            certificates.append(("server", Path(str(home)).expanduser() / "tls" / "server.crt"))
        for name, path in certificates:
            days = _certificate_days_left(path, now)
            if days is None:
                lines.append(f"{runtime.name} {name}: not readable at {path}")
                due.append(str(runtime))
            elif days <= CERT_WARN_DAYS:
                lines.append(f"{runtime.name} {name}: {'expired' if days < 0 else f'expires in {days:.0f} days'}")
                due.append(str(runtime))
            else:
                lines.append(f"{runtime.name} {name}: {days:.0f} days left")
    if not lines:
        return None
    workdirs = sorted(set(due))
    return _item(
        "kdcube host-vault certificates", not workdirs,
        why="KDCube's host vault and the deployment trust each other by certificate; an expired one takes the "
            "secrets backend, and the platform with it, down at the next restart.",
        fix="; ".join(f"{RENEW_COMMAND} --workdir {w}" for w in workdirs),
        detail="; ".join(lines),
        recommended=True,
        without="The runtime keeps working until a certificate expires; then its secrets backend is unavailable.",
    )


def check_prerequisites(probes: Probes | None = None) -> dict[str, Any]:
    """Every prerequisite for this operating system, the missing ones first named."""

    probes = probes or Probes()
    system = probes.system()
    mac = system == "Darwin"
    family = "" if mac else _linux_family(probes.os_release())
    if mac:
        checked = [
            _python(probes, family),
            hashlib_prerequisite(probes),
            _git(probes, family, mac=True),
            _tmux(probes, family, mac=True),
            _gh(probes, family, mac=True),
            _keyring(probes, family, mac=True),
        ]
    elif system == "Linux":
        checked = [
            _python(probes, family),
            hashlib_prerequisite(probes),
            _git(probes, family, mac=False),
            _tmux(probes, family, mac=False),
            _gh(probes, family, mac=False),
            _linger(probes),
            _systemd_user(probes),
            _keyring(probes, family, mac=False),
        ]
    else:
        return {"schema": SCHEMA, "os": system, "ok": False, "missing": [], "checked": [],
                "note": f"{system} is not a supported worker host; use Linux or macOS."}
    vault_certificates = _host_vault_certificates(probes)
    if vault_certificates is not None:
        checked.append(vault_certificates)
    missing = [item["name"] for item in checked if not item["found"] and not item.get("recommended")]
    return {
        "schema": SCHEMA,
        "os": "macos" if mac else "linux",
        "ok": not missing,
        "missing": missing,
        "needs_admin": [item["name"] for item in checked if item["name"] in missing and item.get("needs_admin")],
        "recommended": [item["name"] for item in checked if not item["found"] and item.get("recommended")],
        "checked": checked,
    }


__all__ = ["ADMIN_NOTE", "KEYRING_UNLOCK_LINE", "Probes", "SCHEMA", "check_prerequisites", "hashlib_prerequisite", "hashlib_state"]
