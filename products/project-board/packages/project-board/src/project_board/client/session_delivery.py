from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .codex_queue import (
    CodexQueueProtocolError,
    PROBLEM_BOARD_WAKE_PREFIX,
    reconcile_problem_board_wakes,
)
from .host_config import WorkerChannelConfig


CODEX_QUEUE_ADAPTER = "codex-queue"
SESSION_WATCH_ADAPTER = "session-owned-watch"
_QUEUE_SUCCESS = re.compile(
    r"^Queued message (?P<submission_id>\S+) for thread (?P<thread_id>\S+)\.$"
)


def delivery_adapter(runtime_kind: str) -> str:
    return CODEX_QUEUE_ADAPTER if runtime_kind == "codex" else SESSION_WATCH_ADAPTER


def _codex_executable() -> Path | None:
    candidates = [
        "/usr/local/bin/codex",
        "/opt/homebrew/bin/codex",
        str(Path.home() / ".local" / "node" / "bin" / "codex"),
        str(Path.home() / ".local" / "bin" / "codex"),
        shutil.which("codex"),
    ]
    for value in candidates:
        if not value:
            continue
        path = Path(value).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


_THREAD_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _codex_homes() -> list[Path]:
    """The Codex homes on this machine, in the order a thread is looked for: the relay's own (``CODEX_HOME`` or
    ``~/.codex``), then each per-account home under ``~/.codex-accounts``, never a link: neither the account root
    itself (as ``codex_profile.known_home`` refuses it) nor one of its homes."""

    from . import codex_profile

    home = Path.home()
    homes = [Path(os.environ.get(codex_profile.HOME_ENV) or home / codex_profile.DEFAULT_HOME_NAME)]
    root = codex_profile.profile_root(home)
    if root.is_symlink():
        return homes
    try:
        homes.extend(sorted(path for path in root.iterdir() if path.is_dir() and not path.is_symlink()))
    except OSError:
        pass
    return list(dict.fromkeys(homes))


def _thread_home(thread_id: str) -> Path | None:
    """The Codex home that holds this thread's session, found by its rollout file, or None.

    An agent started on a per-account home (the board's Run sets ``CODEX_HOME`` to ``~/.codex-accounts/<email>``)
    keeps its thread there; ``codex queue`` and ``codex app-server`` run anywhere else cannot find it and every wake
    fails with ``codex_app_server_request_failed``."""

    if not _THREAD_ID.fullmatch(str(thread_id or "")):
        return None
    for home in _codex_homes():
        try:
            if next((home / "sessions").glob(f"*/*/*/rollout-*-{thread_id}.jsonl"), None) is not None:
                return home
        except OSError:
            continue
    return None


def _command_environment(executable: Path, thread_id: str = "") -> dict[str, str]:
    """Give an npm-installed Codex shim its sibling runtime under launchd, and the Codex home of the thread it acts on."""

    environment = os.environ.copy()
    thread_home = _thread_home(thread_id) if thread_id else None
    if thread_home is not None:
        environment["CODEX_HOME"] = str(thread_home)
    path_entries = [str(executable.parent)]
    for candidate in (Path("/usr/local/bin"), Path("/opt/homebrew/bin")):
        if (candidate / "node").is_file():
            path_entries.append(str(candidate))
    path_entries.extend(
        value for value in environment.get("PATH", "").split(os.pathsep) if value
    )
    environment["PATH"] = os.pathsep.join(dict.fromkeys(path_entries))
    return environment


# Events that start a model turn where the runtime allows one (W304 finding 24):
# addressed input, and this session's own approval, which an agent otherwise
# never learns of until someone types into it.
WAKE_EVENT_KINDS = frozenset({"input.available", "control_plane.connected"})


