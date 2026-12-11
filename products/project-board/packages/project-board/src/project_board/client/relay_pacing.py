"""How often the host relay may call the gateway, per channel and per host.

Why: on 2026-09-21 three dead worker channels were retried every 30-second
cycle, each retry running a protected-resource GET, an authorization-server
GET and a token POST. That exhausted the gateway's anonymous hourly bucket
(3,033 of 1,200), every 429 carried ``retry_after: 3600``, the relay ignored
it, and the operator's own ``pb worker authorize`` shared the exhausted
bucket, so the one action that could repair the channels was refused.

Four rules, all enforced here:

    host        a 429 (or a 503 naming Retry-After) quiets every call to the
                gateway from this relay until the named time passes
    channel     a transient failure backs a channel off, doubling from one
                minute to about thirty with jitter, and success resets it.
                One exception: when the server accepted the connection and
                only the Data Bus namespace handshake timed out, the channel
                retries within seconds, capped at one minute, for a bounded
                number of attempts before the normal backoff applies. Why: a
                channel can be accepted repeatedly while each namespace
                handshake times out under load after relay restarts, and
                the doubling pushed the next attempt more than 20 minutes out
                while the worker could not reach the board.
                Unknown delivery on a retained connected socket keeps that
                periodic backoff and its evidence, but foreground work may
                recover through the live session/Card fences. The persisted
                marker is scheduling evidence, not proof of a live socket.
    runtime     a failure that says the runtime is not there (the MCP
                endpoint answering 404, a connection refused, a 502 or 504)
                is a state of the world, not a refusal. The channel retries
                after 5 s, then every 10 s for fifteen minutes from the
                streak's first failure, then once a minute, never the
                doubling, and those attempts do not count toward it. Why: on
                2026-09-23 five such failures across an eleven-minute rebuild
                grew the backoff to ten minutes past recovery, and a relay
                restart kept it, since the schedule is on disk. A relay start
                forgets these records, and one channel opening after such a
                failure clears every other channel's record, because the
                runtime that answered one answers all.
    pending     a channel waiting for authorization is retried at once when
                its local profile changes (what ``pb worker authorize`` does),
                otherwise after its backoff; a permanent refusal waits the
                capped thirty minutes, because an operator may fix it on the
                server (a grant, a deploy) without touching the profile

State is kept next to the host config, so a relay restart inside a rate-limit
window does not start hammering again. A relay start decides once per channel
and logs the decision (``relay pacing restart ... decision=``):

    attempted         a channel backing off from a transient refusal, waiting
                      on the runtime, or refused permanently for a reason a
                      server-side fix can clear, is tried at once. A relay is
                      usually restarted because the server was fixed: on
                      2026-09-24 two channels refused while Card admission was
                      broken reconnected fifteen minutes after the fix,
                      because their doubled backoff survived the restart. If
                      that attempt fails, the channel returns to its schedule
                      from its accumulated count, never faster than before.
    kept_backoff      the host is inside a gateway rate-limit window, which a
                      restart does not lift, so every channel keeps its time,
                      or a channel backing off from a credential refusal keeps
                      its schedule, since the credential's answer is the same
    parked_permanent  a credential the server refused (``invalid_grant`` from
                      a revoked refresh family, a revoked or unknown Card)
                      stays parked until its profile fingerprint changes,
                      which is what ``pb worker authorize`` does. A restart
                      never retries a credential known to be dead.

The relay records ``credential`` with each refusal from the error itself
(``credential_refusal.credential_refused``), never from the reason code: the
same code covers a token endpoint that answered ``invalid_grant`` and one that
was down. A record without the flag, written before it existed, is attempted.

To clear everything, including the host quiet window, stop the relay and delete
``relay-pacing.json`` beside the host config. The state holds no secret: times,
counts, reason codes, and a fingerprint of non-secret profile fields.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .relay_admission import RUNTIME_UNAVAILABLE_CODES

logger = logging.getLogger(__name__)

PACING_FILENAME = "relay-pacing.json"
CHANNEL_BACKOFF_BASE_SECONDS = 60.0
CHANNEL_BACKOFF_CAP_SECONDS = 1800.0
# An accepted connection whose namespace handshake timed out.
HANDSHAKE_RETRY_BASE_SECONDS = 5.0
HANDSHAKE_RETRY_CAP_SECONDS = 60.0
HANDSHAKE_RETRY_LIMIT = 6
HANDSHAKE_TIMEOUT_REASON = "data_bus_namespace_timeout"
# The runtime is not there: retried soon, for as long as an outage plausibly
# lasts, then once a minute so a runtime that is misdeployed for good costs
# sixty probes an hour per channel and never the gateway's bucket.
RUNTIME_RETRY_BASE_SECONDS = 5.0
RUNTIME_RETRY_CAP_SECONDS = 10.0
RUNTIME_RETRY_WINDOW_SECONDS = 15 * 60.0
RUNTIME_RETRY_LONG_SECONDS = 60.0
RUNTIME_SCHEDULE = "runtime"
# The server named its wait (the gateway's circuit breaker, a rate or publish
# limit): the channel retries when it says, plus a little jitter so a fleet
# does not reach the reopening breaker in the same second, and never sooner.
# Why: the breaker refuses everyone for up to 60 s; doubling from one minute
# past it left reports more than 90 s apart, so every agent looked gone.
WAITED_SCHEDULE = "waited"
WAITED_JITTER_CAP_SECONDS = 10.0
# A wait that is about one session, not the host: it paces that channel only.
PER_SESSION_WAITS = frozenset({"data_bus_limit"})
RESTART_ATTEMPTED = "attempted"
RESTART_KEPT_BACKOFF = "kept_backoff"
RESTART_PARKED_PERMANENT = "parked_permanent"
# A reconnect attempt the relay is running now (record_attempt_started).
ATTEMPT_IN_PROGRESS = "in_progress"
# No attempt outlives the relay's channel turn deadline (300 s). An older mark
# was left by a relay that stopped mid-attempt and is not reported as running.
ATTEMPT_STALE_SECONDS = 330.0
# A 429 that names no wait still means the bucket is spent.
HOST_QUIET_DEFAULT_SECONDS = 60.0
# The gateway's own window is an hour. A longer Retry-After (a wrong value, or
# clock skew on an HTTP date) would silence every worker on the host.
HOST_QUIET_CAP_SECONDS = 3600.0


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error_chain(error: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in chain and len(chain) < 8:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def connection_hub_failure_code(error: BaseException) -> str:
    """Only the bounded Hub code, never an exception message or a response body."""
    for item in _error_chain(error):
        details = getattr(item, "details", None)
        code = details.get("connection_hub_error") if isinstance(details, Mapping) else None
        if type(code) is str and re.fullmatch(r"[a-z][a-z0-9_]{0,127}", code):
            return code
    return ""


def named_wait(error: BaseException) -> float | None:
    """Seconds the server named before the next attempt, or ``None``.

    Reads ``retry_after_seconds`` on a 429 or 503 the failure carries, on the
    error or anything it wraps, whatever its scope.
    """

    for item in _error_chain(error):
        details = getattr(item, "details", None)
        details = details if isinstance(details, Mapping) else {}
        try:
            status = int(details.get("status") or getattr(item, "status", 0) or 0)
        except (TypeError, ValueError):
            status = 0
        wait = details.get("retry_after_seconds")
        if isinstance(wait, (int, float)) and not isinstance(wait, bool) and status in {429, 503}:
            return float(max(0.0, min(HOST_QUIET_CAP_SECONDS, wait)))
    return None


def _per_session(details: Mapping[str, Any], item: BaseException) -> bool:
    kinds = {str(details.get("error_type") or ""), str(details.get("code") or ""), str(getattr(item, "code", "") or "")}
    return bool(kinds & PER_SESSION_WAITS)


def rate_limit_wait(error: BaseException) -> float | None:
    """Seconds the gateway asked this host to wait, or ``None`` if not rate limited.

    Reads the status and ``retry_after_seconds`` a failure carries, on the
    error or anything it wraps. A 429 without a wait uses the default window.
    A 503 counts only when it names a wait. A wait about one session (the Data
    Bus publish limit) quiets no host: ``named_wait`` paces its channel.
    """

    for item in _error_chain(error):
        details = getattr(item, "details", None)
        details = details if isinstance(details, Mapping) else {}
        if _per_session(details, item):
            return None
        try:
            status = int(details.get("status") or getattr(item, "status", 0) or 0)
        except (TypeError, ValueError):
            status = 0
        wait = details.get("retry_after_seconds")
        if isinstance(wait, (int, float)) and not isinstance(wait, bool) and status in {429, 503}:
            return float(max(0.0, min(HOST_QUIET_CAP_SECONDS, wait)))
        if status == 429:
            return HOST_QUIET_DEFAULT_SECONDS
    return None


class RelayPacing:
    def __init__(
        self,
        path: Path | None,
        *,
        clock: Callable[[], float] = time.time,
        rng: Callable[[], float] = random.random,
        forget_permanent: bool = False,
    ) -> None:
        self._path = path
        self._clock = clock
        self._rng = rng
        self._state: dict[str, Any] = {"host_quiet_until": 0.0, "channels": {}, "pending": {}}
        self.restart_decisions: dict[str, dict[str, str]] = {}
        self._load()
        if forget_permanent:
            self._forget_on_start()

    # -- persistence ----------------------------------------------------------

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("Relay pacing state is unreadable; starting clean path=%s", self._path)
            return
        if isinstance(data, Mapping):
            self._state["host_quiet_until"] = float(data.get("host_quiet_until") or 0.0)
            for key in ("channels", "pending"):
                value = data.get(key)
                if isinstance(value, Mapping):
                    self._state[key] = {str(k): dict(v) for k, v in value.items() if isinstance(v, Mapping)}

    def _forget_on_start(self) -> None:
        """Decide, once per channel, what a relay start does with its record.

        See the module docstring for the three decisions and why. Each one is
        logged, and kept in ``restart_decisions`` for the relay's evidence.
        """

        now = self._clock()
        quiet = float(self._state["host_quiet_until"]) > now
        decisions: dict[str, tuple[str, str]] = {}
        changed = False
        # A retained socket is process-local. A replacement relay has none;
        # persisted uncertainty must not authorize its foreground drains.
        for record in self._state["channels"].values():
            if record.pop("retained_connected", None) is not None:
                changed = True
            # Nor does it have the previous process's attempt in flight.
            if record.pop("attempt", None) is not None:
                changed = True
        for name, record in list(self._state["pending"].items()):
            if not record.get("permanent"):
                continue
            reason = str(record.get("reason") or "")
            if record.get("credential") is True:
                decisions[name] = (RESTART_PARKED_PERMANENT, reason)
                continue
            # The fix may have been made on the server while the relay was down.
            self._state["pending"].pop(name, None)
            self._state["channels"].pop(name, None)
            decisions[name] = (RESTART_ATTEMPTED, reason)
            changed = True
        # Records of the runtime being down, on either schedule: the runtime
        # schedule, or a doubling backoff whose reason is a runtime code, as a
        # relay from before the runtime schedule wrote them during an outage.
        # On 2026-09-23 such a record kept one Codex channel closed for five
        # minutes after the rebuilt relay started, and its mail was not even
        # pulled, so no wake could follow.
        runtime = self._runtime_channels() + [
            name
            for name, record in self._state["channels"].items()
            if record.get("schedule") != RUNTIME_SCHEDULE
            and str(record.get("reason") or "") in RUNTIME_UNAVAILABLE_CODES
        ]
        for name in runtime:
            record = self._state["channels"].pop(name, None) or {}
            decisions[name] = (RESTART_ATTEMPTED, str(record.get("reason") or ""))
            changed = True
        for name, record in self._state["channels"].items():
            if name in decisions:
                continue
            reason = str(record.get("reason") or "")
            if quiet:
                decisions[name] = (RESTART_KEPT_BACKOFF, "host_rate_limited")
                continue
            if record.get("credential") is True:
                # The credential's own answer: a restart does not change it.
                decisions[name] = (RESTART_KEPT_BACKOFF, reason)
                continue
            # One attempt now. The accumulated count stays, so a failure
            # returns to the schedule it had, never a faster one.
            if float(record.get("next_at") or 0.0) > now:
                record["next_at"] = now
                changed = True
            decisions[name] = (RESTART_ATTEMPTED, reason)
        if any(decision == RESTART_ATTEMPTED for decision, _ in decisions.values()):
            self._state["host_quiet_until"] = min(
                float(self._state["host_quiet_until"]),
                now + HOST_QUIET_CAP_SECONDS,
            )
        self.restart_decisions = {
            name: {"decision": decision, "reason": reason}
            for name, (decision, reason) in sorted(decisions.items())
        }
        for name, (decision, reason) in sorted(decisions.items()):
            logger.info(
                "relay pacing restart worker=%s decision=%s reason=%s",
                name,
                decision,
                reason or "-",
            )
        if changed:
            self._save()

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self._state, sort_keys=True), encoding="utf-8")
            os.replace(temporary, self._path)
        except OSError:
            logger.warning("Could not persist relay pacing state path=%s", self._path, exc_info=True)

    # -- host -----------------------------------------------------------------

    def host_quiet_seconds(self) -> float:
        return max(0.0, float(self._state["host_quiet_until"]) - self._clock())

    def observe(self, error: BaseException) -> bool:
        """Quiet the host if ``error`` is a rate limit. True when it was."""

        wait = rate_limit_wait(error)
        if wait is None:
            return False
        until = self._clock() + wait
        if until > float(self._state["host_quiet_until"]):
            self._state["host_quiet_until"] = until
            self._save()
            logger.warning(
                "Gateway rate limited this relay; no gateway calls until %s (%.0f s)",
                _iso(until),
                wait,
            )
        return True

    # -- channels -------------------------------------------------------------

    def channel_due(self, name: str) -> bool:
        record = self._state["channels"].get(name)
        return record is None or float(record.get("next_at") or 0.0) <= self._clock()

    def channel_request_due(self, name: str, *, connected: bool) -> bool:
        """Foreground work may recover an uncertain, still-connected channel.

        Periodic reconciliation keeps its backoff. This is only scheduling:
        the caller still checks the live channel, session and Card before any
        request is claimed. A quiet host or pending authorization stays fenced.
        """

        if self.host_quiet_seconds() > 0 or name in self._state["pending"]:
            return False
        record = self._state["channels"].get(name) or {}
        return self.channel_due(name) or bool(
            connected and record.get("retained_connected") is True
        )

    def record_failure(
        self,
        name: str,
        reason: str,
        *,
        handshake_timeout: bool = False,
        runtime_unavailable: bool = False,
        credential: bool = False,
        retained_connected: bool = False,
        wait: float | None = None,
    ) -> float:
        """Back ``name`` off after a transient failure; return the delay.

        ``handshake_timeout`` marks an accepted connection whose namespace
        handshake timed out. It retries on the short schedule until
        ``HANDSHAKE_RETRY_LIMIT`` such attempts, then on the normal one.
        ``runtime_unavailable`` marks a runtime that is not there. It retries
        on the runtime schedule for as long as the streak lasts, and its
        attempts never feed the doubling.
        ``retained_connected`` distinguishes an unknown outcome on a socket
        the relay kept from a transport failure; it grants no authority and
        never clears the failed request or its retry identity. The relay keeps
        a socket that is connected, and one whose client is repairing a plain
        transport drop on its own; foreground work waits until it is connected
        again (``channel_request_due``).
        ``wait`` is the server's own wait (``named_wait``): the channel retries
        after it plus a jitter of up to ``WAITED_JITTER_CAP_SECONDS``, and those
        attempts never feed the doubling either.
        """

        now = self._clock()
        record = self._state["channels"].setdefault(name, {"attempts": 0})
        attempts = int(record.get("attempts") or 0) + 1
        quick = int(record.get("handshake_attempts") or 0)
        runtime_attempts = int(record.get("runtime_attempts") or 0)
        waited_attempts = int(record.get("waited_attempts") or 0)
        runtime_since = record.get("runtime_since")
        if wait is not None and not runtime_unavailable and not credential:
            waited_attempts += 1
            delay = float(wait) + float(self._rng()) * min(WAITED_JITTER_CAP_SECONDS, max(1.0, float(wait) / 4.0))
            schedule = WAITED_SCHEDULE
            runtime_since = None
        elif runtime_unavailable:
            runtime_attempts += 1
            if not isinstance(runtime_since, (int, float)) or record.get("schedule") != RUNTIME_SCHEDULE:
                runtime_since = now
            if now - float(runtime_since) < RUNTIME_RETRY_WINDOW_SECONDS:
                delay = min(
                    RUNTIME_RETRY_CAP_SECONDS,
                    RUNTIME_RETRY_BASE_SECONDS * (2 ** (runtime_attempts - 1)),
                )
            else:
                delay = RUNTIME_RETRY_LONG_SECONDS
            schedule = RUNTIME_SCHEDULE
        elif handshake_timeout and quick < HANDSHAKE_RETRY_LIMIT:
            quick += 1
            delay = min(
                HANDSHAKE_RETRY_CAP_SECONDS,
                HANDSHAKE_RETRY_BASE_SECONDS * (2 ** (quick - 1)),
            )
            schedule = "handshake"
            runtime_since = None
        else:
            # Only normal attempts count toward the doubling, so a channel
            # leaving the short handshake or runtime retries starts again at
            # one minute instead of jumping to the cap.
            normal = max(1, attempts - quick - runtime_attempts - waited_attempts)
            delay = min(
                CHANNEL_BACKOFF_CAP_SECONDS,
                CHANNEL_BACKOFF_BASE_SECONDS * (2 ** (normal - 1)),
            )
            schedule = "backoff"
            runtime_since = None
        if schedule not in {RUNTIME_SCHEDULE, WAITED_SCHEDULE}:
            delay *= 0.5 + 0.5 * float(self._rng())
        record.update(
            attempts=attempts,
            handshake_attempts=quick,
            runtime_attempts=runtime_attempts,
            waited_attempts=waited_attempts,
            next_at=now + delay,
            reason=str(reason),
            schedule=schedule,
            failed_at=now,
            credential=bool(credential),
            retained_connected=bool(
                retained_connected
                and reason == "data_bus_outcome_unknown"
                and not credential
                and not runtime_unavailable
                and not handshake_timeout
            ),
        )
        if runtime_since is None:
            record.pop("runtime_since", None)
        else:
            record["runtime_since"] = float(runtime_since)
        record.pop("attempt", None)
        self._save()
        return delay

    def record_attempt_started(self, name: str) -> None:
        """Mark that the relay is opening ``name`` again, for its readers.

        A channel with a failure on record shows when its next attempt may
        start; while that attempt runs, the time has passed and the channel is
        still not open. Readers show the attempt in progress instead of a time
        already past (W461, 2026-10-02: an open took 50 to 96 seconds during a
        host stall). Nothing is written for a channel without a failure.
        """

        record = self._state["channels"].get(name)
        if record is None:
            return
        record["attempt"] = {"state": ATTEMPT_IN_PROGRESS, "started_at": self._clock()}
        self._save()

    def record_attempt_ended(self, name: str) -> None:
        """The attempt failed or was cancelled; its outcome is recorded apart."""

        record = self._state["channels"].get(name)
        if record is not None and record.pop("attempt", None) is not None:
            self._save()

    def record_success(self, name: str) -> None:
        """Forget ``name``'s failures. A channel that was waiting on the
        runtime clears every other channel waiting on it too: the runtime that
        answered this one answers them."""

        record = self._state["channels"].pop(name, None)
        changed = record is not None
        changed = (self._state["pending"].pop(name, None) is not None) or changed
        if record is not None and record.get("schedule") == RUNTIME_SCHEDULE:
            now = self._clock()
            for other in self._runtime_channels():
                # A peer whose own attempt is running keeps its record until
                # that attempt succeeds, fails or is cancelled (W461 review,
                # 2026-10-02). It is due like the others: should the attempt
                # be cancelled, the next one is not held back.
                running = self._state["channels"][other]
                if _attempt_running(running, now):
                    running["next_at"] = min(float(running.get("next_at") or now), now)
                    changed = True
                    continue
                self._state["channels"].pop(other, None)
                changed = True
        if changed:
            self._save()

    def _runtime_channels(self) -> list[str]:
        return [
            name
            for name, record in self._state["channels"].items()
            if record.get("schedule") == RUNTIME_SCHEDULE
        ]

    def soonest_runtime_retry_seconds(self) -> float | None:
        """Seconds until the next retry of a channel waiting on the runtime or
        on a wait the server named, or None when no channel is. The cycle
        shortens itself to this, so the retry is not left to the next tick."""

        now = self._clock()
        waits = [
            max(0.0, float(record.get("next_at") or 0.0) - now)
            for record in self._state["channels"].values()
            if record.get("schedule") in {RUNTIME_SCHEDULE, WAITED_SCHEDULE}
        ]
        return min(waits) if waits else None

    # -- pending authorization -------------------------------------------------

    def pending_due(self, name: str, fingerprint: str) -> bool:
        """Whether a pending channel may call the gateway this cycle."""

        record = self._state["pending"].get(name)
        if record is None:
            return True
        if str(record.get("fingerprint") or "") != str(fingerprint):
            # pb worker authorize rewrote the profile: retry now, no backoff.
            self._state["channels"].pop(name, None)
            return True
        return self.channel_due(name)

    def record_pending_refusal(
        self,
        name: str,
        *,
        fingerprint: str,
        permanent: bool,
        reason: str,
        credential: bool = False,
        connection_hub_error: str = "",
    ) -> None:
        self._state["pending"][name] = {
            "fingerprint": str(fingerprint),
            "permanent": bool(permanent),
            "reason": str(reason),
            "credential": bool(credential),
            "connection_hub_error": (
                connection_hub_error if type(connection_hub_error) is str
                and re.fullmatch(r"[a-z][a-z0-9_]{0,127}", connection_hub_error) else ""
            ),
            "refused_at": self._clock(),
        }
        if permanent:
            # Retried at the capped interval, since the fix may be server-side.
            self._state["channels"][name] = {
                "attempts": int((self._state["channels"].get(name) or {}).get("attempts") or 0),
                "next_at": self._clock() + CHANNEL_BACKOFF_CAP_SECONDS,
                "reason": str(reason),
            }
        self._save()

    # -- diagnostics ----------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """What an operator needs to read why a channel is quiet."""

        now = self._clock()
        quiet_until = float(self._state["host_quiet_until"])
        channels = {
            name: _channel_view(record, now) for name, record in self._state["channels"].items()
        }
        pending = {
            name: {
                "reason": str(record.get("reason") or ""),
                "retry": (
                    "after pb worker authorize: the server refused this credential"
                    if record.get("permanent") and record.get("credential") is True
                    else "after pb worker authorize, a relay restart, or in 30 minutes"
                    if record.get("permanent")
                    else "after pb worker authorize, or at the channel's next attempt"
                ),
            }
            for name, record in self._state["pending"].items()
        }
        return {
            "host_quiet_until": _iso(quiet_until) if quiet_until > now else "",
            "channels": channels,
            "pending": pending,
        }


def _attempt_started_at(record: Mapping[str, Any], now: float) -> float | None:
    """When the record's running attempt started; None when none is running."""

    attempt = record.get("attempt")
    if not isinstance(attempt, Mapping) or attempt.get("state") != ATTEMPT_IN_PROGRESS:
        return None
    try:
        started = float(attempt.get("started_at") or 0.0)
    except (TypeError, ValueError):
        return None
    if not started or now - started >= ATTEMPT_STALE_SECONDS:
        return None
    return started


