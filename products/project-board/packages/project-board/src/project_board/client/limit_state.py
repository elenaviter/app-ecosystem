# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An agent's usage-limit state, read from the runtime itself (W26).

Silence already has a meaning on the board, unreachable, and using it for
"out of tokens" too made both useless. So the limit state is never inferred
from silence or from the shape of an error. It is read from what each runtime
writes about itself:

- **Codex** appends ``token_count`` events to the session's rollout file
  (``~/.codex/sessions/YYYY/MM/DD/rollout-<started>-<session-id>.jsonl``)
  whose ``payload.rate_limits`` carries the ``primary`` and ``secondary``
  windows (``used_percent``, ``window_minutes``, ``resets_at`` in epoch
  seconds), ``credits``, ``plan_type`` and ``rate_limit_reached_type``.
  Verified on codex-cli 0.151 and 0.154 files on 2026-09-23. Each snapshot
  belongs to one usage bucket (``limit_id``), and a turn that the provider
  refused for usage ends in ``task_complete`` with
  ``error.codex_error_info = usage_limit_exceeded`` (a Spark session,
  2026-09-29). The state reads every bucket and the newest turn outcome.
  A bounded native App Server account/rateLimits read can additionally prove
  early quota redemption without a model turn. Its registered account/session,
  bucket and freshness fences distinguish available capacity from receiving
  work; an old rollout does not overrule a newer authenticated measurement.
- **Claude Code** hands its status line command a JSON whose ``rate_limits``
  has ``five_hour`` and ``seven_day`` (``used_percentage``, ``resets_at`` in
  epoch seconds), and fires the ``StopFailure`` hook with matcher
  ``rate_limit`` when a turn ends on one (code.claude.com docs, statusline and
  hooks, 2.1.281). Both are commands the user's settings run, so a
  ``pb worker`` command receives them and records the state in the field.

