"""W1200: a machine updates its own pb when its owner presses Update on the board, with no terminal.

The coordinator's decision of 8 Dec 2026 04:02Z (W1200; the operator can change any of it): (a) the machine's owner
presses Update; (b) rollback is automatic within 3 minutes, and Roll back stays on the machine for a day; (c) the
button says Update and asks once, naming the minute agents on that machine wait; (d) Update all moves every machine
of the person's that is behind.

The board lists the request in the machine read's ``agent_requests`` as ``{"action": "update_pb", "request_id",
"target_version", "mode": "update"|"rollback"}``, for the machine owner's Card only, and tells the agents on that
machine before and after (the board half). This module is the machine's half:

- :func:`check` refuses, with a code, what this machine must not do: a field or source build (``pb_update_not_on_release``),
  a relay no service manager would restart (``pb_update_needs_service``), a version that isn't the newest published
  (``pb_update_version_mismatch``), the version it already runs (``pb_update_already_current``), a rollback to a
  version it didn't come from (``pb_update_rollback_unknown``), or a request it already took (``pb_update_seen``).
- :func:`start` records the request and starts a helper outside the relay, which survives the relay's own restart
  (on a systemd service, in a transient scope of its own, as W1217's tmux server does; on macOS, a new session).
- The helper (``python -m project_board.client.pb_update``) runs the line a person would type, ``pb source use-release
  --expect-version <version>``: it installs the release, restarts the relay services, checks they start within
  :data:`WAIT_SECONDS`, and puts the previous release back by itself when they don't. The outcome goes into the state
  file, and every machine read reports it (:func:`report_fields`), so the board clears the notice or says why not.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

LOGGER = logging.getLogger("project_board.relay.pb_update")

ACTION = "update_pb"
STATE_FILE = "pb-update.json"
WAIT_SECONDS = 180          # (b) the new relay starts within 3 minutes, or the previous release comes back
HELPER_TIMEOUT_SECONDS = 20 * 60
ROLLBACK_KEEP_SECONDS = 24 * 3600
_REQUEST = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def state_path(config_dir: str | Path) -> Path:
    return Path(config_dir) / STATE_FILE


def read_state(config_dir: str | Path) -> dict[str, Any]:
    try:
        value = json.loads(state_path(config_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_state(config_dir: str | Path, value: Mapping[str, Any]) -> None:
    path = state_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.{os.getpid()}")
    partial.write_text(json.dumps(dict(value), sort_keys=True), encoding="utf-8")
    os.replace(partial, path)


def service_managed(config_path: str | Path, *, environ: Mapping[str, str] | None = None,
                    cgroup: Callable[[], str] | None = None, system: str | None = None) -> bool:
    """Whether this relay runs as its own installed relay service, which use-release restarts (claude-test's review of
    #1334: INVOCATION_ID and XPC_SERVICE_NAME are set in desktop terminals too, so neither proves it): on Linux, this
    process's systemd cgroup is the relay's unit; on macOS, launchd's XPC_SERVICE_NAME is the relay's job label."""

    import platform

    from .relay_service import _service_suffix

    try:
        suffix = _service_suffix(Path(config_path).expanduser().resolve())
    except Exception:  # noqa: BLE001 - an unreadable config: not provably a service
        return False
    kind = str(system or platform.system())
    if kind == "Linux":
        if cgroup is None:
            from .machine_agents import _own_service_cgroup as cgroup
        return str(cgroup() or "").endswith(f"/kdcube-problem-board-relay-{suffix}.service")
    if kind == "Darwin":
        env = os.environ if environ is None else environ
        return str(env.get("XPC_SERVICE_NAME") or "") == f"tech.kdcube.problem-board.relay.{suffix}"
    return False


def check(item: Mapping[str, Any], *, report: Mapping[str, Any], state: Mapping[str, Any], managed: bool) -> str:
    """The code this request is refused with, or "" when the machine takes it. ``state`` is the state file: the last
    request's own keys, and the last finished update under ``last_update`` (what Roll back goes back from)."""

    from .pb_report import padded

    request = str(item.get("request_id") or "")
    if not _REQUEST.fullmatch(request):
        return "pb_update_request_invalid"
    if request == str(state.get("request_id") or ""):
        return "pb_update_seen"
    target = padded(item.get("target_version"))
    mode = str(item.get("mode") or "update")
    if not target or mode not in ("update", "rollback"):
        return "pb_update_request_invalid"
    if str(report.get("pb_build") or "") != "release":
        return "pb_update_not_on_release"
    if not managed:
        return "pb_update_needs_service"
    running = padded(report.get("pb_version"))
    if target == running:
        return "pb_update_already_current"
    if mode == "rollback":
        last = state.get("last_update") if isinstance(state.get("last_update"), Mapping) else {}
        came_from = padded(last.get("previous"))
        if not came_from or target != came_from or not _within(str(last.get("finished_at") or ""), ROLLBACK_KEEP_SECONDS):
            return "pb_update_rollback_unknown"
        return ""
    if target != padded(report.get("pb_latest")):
        return "pb_update_version_mismatch"
    return ""


def _within(stamp: str, seconds: float) -> bool:
    try:
        then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - then).total_seconds() <= seconds