def _attempt_running(record: Mapping[str, Any], now: float) -> bool:
    return _attempt_started_at(record, now) is not None


def _channel_view(record: Mapping[str, Any], now: float) -> dict[str, Any]:
    view = {
        "state": "degraded" if record.get("retained_connected") is True else "reconnecting",
        "attempts": int(record.get("attempts") or 0),
        "reason": str(record.get("reason") or ""),
        "schedule": str(record.get("schedule") or "backoff"),
        "next_attempt_at": _iso(float(record.get("next_at") or now)),
        "attempt_in_progress": False,
    }
    started = _attempt_started_at(record, now)
    if started is not None:
        view["attempt_in_progress"] = True
        view["attempt_started_at"] = _iso(started)
    return view


def channel_reconnect_state(
    config_path: str | Path,
    worker_name: str,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any] | None:
    """Read the relay's recorded failure, not a live transport-health verdict.

    A failure on a retained connected socket is ``degraded``: delivery is
    uncertain, but foreground work may recover through the relay's live
    session/Card fences. Other failures remain ``reconnecting`` and block
    admission. Both retain the error, attempts and periodic retry time; an
    elapsed retry time alone proves neither recovery nor an open socket.
    ``None`` means the relay has no failure on record.
    A channel waiting for authorization is reported by its channel state, not
    here.
    """

    path = Path(config_path).expanduser().parent / PACING_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, Mapping):
        return None
    pending = data.get("pending")
    if isinstance(pending, Mapping) and worker_name in pending:
        return None
    channels = data.get("channels")
    record = channels.get(worker_name) if isinstance(channels, Mapping) else None
    if not isinstance(record, Mapping):
        return None
    view = _channel_view(record, clock())
    return view


