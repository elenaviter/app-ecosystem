"""Notification-only event stream for a Claude Code worker watch."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from project_board.contract.errors import DomainError

from .local_wake import WorkerWakeListener
from .session import probe_worker_input
from .store import SharedFieldStore

_LOG = logging.getLogger(__name__)
# What a channel_down event carries from the channel's refusal: no message text, which says the same in a sentence.
_CHANNEL_EVENT_KEYS = ("state", "code", "reason", "attempts", "next_attempt_at", "attempt_in_progress", "who_acts")


def _availability(
    result: dict[str, Any], quiet: frozenset[str] = frozenset()
) -> tuple[tuple[str, ...], dict[str, Any]]:
    # W563 (Q2): a notice that needs no action does not change the wake
    # signature, so it alone starts no turn; it is still counted as pending.
    pending_refs = tuple(
        str(item) for item in result.get("pending_refs") or [] if str(item) not in quiet
    )
    held_refs = tuple(str(item) for item in result.get("held_lease_refs") or [])
    held_count = int(result.get("held_lease_count") or 0)
    signals = tuple(
        json.dumps(item, sort_keys=True) for item in result.get("signals") or []
    )
    held_signature = (f"held:{held_count}",) if held_count else ()
    signature = pending_refs + held_refs + held_signature + signals
    event = {
        "event": "problem_board.inbox_available",
        "pending_count": int(result.get("pending_count") or 0),
        "quiet_pending_count": len(quiet & set(str(item) for item in result.get("pending_refs") or [])),
        "held_lease_count": held_count,
        "signals": list(result.get("signals") or []),
        "instruction": str(result.get("instruction") or ""),
    }
    return signature, event


def worker_watch_events(
    field: SharedFieldStore,
    *,
    worker_name: str,
    check_interval_seconds: int,
    coalesce_seconds: float,
    channel_check: Callable[[], Mapping[str, Any] | None] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield availability while local writes wake probes ahead of the timer.

    ``channel_check`` returns why this session's channel can't carry new mail, or ``None`` while it can. The watch
    yields ``problem_board.channel_down`` once when the channel goes down (or is down when the watch starts) and
    ``problem_board.channel_restored`` once when it is back (W1423): a quiet watch on a down channel looked like an
    empty inbox for five hours on 12 Dec 2026. The relay's retries move ``next_attempt_at`` each time; only a change of
    state, code or reason is a new event.
    """

    interval = max(5, min(int(check_interval_seconds), 300))
    coalesce = max(0.0, min(float(coalesce_seconds), 5.0))
    last_signature: tuple[str, ...] = ()
    # W563: whether a pending message is quiet changes only with the backlog
    # mark or a wake deferral, so each one is classified once per mark, reading only its own
    # file (review of PR 535).
    classified: dict[str, bool] = {}
    classified_mark = [""]

    def quiet_now(result: dict[str, Any]) -> frozenset[str]:
        mark = field.quiet_token(worker_name)
        if mark != classified_mark[0]:
            classified.clear()
            classified_mark[0] = mark
        pending = [str(item) for item in result.get("pending_refs") or []]
        new = [ref for ref in pending if ref not in classified]
        if new:
            found = field.quiet_mail_refs(worker_name, refs=new)
            classified.update({ref: ref in found for ref in new})
        current = set(pending)
        for ref in [ref for ref in classified if ref not in current]:
            del classified[ref]
        return frozenset(ref for ref in pending if classified.get(ref))

    failure_signature = ""
    failure_delay = 5
    channel_signature: tuple[str, ...] = ()

    def channel_events() -> Iterator[dict[str, Any]]:
        nonlocal channel_signature
        if channel_check is None:
            return
        try:
            down = channel_check()
        except Exception as exc:  # noqa: BLE001 - an unreadable channel state changes nothing; mail watching goes on
            _LOG.warning("pb worker watch step=channel code=channel_check_failed error=%s", type(exc).__name__)
            return
        signature = (
            (str(down.get("state") or ""), str(down.get("code") or ""), str(down.get("reason") or ""))
            if down
            else ()
        )
        if signature == channel_signature:
            return
        was_down = bool(channel_signature)
        channel_signature = signature
        if down:
            yield {
                "event": "problem_board.channel_down",
                "worker": worker_name,
                **{key: down[key] for key in _CHANNEL_EVENT_KEYS if key in down},
                "instruction": (
                    "This session's channel can't carry board mail: an empty inbox now means nothing can arrive, "
                    "not that nothing was sent. Run pb status, and act only on what its next step says."
                ),
            }
        elif was_down:
            yield {
                "event": "problem_board.channel_restored",
                "worker": worker_name,
                "instruction": "The channel is back: run pb worker receive for the mail held while it was down.",
            }

    # Bind before the first probe. A write before bind is found by that probe;
    # a write after bind also leaves a datagram, so neither restart order has a
    # gap between observing the mailbox and waiting for its next change.
    with WorkerWakeListener(field.root, worker_name) as wake:
        while True:
            yield from channel_events()
            try:
                result = probe_worker_input(field, worker_name=worker_name)
                quiet = quiet_now(result)
                signature, event = _availability(result, quiet)
                if signature and signature != last_signature:
                    if result.get("pending_refs") and coalesce:
                        deadline = time.monotonic() + coalesce
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            # A datagram drains the current burst but does not
                            # shorten its fixed coalescing window.
                            wake.wait(remaining)
                        result = probe_worker_input(field, worker_name=worker_name)
                        quiet = quiet_now(result)
                        signature, event = _availability(result, quiet)
                    last_signature = signature
                    yield {**event, "worker": worker_name}
                elif not signature:
                    last_signature = ()

                if failure_signature:
                    yield {
                        "event": "problem_board.watch_recovered",
                        "worker": worker_name,
                    }
                failure_signature = ""
                failure_delay = 5
                wake.wait(interval)
            except (DomainError, OSError, ValueError) as exc:
                code = exc.code if isinstance(exc, DomainError) else type(exc).__name__
                signature = f"{code}:{exc}"
                if signature != failure_signature:
                    yield {
                        "event": "problem_board.watch_failed",
                        "worker": worker_name,
                        "code": code,
                        "message": str(exc),
                        "retry_seconds": failure_delay,
                    }
                failure_signature = signature
                wake.wait(failure_delay)
                failure_delay = min(failure_delay * 2, 60)