def helper_argv(config_dir: str | Path, request: str, target: str, previous: str, mode: str, *,
                scope: Callable[[Sequence[str]], list[str]] | None = None) -> list[str]:
    argv = [sys.executable, "-m", "project_board.client.pb_update", "--config-dir", str(config_dir),
            "--request-id", request, "--target", target, "--previous", previous, "--mode", mode]
    return scope(argv) if scope is not None else argv


def _scoped(argv: Sequence[str]) -> list[str]:
    """On a systemd service, a transient scope of its own, so stopping the relay's unit never stops the helper (the
    unit's KillMode=control-group would; W1217 found it with tmux). Elsewhere, unchanged."""

    from . import machine_agents

    tmux = machine_agents.Tmux()
    return tmux._scoped(argv, "update")


def start(item: Mapping[str, Any], *, config_dir: str | Path, report: Mapping[str, Any], config_path: str | Path,
          spawn: Callable[..., Any] = subprocess.Popen, scope: Callable[[Sequence[str]], list[str]] = _scoped,
          managed: Callable[[str | Path], bool] = service_managed,
          cgroup: Callable[[], str] | None = None) -> str:
    """Record the request and start the helper; returns "" or the code it was refused with (logged either way)."""

    from .pb_report import padded

    state = read_state(config_dir)
    request = str(item.get("request_id") or "")
    code = check(item, report=report, state=state, managed=managed(config_path))
    if code == "pb_update_seen":
        return code
    target, mode = padded(item.get("target_version")), str(item.get("mode") or "update")
    previous = padded(report.get("pb_version"))
    argv = helper_argv(config_dir, request, target, previous, mode)
    scoped = scope(argv)
    if not code and scoped == argv:
        if cgroup is None:
            from .machine_agents import _own_service_cgroup as cgroup
        if cgroup():
            # claude-test's review of #1334: inside the relay's unit with no scope of its own, the helper would be
            # stopped with the relay, mid-switch; refuse rather than leave the machine half switched
            code = "pb_update_needs_scope"
    if code:
        write_state(config_dir, {**_kept(state), "request_id": request, "target": target, "mode": mode,
                                 "state": "refused", "code": code, "finished_at": _now()})
        LOGGER.warning("Problem Board pb update outcome=refused code=%s request=%s target=%s", code, request[-12:], target)
        return code
    write_state(config_dir, {**_kept(state), "request_id": request, "target": target, "previous": previous,
                             "mode": mode, "state": "started", "code": "", "started_at": _now()})
    try:
        spawn(scoped, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True)
    except OSError as exc:
        write_state(config_dir, {**_kept(state), "request_id": request, "target": target, "previous": previous,
                                 "mode": mode, "state": "failed", "code": "pb_update_helper_unstarted",
                                 "finished_at": _now()})
        LOGGER.warning("Problem Board pb update outcome=failed code=pb_update_helper_unstarted request=%s error=%s",
                       request[-12:], type(exc).__name__)
        return "pb_update_helper_unstarted"
    LOGGER.info("Problem Board pb update outcome=started code=- request=%s from=%s to=%s mode=%s", request[-12:],
                previous, target, mode)
    return ""