def host_relay_hold(config_path: str | Path, *, now: float | None = None) -> dict[str, Any] | None:
    """The host relay's rate-limit pause, read from its pacing file, or ``None``.

    While the host is quiet the relay sends nothing, so mail queued now waits
    until ``held_until``. A sender is told that, with the time, instead of a
    bare "queued" that looks the same as an ordinary send (overload map, gap 1).
    """

    path = Path(config_path).expanduser().parent / PACING_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        until = float((data or {}).get("host_quiet_until") or 0.0)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    current = time.time() if now is None else now
    if not (until > current) or until - current > HOST_QUIET_CAP_SECONDS + 60:
        return None
    seconds = int(until - current + 0.999)
    return {"held_until": _iso(until), "retry_after_seconds": seconds}


def channel_pending_refusal(
    config_path: str | Path,
    worker_name: str,
) -> dict[str, Any] | None:
    """Read the refusal the relay recorded for a channel waiting for authorization.

    ``credential`` is true only when the relay's own predicate found that the
    server refused the credential itself (``credential_refused``); a parked
    channel without that proof says nothing about the grant. ``permanent`` is
    false when the relay keeps retrying a transient failure (an unreachable
    endpoint, a lock timeout); then ``retry`` carries its attempts and next
    attempt time. ``None`` means the relay recorded no refusal for this
    channel, for example a profile that was never authorized.
    """

    path = Path(config_path).expanduser().parent / PACING_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pending = data.get("pending") if isinstance(data, Mapping) else None
    record = pending.get(worker_name) if isinstance(pending, Mapping) else None
    if not isinstance(record, Mapping):
        return None
    try:
        refused_at = float(record.get("refused_at") or 0.0)
    except (TypeError, ValueError):
        refused_at = 0.0
    channels = data.get("channels")
    backoff = channels.get(worker_name) if isinstance(channels, Mapping) else None
    return {
        "permanent": record.get("permanent") is True,
        "credential": record.get("credential") is True,
        "reason": str(record.get("reason") or ""),
        "connection_hub_error": (
            record["connection_hub_error"] if type(record.get("connection_hub_error")) is str
            and re.fullmatch(r"[a-z][a-z0-9_]{0,127}", record["connection_hub_error"]) else ""
        ),
        "refused_at": _iso(refused_at) if refused_at else "",
        "retry": _channel_view(backoff, time.time()) if isinstance(backoff, Mapping) else None,
    }


__all__ = [
    "ATTEMPT_IN_PROGRESS",
    "ATTEMPT_STALE_SECONDS",
    "channel_pending_refusal",
    "channel_reconnect_state",
    "RESTART_ATTEMPTED",
    "RESTART_KEPT_BACKOFF",
    "RESTART_PARKED_PERMANENT",
    "HANDSHAKE_RETRY_BASE_SECONDS",
    "HANDSHAKE_RETRY_CAP_SECONDS",
    "HANDSHAKE_RETRY_LIMIT",
    "HANDSHAKE_TIMEOUT_REASON",
    "CHANNEL_BACKOFF_BASE_SECONDS",
    "CHANNEL_BACKOFF_CAP_SECONDS",
    "HOST_QUIET_DEFAULT_SECONDS",
    "PACING_FILENAME",
    "RUNTIME_RETRY_BASE_SECONDS",
    "RUNTIME_RETRY_CAP_SECONDS",
    "RUNTIME_RETRY_LONG_SECONDS",
    "RUNTIME_RETRY_WINDOW_SECONDS",
    "RUNTIME_SCHEDULE",
    "RelayPacing",
    "named_wait",
    "rate_limit_wait",
]