The state is one small record on the session row, projected in the relay
heartbeat and shown on the worker's card. It reads ok only when the runtime
measured a window below its limit. A passed reset time ends a limit, and until
the runtime measures again the state reads unknown: a reset is a time, not a
measurement (W403).
"""

from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..contract.errors import DomainError
from .io import parse_utc

CODEX_SESSIONS_ROOT = Path("~/.codex/sessions")
CODEX_TAIL_BYTES = 256 * 1024

SOURCE_CODEX_ROLLOUT = "codex-rollout"
SOURCE_CLAUDE_STATUSLINE = "claude-code-statusline"
SOURCE_CLAUDE_STOP_FAILURE = "claude-code-stop-failure"

KIND_OK = "ok"
KIND_RATE_LIMITED = "rate_limited"
KIND_OUT_OF_TOKENS = "out_of_tokens"
KIND_UNKNOWN = "unknown"
# The session ended on an error that is neither a usage limit nor credits
# (authentication, an outage). ``reached`` names it, so the board can tell
# credits, limits, auth and outage apart (W26 acceptance 9).
KIND_STOPPED = "stopped"

LIMIT_STATE_KINDS = frozenset(
    {KIND_OK, KIND_RATE_LIMITED, KIND_OUT_OF_TOKENS, KIND_STOPPED, KIND_UNKNOWN}
)

# Claude Code ``StopFailure`` matcher values (code.claude.com hooks) that mean
# the session cannot continue. The procedure's settings snippet matches every
# one, and each maps to a kind below.
STOP_FAILURE_RATE_LIMITED = frozenset({"rate_limit"})
STOP_FAILURE_OUT_OF_TOKENS = frozenset({"billing_error", "account_on_hold"})
STOP_FAILURE_ERRORS: tuple[str, ...] = (
    "rate_limit",
    "billing_error",
    "account_on_hold",
    "authentication_failed",
    "oauth_org_not_allowed",
    "overloaded",
    "server_error",
)
_STOP_FAILURE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _utc(value: Any) -> str:
    """Epoch seconds or an ISO string as UTC ``YYYY-MM-DDTHH:MM:SSZ``, else empty."""

    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        try:
            return (
                datetime.fromtimestamp(float(value), tz=timezone.utc)
                .replace(microsecond=0)
                .strftime("%Y-%m-%dT%H:%M:%SZ")
            )
        except (OverflowError, OSError, ValueError):
            return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _percent(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def unknown_state(source: str, *, observed_at: str = "") -> dict[str, Any]:
    return {
        "kind": KIND_UNKNOWN,
        "source": source,
        "windows": [],
        "reached": "",
        "resets_at": "",
        "observed_at": _utc(observed_at),
    }


# --------------------------------------------------------------------------- Codex


def codex_rollout_path(
    session_id: str,
    *,
    sessions_root: Path | str | None = None,
) -> Path | None:
    """The rollout file of one Codex session, or None when none is on this host.

    Rollouts live three directories deep (year, month, day) and the file name
    ends with the session id, so the search is bounded to that layout.
    """

    clean = str(session_id or "").strip()
    if not clean:
        return None
    root = Path(sessions_root or CODEX_SESSIONS_ROOT).expanduser()
    if not root.is_dir():
        return None
    suffix = f"-{clean}.jsonl"
    newest: Path | None = None
    newest_mtime = -1.0
    for candidate in root.glob(f"*/*/*/rollout-*{suffix}"):
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            continue
        if mtime > newest_mtime:
            newest, newest_mtime = candidate, mtime
    return newest


def _tail_lines(path: Path, *, tail_bytes: int) -> Iterable[str]:
    """The last lines of a file, newest first, without reading the whole file."""

    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        start = max(0, size - tail_bytes)
        handle.seek(start)
        chunk = handle.read()
    text = chunk.decode("utf-8", errors="replace")
    lines = text.split("\n")
    if start > 0 and lines:
        lines = lines[1:]  # the first piece is a cut line
    for line in reversed(lines):
        if line.strip():
            yield line


def read_codex_rate_limits(
    path: Path | str,
    *,
    tail_bytes: int = CODEX_TAIL_BYTES,
) -> tuple[str, dict[str, Any]] | None:
    """The newest ``token_count.rate_limits`` in a rollout, with its timestamp."""

    file = Path(path)
    try:
        for line in _tail_lines(file, tail_bytes=tail_bytes):
            if '"token_count"' not in line or '"rate_limits"' not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            payload = record.get("payload") if isinstance(record, Mapping) else None
            if not isinstance(payload, Mapping) or payload.get("type") != "token_count":
                continue
            limits = payload.get("rate_limits")
            if isinstance(limits, Mapping):
                return str(record.get("timestamp") or ""), dict(limits)
    except OSError:
        return None
    return None


# A refusal Codex writes into ``task_complete.error.codex_error_info`` when the
# provider stops serving the session for its usage. On 2026-09-29 a Spark
# session recorded five of these while its newest usage bucket looked fine.
CODEX_USAGE_REFUSALS = {"usage_limit_exceeded": KIND_RATE_LIMITED}
# Snapshots without a ``limit_id`` (older codex-cli) are the main bucket.
CODEX_DEFAULT_BUCKET = "codex"


def read_codex_limit_evidence(
    path: Path | str,
    *,
    tail_bytes: int = CODEX_TAIL_BYTES,
) -> dict[str, Any] | None:
    """The newest usage snapshot per bucket and the newest turn outcome.

    Codex writes one ``token_count`` per usage bucket (``limit_id``, such as
    ``codex`` and ``premium``), so the newest snapshot of one bucket says
    nothing about another. A turn's outcome is ``task_complete``, with
    ``error.codex_error_info`` when the turn ended on an error.
    """

    buckets: dict[str, dict[str, Any]] = {}
    last_turn: dict[str, str] | None = None
    try:
        for line in _tail_lines(Path(path), tail_bytes=tail_bytes):
            is_usage = '"token_count"' in line and '"rate_limits"' in line
            is_turn = last_turn is None and '"task_complete"' in line
            if not (is_usage or is_turn):
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            payload = record.get("payload") if isinstance(record, Mapping) else None
            if not isinstance(payload, Mapping):
                continue
            timestamp = str(record.get("timestamp") or "")
            if payload.get("type") == "token_count" and isinstance(payload.get("rate_limits"), Mapping):
                limits = dict(payload["rate_limits"])
                bucket = str(limits.get("limit_id") or CODEX_DEFAULT_BUCKET)
                buckets.setdefault(bucket, {"observed_at": timestamp, "rate_limits": limits})
            elif payload.get("type") == "task_complete" and last_turn is None:
                error = payload.get("error")
                info = error.get("codex_error_info") if isinstance(error, Mapping) else ""
                last_turn = {"completed_at": timestamp, "error": str(info or "")}
    except OSError:
        return None
    if not buckets and last_turn is None:
        return None
    return {"buckets": buckets, "last_turn": last_turn}


def limit_state_from_codex_evidence(
    evidence: Mapping[str, Any],
    *,
    now: str = "",
) -> dict[str, Any]:
    """One limit state from every bucket and the newest turn outcome.

    A provider refusal on the newest turn holds until a later turn completes
    without one, and names the exhausted bucket's reset when a bucket is
    exhausted. Otherwise an exhausted bucket wins over a fine one, a measured
    bucket over an empty one, and an empty bucket never erases a known
    exhaustion (W403, 2026-09-29).
    """

    states: list[dict[str, Any]] = []
    # Each bucket as measured, before a passed reset turns it unknown: a
    # refusal is tied to the bucket that was exhausted when it happened.
    measured: list[dict[str, Any]] = []
    for bucket, snapshot in dict(evidence.get("buckets") or {}).items():
        state = limit_state_from_codex(
            snapshot.get("rate_limits"), observed_at=str(snapshot.get("observed_at") or "")
        )
        state["limit_id"] = bucket
        measured.append(dict(state))
        if now:
            state = limit_state_at(state, now=now) or state
        states.append(state)
    limited = sorted(
        (s for s in states if s["kind"] in (KIND_RATE_LIMITED, KIND_OUT_OF_TOKENS)),
        key=lambda s: str(s.get("resets_at") or ""),
        reverse=True,
    )
    turn = evidence.get("last_turn") if isinstance(evidence.get("last_turn"), Mapping) else None
    refusal = CODEX_USAGE_REFUSALS.get(str((turn or {}).get("error") or ""))
    if refusal:
        exhausted = limited[0] if limited else None
        refused_at = _utc(turn.get("completed_at"))
        cleared = [
            s for s in measured
            if s["kind"] in (KIND_RATE_LIMITED, KIND_OUT_OF_TOKENS)
            and refused_at
            and str(s.get("resets_at") or "") >= refused_at
            and now
            and str(s.get("resets_at") or "") <= _utc(now)
        ]
        # W390: when the refusal came from a bucket whose reset has since
        # passed, the refusal still stands (nothing served a turn), and
        # ``cleared_at`` names that reset. The relay may then push one wake,
        # the only way a turn can show whether the session is served again.
        cleared_at = (
            str(max(cleared, key=lambda s: str(s.get("resets_at") or ""))["resets_at"])
            if exhausted is None and cleared
            else ""
        )
        return {
            "kind": exhausted["kind"] if exhausted else refusal,
            "source": SOURCE_CODEX_ROLLOUT,
            "windows": list(exhausted["windows"]) if exhausted else [],
            "reached": exhausted["reached"] if exhausted else str(turn["error"]),
            "resets_at": exhausted["resets_at"] if exhausted else "",
            "observed_at": _utc(turn.get("completed_at")),
            "refusal": str(turn["error"]),
            "limit_id": exhausted["limit_id"] if exhausted else "",
            **({"cleared_at": cleared_at} if cleared_at else {}),
        }
    if limited:
        return limited[0]
    for kind in (KIND_OK, KIND_UNKNOWN):
        found = [s for s in states if s["kind"] == kind]
        if found:
            return max(found, key=lambda s: str(s.get("observed_at") or ""))
    return unknown_state(SOURCE_CODEX_ROLLOUT)


def limit_state_from_codex(
    rate_limits: Mapping[str, Any] | None,
    *,
    observed_at: str = "",
) -> dict[str, Any]:
    """Codex's own rate-limit snapshot as the board's limit state.

    ``rate_limit_reached_type`` names the window Codex says is exhausted. A
    window at or past 100 percent says the same without the name. Credits
    reaching a spend control is out of tokens rather than a window.
    """

    if not isinstance(rate_limits, Mapping):
        return unknown_state(SOURCE_CODEX_ROLLOUT, observed_at=observed_at)
    windows: list[dict[str, Any]] = []
    for name in ("primary", "secondary"):
        window = rate_limits.get(name)
        if not isinstance(window, Mapping):
            continue
        used = _percent(window.get("used_percent"))
        windows.append(
            {
                "name": name,
                "used_percent": used,
                "window_minutes": window.get("window_minutes"),
                "resets_at": _utc(window.get("resets_at")),
            }
        )
    reached = str(rate_limits.get("rate_limit_reached_type") or "").strip()
    measured = [window for window in windows if window["used_percent"] is not None]
    if not measured and not reached and not rate_limits.get("spend_control_reached"):
        # W403, 2026-09-29: a snapshot with no window measured nothing. The
        # Card showed it as a green ok for a session its provider had stopped.
        return unknown_state(SOURCE_CODEX_ROLLOUT, observed_at=observed_at)
    exhausted = [
        window for window in windows
        if window["used_percent"] is not None and window["used_percent"] >= 100
    ]
    kind = KIND_OK
    resets_at = ""
    if rate_limits.get("spend_control_reached"):
        kind = KIND_OUT_OF_TOKENS
        reached = reached or "credits"
    elif reached or exhausted:
        kind = KIND_RATE_LIMITED
        named = next((w for w in windows if w["name"] == reached), None)
        chosen = named or (exhausted[0] if exhausted else None)
        if chosen is not None:
            reached = reached or chosen["name"]
            resets_at = chosen["resets_at"]
    if kind == KIND_RATE_LIMITED and not resets_at:
        resets_at = min(
            (w["resets_at"] for w in windows if w["resets_at"]), default=""
        )
    return {
        "kind": kind,
        "source": SOURCE_CODEX_ROLLOUT,
        "windows": windows,
        "reached": reached,
        "resets_at": resets_at,
        "observed_at": _utc(observed_at),
        "plan_type": str(rate_limits.get("plan_type") or ""),
    }


def codex_limit_state(
    session_id: str,
    *,
    sessions_root: Path | str | None = None,
    now: str = "",
) -> dict[str, Any] | None:
    """The limit state of one Codex session on this host, or None without a rollout."""

    path = codex_rollout_path(session_id, sessions_root=sessions_root)
    if path is None:
        return None
    evidence = read_codex_limit_evidence(path)
    if evidence is None:
        return unknown_state(SOURCE_CODEX_ROLLOUT)
    return limit_state_from_codex_evidence(evidence, now=now)


# --------------------------------------------------------------------------- Claude Code


def limit_state_from_claude_statusline(
    payload: Mapping[str, Any] | None,
    *,
    observed_at: str = "",
) -> dict[str, Any]:
    """The status line JSON Claude Code hands its command, as the limit state.

    ``rate_limits`` is absent before the first API response and each window is
    dropped once its reset passes, so an absent object means "nothing to
    report", not "unlimited".
    """

    limits = payload.get("rate_limits") if isinstance(payload, Mapping) else None
    if not isinstance(limits, Mapping):
        return unknown_state(SOURCE_CLAUDE_STATUSLINE, observed_at=observed_at)
    windows: list[dict[str, Any]] = []
    for name in ("five_hour", "seven_day", "spend_limit"):
        window = limits.get(name)
        if not isinstance(window, Mapping):
            continue
        windows.append(
            {
                "name": name,
                "used_percent": _percent(window.get("used_percentage")),
                "window_minutes": {"five_hour": 300, "seven_day": 10080}.get(name),
                "resets_at": _utc(window.get("resets_at")),
            }
        )
    if not windows:
        # An empty object says nothing about any window: not reported, not fine.
        return unknown_state(SOURCE_CLAUDE_STATUSLINE, observed_at=observed_at)
    exhausted = [
        window for window in windows
        if window["used_percent"] is not None and window["used_percent"] >= 100
    ]
    kind = KIND_RATE_LIMITED if exhausted else KIND_OK
    reached = exhausted[0]["name"] if exhausted else ""
    return {
        "kind": kind,
        "source": SOURCE_CLAUDE_STATUSLINE,
        "windows": windows,
        "reached": reached,
        "resets_at": exhausted[0]["resets_at"] if exhausted else "",
        "observed_at": _utc(observed_at),
    }


def limit_state_from_claude_stop_failure(
    payload: Mapping[str, Any] | None,
    *,
    observed_at: str = "",
) -> dict[str, Any]:
    """A ``StopFailure`` hook payload: the turn ended on this error, now.

    ``rate_limit`` is rate limited, ``billing_error`` and ``account_on_hold``
    are out of tokens (out of credits: operator, 2026-09-23 23:05Z, "we had to
    know about this but we weren't"), and any other error is ``stopped`` under
    its own name. Only a payload with no error name reads ``unknown``. The hook
    carries no reset time, so ``resets_at`` stays empty until the status line
    reports a window.
    """

    error = ""
    if isinstance(payload, Mapping):
        error = str(payload.get("error") or payload.get("matcher") or "").strip().lower()
    if not _STOP_FAILURE_NAME.fullmatch(error):
        return unknown_state(SOURCE_CLAUDE_STOP_FAILURE, observed_at=observed_at)
    if error in STOP_FAILURE_RATE_LIMITED:
        kind = KIND_RATE_LIMITED
    elif error in STOP_FAILURE_OUT_OF_TOKENS:
        kind = KIND_OUT_OF_TOKENS
    else:
        kind = KIND_STOPPED
    return {
        "kind": kind,
        "source": SOURCE_CLAUDE_STOP_FAILURE,
        "windows": [],
        "reached": error,
        "resets_at": "",
        "observed_at": _utc(observed_at),
    }


# --------------------------------------------------------------------------- clearing


def limit_state_at(state: Mapping[str, Any] | None, *, now: str) -> dict[str, Any] | None:
    """The state as it stands at ``now``: a limit whose reset has passed reads unknown.

    Kept separate from the readers so a stale rollout (an agent that stopped
    writing) no longer holds the limit on the board once its window turns
    over. The reset ends the limit, but nothing measured the usage since, so
    the state is unknown until the runtime reports again, never ok (W403).
    """

    if not isinstance(state, Mapping):
        return None
    current = dict(state)
    resets_at = str(current.get("resets_at") or "")
    if current.get("kind") in (KIND_RATE_LIMITED, KIND_OUT_OF_TOKENS) and resets_at:
        if _utc(now) and resets_at <= _utc(now):
            current["kind"] = KIND_UNKNOWN
            current["cleared_at"] = resets_at
    return current


def wake_deferred_until(state: Mapping[str, Any] | None, *, now: str) -> str:
    """Until when a session wake waits, or empty when it does not wait.

    A wake to an agent that is out of tokens or rate limited only piles up
    turns it cannot take. It waits for the runtime's own reset time, and only
    when the runtime named one: a limit without a reset time is not a reason to
    withhold mail, because nobody could say when to stop withholding it.
    """

    current = limit_state_at(state, now=now)
    if not current or current.get("kind") not in (KIND_RATE_LIMITED, KIND_OUT_OF_TOKENS):
        return ""
    resets_at = str(current.get("resets_at") or "")
    return resets_at if resets_at and resets_at > _utc(now) else ""


# Claude Code names its windows; Codex reports minutes. Both read the same way.
_WINDOW_NAME_LABELS = {
    "five_hour": "5 h",
    "seven_day": "week",
    "seven_day_opus": "week (Opus)",
    "seven_day_sonnet": "week (Sonnet)",
}


def window_length_label(window: Mapping[str, Any]) -> str:
    """A window by its length, the way the operator reads it: `5 h`, `week`.

    The operator could not tell a rolling window from a weekly one while the
    board showed only a name or one number (W26, 2026-09-24).
    """

    try:
        minutes = int(window.get("window_minutes") or 0)
    except (TypeError, ValueError):
        minutes = 0
    if minutes > 0:
        if minutes % 10080 == 0:
            return "week" if minutes == 10080 else f"{minutes // 10080} weeks"
        if minutes >= 1440 and minutes % 1440 == 0:
            return f"{minutes // 1440} d"
        if minutes >= 60:
            return f"{round(minutes / 60)} h"
        return f"{minutes} min"
    name = str(window.get("name") or "")
    return _WINDOW_NAME_LABELS.get(name, name or "window")


def limit_windows_line(state: Mapping[str, Any] | None) -> str:
    """Every reported window with its length and use, nearest its limit first.

    `week 65% · 5 h 23%` for Claude Code, `week 20%` for Codex, which reports
    its weekly window as `primary`.
    """

    if not isinstance(state, Mapping):
        return ""
    windows = [
        window
        for window in state.get("windows") or []
        if isinstance(window, Mapping) and window.get("used_percent") is not None
    ]
    windows.sort(key=lambda window: -float(window["used_percent"]))
    return " · ".join(
        f"{window_length_label(window)} {round(float(window['used_percent']))}%"
        for window in windows
    )


def usage_windows_line(state: Mapping[str, Any] | None) -> str:
    """Every reported window with its use and when it resets (W351).

    `week 65% resets 09-29 10:00Z · 5 h 23% resets 09-26 23:00Z`, nearest its
    limit first, whatever the limit kind: a coordinator routes by these
    figures (the operator's per-pool caps), including for an agent that is
    already limited. Empty when no window carries a figure.
    """

    if not isinstance(state, Mapping):
        return ""
    windows = [
        window
        for window in state.get("windows") or []
        if isinstance(window, Mapping) and window.get("used_percent") is not None
    ]
    windows.sort(key=lambda window: -float(window["used_percent"]))
    parts = []
    for window in windows:
        resets = str(window.get("resets_at") or "")
        when = f" resets {resets[5:10]} {resets[11:16]}Z" if len(resets) >= 16 else ""
        parts.append(f"{window_length_label(window)} {round(float(window['used_percent']))}%{when}")
    return " · ".join(parts)


def _reached_label(state: Mapping[str, Any]) -> str:
    reached = str(state.get("reached") or "")
    for window in state.get("windows") or []:
        if isinstance(window, Mapping) and str(window.get("name") or "") == reached:
            return window_length_label(window)
    return _WINDOW_NAME_LABELS.get(reached, reached)


def limit_state_line(state: Mapping[str, Any] | None) -> str:
    """One short line for a status bar: what the limit is and when it resets."""

    if not isinstance(state, Mapping) or not state:
        return "limit unknown"
    kind = str(state.get("kind") or KIND_UNKNOWN)
    resets = str(state.get("resets_at") or "")
    when = f", resets {resets[11:16]}Z" if len(resets) >= 16 else ""
    reached = str(state.get("reached") or "")
    if kind == KIND_OUT_OF_TOKENS:
        detail = " (" + reached + ")" if reached in STOP_FAILURE_OUT_OF_TOKENS else ""
        return "out of tokens" + detail + when
    if kind == KIND_STOPPED:
        return "stopped (" + (reached or "error") + ")"
    if kind == KIND_RATE_LIMITED:
        window = _reached_label(state)
        detail = " (" + window + ")" if window else ""
        # W1074: the reading says whether paid credits could take over; say so when they cannot.
        credits = ", no paid credits" if state.get("credits_available") is False else ""
        return "rate limited" + detail + when + credits
    if kind == KIND_OK:
        if state.get("capacity_source") == "paid_credits":
            suffix = "; same-session receive pending" if reached == "capacity_available_receive_pending" else ""
            if reached == "capacity_available_receive_observed":
                suffix = "; receive observed, handling separate"
            return "paid credits available (included usage exhausted)" + suffix
        if reached == "capacity_available_receive_pending":
            return "capacity available; same-session receive pending"
        if reached == "capacity_available_receive_observed":
            return "capacity available; receive observed, handling separate"
        windows = limit_windows_line(state)
        return "usage ok (" + windows + ")" if windows else "usage ok"
    return "limit unknown"


def qualify_limit_state(
    state: Mapping[str, Any] | None,
    host_login: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """Name the host login a usage sample was read under, when that can be inferred (W310).

    The sample names the host's login only when the login file last changed
    before the sample was taken (whole seconds, so the same second does not
    count). A sample from before the host's last login keeps no account: a
    later login never relabels earlier usage. A sample that already names an
    account keeps it.

    This is inference from the host's login file, never proof of the account
    a running native session uses, and the sample says so with
    ``account_source`` ``host_login_file``. The board never counts it as the
    session's confirmed capacity.
    """

    if not isinstance(state, Mapping) or not state or state.get("account_id"):
        return state
    login = host_login if isinstance(host_login, Mapping) else {}
    account_id = str(login.get("account_id") or "").strip()
    changed_at = _utc(login.get("changed_at"))
    observed_at = _utc(state.get("observed_at"))
    if account_id and changed_at and observed_at and changed_at < observed_at:
        return {**state, "account_id": account_id, "account_source": "host_login_file"}
    return state


def session_with_limit_state(
    session: Mapping[str, Any],
    *,
    runtime_kind: str,
    runtime_session_id: str,
    now: str,
    sessions_root: Path | str | None = None,
    recorded: Mapping[str, Any] | None = None,
    use_credits: int | None = -1,
) -> dict[str, Any]:
    """The listener session row with the runtime's own limit state on it.

    Codex is read from its rollout and a newer native account observation on
    this host. Claude Code has no file of its
    own, so its state is what ``pb worker limit-state`` recorded from the status
    line or the ``StopFailure`` hook (``recorded``). A runtime that reports
    nothing leaves the row without the field, which the board reads as "not
    reported", never as "fine".
    """

    row = dict(session)
    state: Mapping[str, Any] | None = None
    kind = str(runtime_kind or "").strip().lower()
    if kind == "codex":
        try:
            state = codex_limit_state(runtime_session_id, sessions_root=sessions_root, now=now)
        except Exception:  # noqa: BLE001 - a rollout that cannot be read is no state, not a failed cycle
            state = None
        state = merge_codex_quota(state, recorded, runtime_session_id=runtime_session_id, now=now,
                                  use_credits=use_credits)
    elif isinstance(recorded, Mapping) and recorded:
        state = recorded
    current = limit_state_at(state, now=now)
    if current is not None:
        if (current.get("source") == "codex-app-server"
            and current.get("reached") == "capacity_available_receive_pending"):
            try:
                received = parse_utc(str(session.get("last_inbox_result_at") or ""))
                cleared = parse_utc(str(current.get("cleared_at") or ""))
                if received > cleared:
                    current["reached"] = "capacity_available_receive_observed"
            except DomainError:
                pass  # Missing/invalid receive evidence cannot establish handling.
        row["limit_state"] = current
    else:
        row.pop("limit_state", None)
    return row


def merge_codex_quota(
    rollout: Mapping[str, Any] | None, observation: Mapping[str, Any] | None,
    *, runtime_session_id: str, now: str, use_credits: int | None = -1,
) -> dict[str, Any] | None:
    """A newer authenticated read may clear old exhaustion, not prove handling.

    The local relay alone records these readings; the Claude status-line/prose
    path does not produce them. Partial, stale or other-session evidence cannot
    erase a known exhausted bucket. A later provider refusal wins again.
    """
    from .codex_quota import SOURCE_CODEX_APP_SERVER, QUOTA_FRESH_SECONDS, with_credit_policy

    previous = dict(rollout) if isinstance(rollout, Mapping) else None
    if not isinstance(observation, Mapping) or observation.get("source") != SOURCE_CODEX_APP_SERVER:
        return previous
    observed = _utc(observation.get("observed_at"))
    current_time = _utc(now)
    if (not observation.get("account_bound") or not observation.get("account_email_sha256")
        or observation.get("runtime_session_id") != runtime_session_id or not observed or not current_time
        or observed > current_time):
        return previous
    age = (datetime.fromisoformat(current_time.replace("Z", "+00:00"))
           - datetime.fromisoformat(observed.replace("Z", "+00:00"))).total_seconds()
    candidate = with_credit_policy(observation, use_credits)
    if previous and observed <= _utc(previous.get("observed_at")):
        # Included usage and paid-credit availability are different measures.
        # A newer usage-only 100% snapshot must not revoke still-fresh paid
        # capacity in this same bucket. A newer actual turn refusal still wins.
        windows = list(previous.get("windows") or [])
        if not (
            age <= QUOTA_FRESH_SECONDS
            and previous.get("source") == SOURCE_CODEX_ROLLOUT
            and previous.get("kind") == KIND_RATE_LIMITED
            and previous.get("reached") in {"primary", "secondary", "rate_limit_reached"}
            and not previous.get("refusal")
            and candidate.get("kind") == KIND_OK
            and candidate.get("capacity_source") == "paid_credits"
            and str(candidate.get("limit_id") or "codex") == str(previous.get("limit_id") or "codex")
            and any(isinstance(w, Mapping) and type(w.get("used_percent")) in (int, float)
                    and math.isfinite(w["used_percent"]) and w["used_percent"] >= 100 for w in windows)
        ):
            return previous
        # Preserve the newer included-usage figures instead of replacing them
        # with the credit reader's older copy of those windows.
        candidate["windows"] = windows
    if age > QUOTA_FRESH_SECONDS:
        # W1074: a measured exhaustion ends at its reset, not when the reading
        # ages. The relay refreshes only on the wake path, so an idle agent
        # that is out of usage would otherwise read "unknown" two minutes
        # after it was measured, and the board showed it as available.
        # Paid credits bought meanwhile show on the next reading.
        resets = str(candidate.get("resets_at") or "")
        if candidate.get("kind") in (KIND_RATE_LIMITED, KIND_OUT_OF_TOKENS) and resets and resets > current_time:
            return {**candidate, "reading_stale": True}
        # Do not resurrect an older exhausted rollout as if it were the latest
        # provider measurement. Stale positive capacity is unknown, not ok.
        return {**observation, "kind": KIND_UNKNOWN, "reached": "quota_read_stale", "resets_at": ""}
    if candidate.get("kind") == KIND_OK and previous:
        # The fresh read must actually measure the exhausted bucket/window.
        buckets = candidate.get("buckets") or {}
        bucket = str(previous.get("limit_id") or "codex")
        measured = buckets.get(bucket) if isinstance(buckets, Mapping) else None
        if previous.get("kind") in (KIND_RATE_LIMITED, KIND_OUT_OF_TOKENS):
            if not isinstance(measured, Mapping) or measured.get("kind") != KIND_OK:
                return previous
            windows = list(measured.get("windows") or [])
            needed = [w for w in previous.get("windows") or []
                      if w.get("used_percent") is not None and w["used_percent"] >= 100]
            if not needed:
                needed = [{"name": "primary"}, {"name": "secondary"}]
            for exhausted in ([] if measured.get("capacity_source") == "paid_credits" else needed):
                duration = exhausted.get("window_minutes")
                covered = [w for w in windows if (
                    w.get("window_minutes") == duration if duration is not None
                    else w.get("name") == exhausted.get("name"))]
                # The provider may move the weekly window between primary
                # and secondary. Its period, when known, is the identity;
                # a healthy five-hour window cannot stand in for the week.
                if not covered or any(w.get("used_percent") is None or w["used_percent"] >= 100 for w in covered):
                    return previous
        if previous.get("refusal"):
            refused_at = str(previous.get("refused_at") or previous.get("observed_at") or "")
            candidate.update(refusal=previous["refusal"], refused_at=refused_at,
                             cleared_at=observed, reached="capacity_available_receive_pending")
    if candidate.get("kind") not in (KIND_OK, KIND_RATE_LIMITED, KIND_OUT_OF_TOKENS):
        return previous
    return candidate


__all__ = [
    "CODEX_SESSIONS_ROOT",
    "KIND_OK",
    "KIND_OUT_OF_TOKENS",
    "KIND_RATE_LIMITED",
    "KIND_UNKNOWN",
    "LIMIT_STATE_KINDS",
    "SOURCE_CLAUDE_STATUSLINE",
    "SOURCE_CLAUDE_STOP_FAILURE",
    "SOURCE_CODEX_ROLLOUT",
    "CODEX_USAGE_REFUSALS",
    "codex_limit_state",
    "codex_rollout_path",
    "limit_state_at",
    "limit_state_from_claude_statusline",
    "limit_state_from_claude_stop_failure",
    "limit_state_from_codex",
    "limit_state_line",
    "read_codex_limit_evidence",
    "qualify_limit_state",
    "read_codex_rate_limits",
    "limit_state_from_codex_evidence",
    "session_with_limit_state",
    "unknown_state",
    "usage_windows_line",
    "wake_deferred_until",
]