def _kept(state: Mapping[str, Any]) -> dict[str, Any]:
    """What every later write keeps: the last finished update, whole (claude-test's review of #1334: a refused second
    Update erased Roll back)."""

    last = state.get("last_update")
    return {"last_update": dict(last)} if isinstance(last, Mapping) and last else {}


def report_fields(config_dir: str | Path) -> dict[str, str]:
    """What every machine read says of the last update: request, state, code, and the version a rollback goes to."""

    state = read_state(config_dir)
    if not state.get("request_id"):
        return {}
    out = {"pb_update_request": str(state.get("request_id") or ""), "pb_update_state": str(state.get("state") or ""),
           "pb_update_code": str(state.get("code") or "")}
    last = state.get("last_update") if isinstance(state.get("last_update"), Mapping) else {}
    if last.get("previous") and _within(str(last.get("finished_at") or ""), ROLLBACK_KEEP_SECONDS):
        out["pb_rollback_version"] = str(last.get("previous") or "")
    return out


def run(config_dir: str, request: str, target: str, previous: str, mode: str, *,
        pb: str | None = None, runner: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    """The helper: the update a person would type, its outcome into the state file."""

    if pb is None:
        from .release_install import active_pb, default_release_root

        pb = str(active_pb(default_release_root()))
    kept = _kept(read_state(config_dir))
    base = {**kept, "request_id": request, "target": target, "previous": previous, "mode": mode, "started_at": _now()}
    try:
        # --format json: the envelope this reads, whatever PB_FORMAT the service's environment carries (the review's nit)
        done = runner([pb, "--format", "json", "source", "use-release", "--expect-version", target, "--wait-seconds",
                       str(WAIT_SECONDS)], capture_output=True, text=True, timeout=HELPER_TIMEOUT_SECONDS,
                      stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        value = {**base, "state": "failed", "code": "pb_update_timeout", "finished_at": _now()}
        write_state(config_dir, value)
        return value
    except OSError:
        value = {**base, "state": "failed", "code": "pb_update_unrunnable", "finished_at": _now()}
        write_state(config_dir, value)
        return value
    code = ""
    # pb prints a success's envelope on stdout and a refusal's on stderr (cli.main, json form)
    answer = _envelope(done.stdout) or _envelope(done.stderr)
    error = answer.get("error") if isinstance(answer, Mapping) and isinstance(answer.get("error"), Mapping) else {}
    result = answer.get("result") if isinstance(answer, Mapping) and isinstance(answer.get("result"), Mapping) else {}
    if done.returncode == 0 and result.get("relay_restart_required"):
        # selected, but no installed service restarted the relay: it still runs the old version (the review's point 2)
        state, code = "failed", "pb_update_restart_required"
    elif done.returncode == 0:
        state = "updated"
    else:
        code = str(error.get("code") or "pb_update_failed")
        # use-release puts the previous release back by itself when the new relay doesn't start (rollback details)
        details = error.get("details") if isinstance(error.get("details"), Mapping) else {}
        state = "rolled_back" if details.get("rollback") else "failed"
    value = {**base, "state": state, "code": code, "finished_at": _now()}
    if state == "updated" and mode == "update":
        value["last_update"] = {"previous": previous, "target": target, "finished_at": value["finished_at"]}
    elif state == "updated":
        # a finished Roll back offers no Roll back to the newer version (claude-test's nit on #1334)
        value.pop("last_update", None)
    write_state(config_dir, value)
    return value


def _envelope(text: str | None) -> dict[str, Any]:
    """pb's JSON envelope in ``text``: the whole text, else its last line that is one (logs may come before)."""

    for candidate in [str(text or "").strip(), *reversed(str(text or "").strip().splitlines())]:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict) and "ok" in value:
            return value
    return {}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="project_board.client.pb_update")
    for flag in ("--config-dir", "--request-id", "--target", "--previous", "--mode"):
        parser.add_argument(flag, required=True)
    args = parser.parse_args(argv)
    time.sleep(1)   # the relay answers the machine read before its own restart begins
    value = run(args.config_dir, args.request_id, args.target, args.previous, args.mode)
    return 0 if value.get("state") == "updated" else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["ACTION", "STATE_FILE", "WAIT_SECONDS", "check", "read_state", "report_fields", "run", "service_managed",
           "start", "write_state"]
