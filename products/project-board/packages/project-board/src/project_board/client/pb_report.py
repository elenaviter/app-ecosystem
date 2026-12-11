"""W1199: what this machine's pb is, for the board's machine rows and its "a newer pb is available" notice.

The operator, about 01:00Z on 8 Dec 2026, through the coordinator: Mint and spark1 were on an old pb and nothing
showed it. The board half (kdcube/applications #1944) keeps what the relay reports per machine and never fetches
releases itself. This module builds that report, sent on every machine read (``machine.attachments.list``):

- ``pb_version``: the version running, zero-padded ``YYYY.MM.DD.HHMM``: the version of the code this relay runs, so a
  machine switched to a newer release whose relay hasn't restarted still shows the old one (claude-test's review: that
  quiet staleness is the case the operator met). The selected release fills in only when the running code names none.
- ``pb_build``: ``release`` (a published release), ``field`` (a build of a source commit, ``pb source use-code``) or
  ``source`` (a development checkout with no selection).
- ``pb_latest`` and ``pb_latest_checked_at``: the newest published release on the package index pip uses, read at
  most every :data:`CHECK_SECONDS` off the relay's loop. A failed read keeps the last answer.
- ``update_command``: only for a release behind the newest. It is the one line pb itself prints for an update,
  ``pb source use-release --expect-version <newest>``, so the board shows a line it knows. A field or source build
  gets none.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

LOGGER = logging.getLogger("project_board.relay.pb_report")

CHECK_SECONDS = 6 * 3600.0
# A failed read is asked again sooner than a good one, so a machine that started while the index was away soon
# shows the newest release (claude-test's review).
RETRY_SECONDS = 1800.0
_VERSION = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})\.(\d{1,4})$")
_REFRESHING = threading.Lock()


def padded(version: Any) -> str:
    """``2026.12.7.1612`` (pip's form) as ``2026.12.07.1612``; "" when it is not a release version."""

    match = _VERSION.match(str(version or "").strip())
    if not match:
        return ""
    year, month, day, clock = match.groups()
    return f"{year}.{int(month):02d}.{int(day):02d}.{int(clock):04d}"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_cache(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def refresh_latest(path: Path, *, fetch: Callable[[], Any] | None = None, clock: Callable[[], float] = time.time,
                   now: Callable[[], str] = _now) -> dict[str, Any]:
    """Read the newest published release and keep it in ``path``; a failure keeps the last answer and is logged."""

    if fetch is None:
        from .source_versions import published_versions

        def fetch() -> Any:
            return published_versions()

    try:
        _index, versions, yanked = fetch()
        newest = next((v for v in versions if v not in set(yanked or ()) and padded(v)), "")
    except Exception as exc:  # noqa: BLE001 - the index may be away; the last answer stays
        LOGGER.warning("Problem Board pb report outcome=failed code=pb_latest_unread error=%s", type(exc).__name__)
        cached = read_cache(path)
        cached["checked_epoch"] = clock() - CHECK_SECONDS + RETRY_SECONDS   # ask again after RETRY_SECONDS
        _write(path, cached)
        return cached
    value = {"latest": padded(newest), "checked_at": now(), "checked_epoch": clock()}
    _write(path, value)
    LOGGER.info("Problem Board pb report outcome=checked code=- latest=%s", value["latest"] or "none")
    return value


def _write(path: Path, value: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f".{path.name}.part")
        partial.write_text(json.dumps(dict(value)), encoding="utf-8")
        partial.replace(path)
    except OSError as exc:
        LOGGER.warning("Problem Board pb report outcome=failed code=pb_latest_unsaved error=%s", type(exc).__name__)


def refresh_soon(path: Path, *, clock: Callable[[], float] = time.time, fetch: Callable[[], Any] | None = None,
                 start: Callable[[Callable[[], None]], Any] | None = None) -> bool:
    """Start one background read of the newest release when the last is older than :data:`CHECK_SECONDS`."""

    cached = read_cache(path)
    if clock() - float(cached.get("checked_epoch") or 0) < CHECK_SECONDS:
        return False
    if not _REFRESHING.acquire(blocking=False):
        return False

    def run() -> None:
        try:
            refresh_latest(path, fetch=fetch, clock=clock)
        finally:
            _REFRESHING.release()

    (start or (lambda job: threading.Thread(target=job, name="pb-latest", daemon=True).start()))(run)
    return True


def unlock_command(*, system: str | None = None, user: str | None = None, host: str | None = None,
                   launcher: Path | None = None) -> str:
    """W1236: the one line a person runs from their own computer after this Linux machine restarted, to unlock its
    password store: ssh to it and run pb keyring unlock there, by the launcher's absolute path (a non-interactive ssh
    shell often has no ~/.local/bin on its PATH). "" off Linux, where no such unlock exists."""

    import getpass
    import platform
    import socket

    if (system or platform.system()) != "Linux":
        return ""
    try:
        login = user or getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name: no line
        return ""
    name = (host or socket.gethostname()).split(".")[0]
    pb = launcher or Path.home() / ".local" / "bin" / "pb"
    # Only the plain shape, never quoted: the person pastes this line on their own computer, and a quoted part could
    # carry an ssh option (-oProxyCommand runs a local command). A login, host or path outside these classes: no line.
    if not (_LOGIN.fullmatch(login or "") and _HOST.fullmatch(name or "") and _PATH.fullmatch(str(pb))):
        return ""
    return f"ssh -t {login}@{name} {pb} keyring unlock"


_LOGIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
_PATH = re.compile(r"/[A-Za-z0-9._/-]{1,200}")


def _reportable_unlock() -> str:
    """The line, only where it can work: headless (a desktop session refuses the unlock) and the launcher present."""

    from .prerequisites import Probes, graphical_session_active

    launcher = Path.home() / ".local" / "bin" / "pb"
    if not launcher.exists() or graphical_session_active(Probes()):
        return ""
    return unlock_command(launcher=launcher)


def report(selection: Mapping[str, Any] | None, *, running_version: str, cache_path: Path,
           refresh: Callable[[Path], Any] = refresh_soon) -> dict[str, str]:
    """The machine read's pb fields: what runs, what kind of build, the newest release and, when behind, the line."""

    refresh(cache_path)
    mode = str((selection or {}).get("mode") or "")
    if mode == "released":
        build, version = "release", padded(running_version) or padded((selection or {}).get("version"))
    elif mode == "snapshot":
        build, version = "field", padded(running_version)
    else:
        build, version = "source", padded(running_version)
    cached = read_cache(cache_path)
    latest = padded(cached.get("latest"))
    out = {"pb_build": build}
    if version:
        out["pb_version"] = version
    if latest:
        out["pb_latest"] = latest
        out["pb_latest_checked_at"] = str(cached.get("checked_at") or "")[:40]
    if build == "release" and version and latest and latest > version:
        out["update_command"] = f"pb source use-release --expect-version {latest}"
    unlock = _reportable_unlock()
    if unlock:
        out["unlock_command"] = unlock   # W1236: sent while unlocked, shown when the machine stops reaching the board
    return out


__all__ = ["CHECK_SECONDS", "padded", "refresh_latest", "refresh_soon", "report", "unlock_command"]