def notify_agent_session(
    channel: WorkerChannelConfig,
    *,
    event_kind: str,
    wake_id: str = "",
    wake_provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Queue a standard inbox-check instruction; never start a model."""

    adapter = delivery_adapter(channel.runtime_kind)
    if event_kind not in WAKE_EVENT_KINDS:
        return {
            "adapter": adapter,
            "state": "awaiting_input" if adapter == CODEX_QUEUE_ADAPTER else "session_owned",
            "event_kind": event_kind,
            "delivered": False,
            "reason": "status_event_does_not_wake_model",
        }
    if adapter != CODEX_QUEUE_ADAPTER:
        return {
            "adapter": adapter,
            "state": "session_owned",
            "event_kind": event_kind,
            "delivered": False,
            "reason": "runtime_has_no_supported_local_queue",
        }
    executable = _codex_executable()
    if executable is None:
        return {
            "adapter": adapter,
            "state": "unavailable",
            "event_kind": event_kind,
            "delivered": False,
            "reason": "codex_command_not_found",
        }
    receive_command = "pb worker receive"
    if wake_id:
        receive_command = f"{receive_command} --wake-id {wake_id}"
    provenance = dict(wake_provenance or {})
    provenance_line = (
        "Wake provenance: "
        f"id={wake_id or '(legacy)'}; "
        f"created_at={provenance.get('created_at') or '(unknown)'}; "
        f"first_attempt_at={provenance.get('first_attempt_at') or '(unknown)'}; "
        f"attempt={provenance.get('attempt') or 1}; "
        f"host={provenance.get('host_id') or '(unknown)'}; "
        f"relay={provenance.get('relay_id') or '(unknown)'}; "
        f"process={provenance.get('process_id') or '(unknown)'}; "
        f"attempted_at={provenance.get('attempted_at') or '(unknown)'}"
    )
    reason_line = (
        "Problem Board authorized this already-running session; its Card is "
        "active. "
        if event_kind == "control_plane.connected"
        else "Problem Board has addressed input for this already-running session. "
    )
    message = (
        f"{PROBLEM_BOARD_WAKE_PREFIX} "
        f"{reason_line}"
        f"{provenance_line}. "
        f"Run `{receive_command}` now, handle each returned item, and settle every "
        "lease exactly once. This instruction contains no task body; read it only "
        "from your machine-local worker inbox."
        # W563, coordinator 2026-10-05 23:52 UTC: a session held for a host
        # window was still told to receive, so each wake delivered old mail.
        + (
            f" If you are held for a host window, run `pb worker wake-ack --wake-id {wake_id}` "
            "instead and find the window's mail with `pb worker inbox`."
            if wake_id
            else ""
        )
    )
    return_signals = provenance.get("return_reconciliation") or []
    if return_signals:
        message += (
            " Return reconciliation is required before executing queued actions. "
            "Read the receive signal, inventory requests and elapsed deadlines, "
            "check current authority, and ask the current coordinator for one current "
            "resume list. Wait for its explicit decision; silence never confirms. "
            "Read-only inspection and current reconciliation/control mail may continue."
        )
    try:
        completed = subprocess.run(
            [
                str(executable),
                "queue",
                "--thread",
                channel.runtime_session_id,
                "--message",
                message,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
            env=_command_environment(executable, channel.runtime_session_id),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "adapter": adapter,
            "state": "unreachable",
            "event_kind": event_kind,
            "delivered": False,
            "reason": type(exc).__name__,
        }
    if completed.returncode != 0:
        failed = {
            "adapter": adapter,
            "state": "unreachable",
            "event_kind": event_kind,
            "delivered": False,
            "reason": "codex_queue_failed",
            "returncode": completed.returncode,
        }
        # A nonzero exit does not prove the prompt was not admitted. When the
        # queue printed its admission line for this thread, keep that
        # identity so the caller can reconcile instead of submitting again.
        admitted = _QUEUE_SUCCESS.fullmatch(str(getattr(completed, "stdout", "") or "").strip())
        if admitted and admitted.group("thread_id") == channel.runtime_session_id:
            failed["queued_submission_id"] = admitted.group("submission_id")
            failed["admission_seen"] = True
        return failed
    result = {
        "adapter": adapter,
        "state": "attached",
        "event_kind": event_kind,
        "delivered": True,
        "wake_provenance": provenance,
    }
    stdout = str(getattr(completed, "stdout", "") or "").strip()
    match = _QUEUE_SUCCESS.fullmatch(stdout)
    if match and match.group("thread_id") == channel.runtime_session_id:
        result["queued_submission_id"] = match.group("submission_id")
        result["queue_identity_state"] = "recorded"
    else:
        # Queue acceptance is still authoritative. Reconciliation can recover
        # the identity from the wake marker if this Codex version changes its
        # human-readable success line.
        result["queue_identity_state"] = "recoverable"
    return result


def reconcile_agent_session_queue(
    channel: WorkerChannelConfig,
    *,
    expected_wake_id: str = "",
    expected_submission_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Reconcile PB's wake record with the native Codex queue."""

    adapter = delivery_adapter(channel.runtime_kind)
    if adapter != CODEX_QUEUE_ADAPTER:
        return {
            "adapter": adapter,
            "state": "session_owned",
            "reconciled": True,
            "expected_wake_id": expected_wake_id,
        }
    executable = _codex_executable()
    if executable is None:
        return {
            "adapter": adapter,
            "state": "unavailable",
            "reconciled": False,
            "expected_wake_id": expected_wake_id,
            "reason": "codex_command_not_found",
        }
    try:
        return reconcile_problem_board_wakes(
            executable,
            environment=_command_environment(executable, channel.runtime_session_id),
            thread_id=channel.runtime_session_id,
            expected_wake_id=expected_wake_id,
            expected_submission_ids=expected_submission_ids,
        )
    except CodexQueueProtocolError as exc:
        return {
            "adapter": adapter,
            "state": "unreachable",
            "reconciled": False,
            "expected_wake_id": expected_wake_id,
            "reason": exc.reason,
            "detail": exc.detail,
        }


__all__ = [
    "CODEX_QUEUE_ADAPTER",
    "SESSION_WATCH_ADAPTER",
    "delivery_adapter",
    "notify_agent_session",
    "reconcile_agent_session_queue",
]
