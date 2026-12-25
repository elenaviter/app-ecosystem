"""Asynchronous request/reply client for a federated KDCube Data Bus session."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
import math
import random
import re
import time
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

from .credentials import DataBusCredential, DelegatedCardCredential
from .timing import RequestTiming, RequestTimingObserver, RequestTimingPhase


SocketFactory = Callable[[], Any]
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HandshakeAttempt:
    """What the credential source is told before a reconnect handshake.

    ``connection_generation`` counts the connections this client has completed,
    so a reconnect sees at least 1. ``attempt`` counts the handshakes since the
    connection was lost, from 1. ``previous_refusal`` is the server's answer to
    the previous handshake of this episode (``code`` and ``message`` as
    ``_refusal_payload`` shapes them), or None when that handshake failed
    before the server answered, or when this is the episode's first.
    ``renewal`` is True when the client itself replaced the transport to renew
    a session about to lapse (W1140): the source should present a credential
    newer than the one the session was admitted with.
    """

    connection_generation: int
    attempt: int
    previous_refusal: dict[str, Any] | None = None
    renewal: bool = False


CredentialSource = Callable[
    [HandshakeAttempt], "Awaitable[DataBusCredential] | DataBusCredential"
]


def _normalize_lifecycle_labels(
    value: Mapping[str, str | int | bool] | None,
) -> tuple[tuple[str, str | int | bool], ...]:
    labels: list[tuple[str, str | int | bool]] = []
    for raw_key, raw_value in sorted(dict(value or {}).items()):
        key = str(raw_key or "").strip()
        if (
            not key
            or not key[0].isalpha()
            or any(not (character.isalnum() or character == "_") for character in key)
        ):
            raise ValueError(f"invalid Data Bus lifecycle label: {raw_key!r}")
        if not isinstance(raw_value, (str, int, bool)):
            raise ValueError(f"Data Bus lifecycle label {key!r} must be scalar")
        normalized = raw_value.strip() if isinstance(raw_value, str) else raw_value
        if normalized == "":
            raise ValueError(f"Data Bus lifecycle label {key!r} must not be empty")
        labels.append((key, normalized))
    return tuple(labels)


ROOM_JOIN_EVENT = "data_bus.room.join"
ROOM_SEND_EVENT = "data_bus.room.send"
ROOM_MESSAGE_EVENT = "data_bus.room.message"
ROOM_CLOSED_EVENT = "data_bus.room.closed"


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _transport_failed(error: BaseException) -> bool:
    """Whether engine.io failed to open the transport anywhere in this chain.

    python-socketio raises its ConnectionError from engine.io's when the
    WebSocket or polling transport cannot be opened; a namespace refusal from
    the server is raised without one.
    """

    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen and len(seen) < 8:
        seen.append(current)
        kind = type(current)
        if kind.__name__ == "ConnectionError" and str(kind.__module__ or "").startswith("engineio"):
            return True
        current = current.__cause__ or current.__context__
    return False


_STATUS_CODE = re.compile(r"\bstatus code (\d{3})\b")


def _failure_chain(error: BaseException) -> str:
    """The exception types of a failure chain, outermost first (W461).

    python-socketio reports every transport failure as "Connection error";
    the chain says whether it was DNS, a refused or reset TCP connection, a
    TLS failure, a timeout or an HTTP status from the ingress.
    """

    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen and len(seen) < 8:
        seen.append(current)
        current = current.__cause__ or current.__context__
    return ">".join(f"{type(item).__module__.split('.')[0]}.{type(item).__name__}" for item in seen)


def _failure_facts(error: BaseException) -> str:
    """Safe, allowlisted facts about a failure chain (W461).

    Exception text can carry hosts, headers or response bodies, so none of it
    is copied. What is kept: the first OS error number in the chain, and an
    HTTP status, read from a ``status``/``status_code`` attribute or from
    engine.io's "status code NNN" phrase (only the three digits).
    """

    errno_value = "-"
    status = "-"
    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen and len(seen) < 8:
        seen.append(current)
        if errno_value == "-" and isinstance(current, OSError) and isinstance(current.errno, int):
            errno_value = str(current.errno)
        if status == "-":
            for name in ("status", "status_code"):
                value = getattr(current, name, None)
                if isinstance(value, int) and 100 <= value <= 599:
                    status = str(value)
                    break
            else:
                match = _STATUS_CODE.search(" ".join(str(arg) for arg in current.args if isinstance(arg, str)))
                if match:
                    status = match.group(1)
        current = current.__cause__ or current.__context__
    return f"error_errno={errno_value} error_status={status}"

def _retry_after_seconds(value: Any) -> float | None:
    """The wait a refusal names, in seconds, or ``None``.

    The ingress names it ``retry_after`` (its gateway's circuit breaker, its
    rate and publish limits); a caller paces its next attempt by it instead of
    guessing a backoff. Only a plain non-negative number counts, never a
    boolean, capped at an hour.
    """

    if not isinstance(value, Mapping):
        return None
    for key in ("retry_after_seconds", "retry_after"):
        raw = value.get(key)
        if isinstance(raw, bool):
            continue
        if isinstance(raw, str):
            try:
                raw = float(raw.strip())
            except ValueError:
                continue
        if isinstance(raw, (int, float)) and math.isfinite(raw) and raw >= 0:
            return float(min(raw, 3600.0))
    return None


def _refusal_payload(value: Any) -> dict[str, Any]:
    """The server's refusal as a flat mapping: message, and a code when it sent one.

    A connect handler that returns False yields ``{"message": "Connection
    rejected by server"}``. One that raises ``ConnectionRefusedError(message,
    {"code": ...})`` yields ``{"message": ..., "data": {"code": ...}}``. Both
    end here as ``message`` plus ``code``, so a caller branches on the code
    when the server named one and on the refusal itself when it did not.
    """

    payload: dict[str, Any] = {"message": "", "code": ""}
    if isinstance(value, Mapping):
        nested = value.get("data") if isinstance(value.get("data"), Mapping) else {}
        payload["message"] = str(value.get("message") or value.get("error") or "")[:512]
        payload["code"] = str(
            nested.get("code") or value.get("code") or value.get("error_type") or ""
        )
        for source in (value, nested):
            for key in ("reason", "status"):
                if source.get(key) not in (None, ""):
                    payload[key] = source[key]
        wait = _retry_after_seconds(value)
        if wait is None:
            wait = _retry_after_seconds(nested)
        if wait is not None:
            payload["retry_after_seconds"] = wait
    elif value not in (None, ""):
        payload["message"] = str(value)[:512]
    return payload


def _connection_reason(value: Any) -> str:
    if isinstance(value, Mapping):
        parts = [
            f"{key}={str(value[key])[:160]}"
            for key in ("error_type", "status", "reason", "message", "error")
            if value.get(key) not in (None, "")
        ]
        return " ".join(parts) or "unspecified"
    return str(value or "unspecified").strip()[:512] or "unspecified"


@dataclass(frozen=True, slots=True)
class DataBusClaim:
    tenant: str
    project: str
    bundle_id: str
    session_id: str
    expires_at: int
    federated_token: str = field(repr=False)
    partition_ref: str = ""

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "DataBusClaim":
        claim = _mapping(value)
        required = {
            "tenant": str(claim.get("tenant") or "").strip(),
            "project": str(claim.get("project") or "").strip(),
            "bundle_id": str(claim.get("bundle_id") or "").strip(),
            "session_id": str(claim.get("session_id") or "").strip(),
            "federated_token": str(claim.get("federated_token") or "").strip(),
        }
        missing = sorted(key for key, item in required.items() if not item)
        if missing:
            raise ValueError(
                "Federated Data Bus claim is missing: " + ", ".join(missing)
            )
        try:
            expires_at = int(claim.get("expires_at") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("Federated Data Bus claim expiry is invalid.") from exc
        if expires_at <= 0:
            raise ValueError("Federated Data Bus claim expiry is invalid.")
        return cls(
            tenant=required["tenant"],
            project=required["project"],
            bundle_id=required["bundle_id"],
            session_id=required["session_id"],
            expires_at=expires_at,
            federated_token=required["federated_token"],
            partition_ref=str(claim.get("partition_ref") or "").strip(),
        )

    def auth_payload(self) -> dict[str, Any]:
        return {
            "tenant": self.tenant,
            "project": self.project,
            "bundle_id": self.bundle_id,
            "federated_token": self.federated_token,
            "client_role": "service",
        }


@dataclass(frozen=True, slots=True)
class DataBusOutcome:
    message_id: str
    status: str
    subject: str
    object_ref: str
    data: dict[str, Any]
    error: dict[str, Any] | None
    envelope: dict[str, Any]


class DataBusClientError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})


class DataBusIngressRejected(DataBusClientError):
    pass


class DataBusRemoteError(DataBusClientError):
    pass


class DataBusOutcomeUnknown(DataBusClientError):
    """No terminal result arrived in time; the operation may still have applied.

    ``accepted`` says only whether the ingress acknowledgement arrived. A
    missing acknowledgement is not evidence that the server did not accept or
    apply the operation, so the details call it ``ingress_ack_received``.
    """

    def __init__(
        self,
        *,
        message_id: str,
        accepted: bool,
        connection: Mapping[str, Any] | None = None,
        evidence: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            "data_bus_outcome_unknown",
            "The Data Bus operation did not return a terminal result before the timeout.",
            details={
                "message_id": message_id,
                "ingress_ack_received": bool(accepted),
                **dict(connection or {}),
                **dict(evidence or {}),
            },
        )
        self.message_id = message_id
        self.accepted = bool(accepted)


def _default_socket_factory() -> Any:
    try:
        import socketio
    except ImportError as exc:  # pragma: no cover - depends on selected package extra
        raise RuntimeError(
            "Install app-foundation with the data-bus extra to use FederatedDataBusClient."
        ) from exc
    # App Foundation owns reconnects. python-socketio's private reconnect loop
    # calls connect() without retaining the caller's wait_timeout, so a slow
    # namespace admission falls back to its one-second default after every
    # transport drop. Keeping that loop off lets every attempt use the same
    # explicit namespace-outcome wait as the initial connection.
    return socketio.AsyncClient(
        reconnection=False,
        logger=False,
        engineio_logger=False,
    )


def _is_socketio_timeout(error: BaseException) -> bool:
    try:
        from socketio.exceptions import TimeoutError as SocketIOTimeoutError
    except ImportError:  # pragma: no cover - data-bus extra is optional
        return False
    return isinstance(error, SocketIOTimeoutError)


_NAMESPACE_ADMISSION_TIMEOUT_SECONDS = 30.0
_RECONNECT_DELAY_SECONDS = 1.0
# Past a web proxy's connection limit a new socket gets no answer at all, and
# every relay that lost it retries. The cap grows to a minute, and each wait is
# a random time between the first delay and the cap (full jitter), so relays that
# failed together don't come back together and add to the overload.
_RECONNECT_DELAY_MAX_SECONDS = 60.0


def _reconnect_failure_code(error: BaseException) -> str:
    """The code a failed reconnect is logged with.

    ``data_bus_connect_unanswered`` only when nothing answered: no structured
    refusal and no HTTP status anywhere in the chain (a proxy past its
    connection limit). An answered failure keeps its own code: a structured
    refusal's code, or ``data_bus_connect_failed`` with the status in the
    failure facts.
    """

    if isinstance(error, DataBusClientError):
        return error.code or "data_bus_connect_failed"
    if "error_status=-" not in _failure_facts(error):
        return "data_bus_connect_failed"
    return "data_bus_connect_unanswered"


def _jittered_reconnect_delay(
    cap: float,
    floor: float,
    uniform: Callable[[float, float], float] | None = None,
) -> float:
    """One reconnect wait: random in [floor, cap], never below floor."""

    high = max(floor, cap)
    return max(floor, (uniform or random.uniform)(floor, high))
# An ingress acknowledgement that times out on a socket that delivered nothing
# since the request was sent marks the transport as silent, and the client
# replaces it at once instead of waiting for Engine.IO to notice. A timer that
# fired this much late or more means the event loop was not running, so the
# silence is not evidence about the transport (W448).
_SILENT_TRANSPORT_MAX_TIMER_OVERRUN_SECONDS = 1.0
# How long after a transport drop the client still calls its own reconnect a
# transient recovery. Past it, an owner that would replace the session does so.
_TRANSPORT_RECOVERY_WINDOW_SECONDS = 60.0
# A replaced transport gets this long to disconnect gracefully, and each
# release step this long, before its resources are released anyway. Beyond
# this many transports retiring at once, a new one is released at once.
_RETIRE_TRANSPORT_GRACE_SECONDS = 5.0
_MAX_RETIRING_TRANSPORTS = 4
# W1140: a session whose credential names when the gateway stops honouring it
# (``session_expires_at``) is renewed this long before, plus a spread of up to
# a quarter of it so sockets admitted together do not all renew at once (every
# relay restart reconnects every socket in the same second). Renewals are at
# least this far apart, so a source that cannot give a newer credential is
# asked again a bounded number of times before the session lapses.
_SESSION_RENEWAL_MARGIN_SECONDS = 120.0
# The ingress capability, and its request, for renewing a delegated Card's
# credential on the live socket (W294): no drop, the rooms and input stay.
CREDENTIAL_RENEW_CAPABILITY = "data_bus.credential_renew.v1"
CREDENTIAL_RENEW_EVENT = "data_bus.credential.renew"
# Refusals after which the same in-place renewal may be asked again.
_RENEW_IN_PLACE_RETRYABLE = frozenset({"renew_authority_unavailable", "renew_in_progress"})
_SESSION_RENEWAL_MIN_SECONDS = 30.0


class FederatedDataBusClient:
    """One bundle-scoped Socket.IO session with correlated terminal replies.

    The first handshake presents ``credential``. When the production socket
    drops, App Foundation reconnects it with the same namespace-admission
    bound, and every reconnect handshake asks ``credential_source`` for the
    credential that is valid at that moment. A delegated bearer captured at
    the first connect has usually lapsed by the time a long-lived socket drops,
    so presenting it again is refused as expired on every attempt and the
    session only returns when its owner tears the client down and opens a new
    one minutes later. The source gets a
    :class:`HandshakeAttempt` naming the episode's attempt number and the
    server's refusal of the previous attempt, so it can refresh on its own
    clock, re-mint once after a refusal, and leave a second refusal to the
    owner. Without a source, every handshake presents ``credential``.
    """

    def __init__(
        self,
        *,
        platform_url: str,
        credential: DataBusCredential | None = None,
        claim: DataBusClaim | None = None,
        credential_source: CredentialSource | None = None,
        socket_factory: SocketFactory | None = None,
        namespace_admission_timeout_seconds: float = _NAMESPACE_ADMISSION_TIMEOUT_SECONDS,
        ingress_timeout_seconds: float = 15.0,
        outcome_timeout_seconds: float = 60.0,
        event_queue_size: int = 256,
        clock: Callable[[], float] = time.time,
        lifecycle_labels: Mapping[str, str | int | bool] | None = None,
        refusal_classifier: Callable[[BaseException], bool] | None = None,
        on_terminal_refusal: Callable[[Mapping[str, Any]], None] | None = None,
        session_renewal_margin_seconds: float = _SESSION_RENEWAL_MARGIN_SECONDS,
    ) -> None:
        self.platform_url = str(platform_url or "").rstrip("/")
        if not self.platform_url:
            raise ValueError("platform_url is required")
        if credential is not None and claim is not None:
            raise ValueError("provide either credential or claim, not both")
        resolved_credential = credential or claim
        if resolved_credential is None:
            raise ValueError("credential is required")
        self.credential = resolved_credential
        # Kept for callers written against the original federated-only API.
        self.claim = resolved_credential
        self._credential_source = credential_source
        # Handshakes this client asked the socket to make, over its lifetime;
        # the first presents the given credential, every later one is a
        # reconnect and asks the source. The episode counters restart when a
        # connection completes.
        self._handshakes = 0
        self._episode_attempt = 0
        self._episode_refusal: dict[str, Any] | None = None
        # Whether the server refused any handshake since the last connect.
        # _episode_refusal describes only the previous attempt and is cleared
        # when the next one starts; this stays set for the whole episode.
        self._episode_refused = False
        self._socket_factory = socket_factory or _default_socket_factory
        # A custom socket factory owns its reconnect policy. The production
        # factory deliberately disables python-socketio reconnects so
        # this client can retain the namespace-admission bound on every try.
        self._owns_reconnect = socket_factory is None
        self.namespace_admission_timeout_seconds = max(
            0.1, float(namespace_admission_timeout_seconds)
        )
        self.ingress_timeout_seconds = max(0.1, float(ingress_timeout_seconds))
        self.outcome_timeout_seconds = max(0.1, float(outcome_timeout_seconds))
        self._clock = clock
        self._pending: dict[str, asyncio.Future[DataBusOutcome]] = {}
        self._events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=max(1, int(event_queue_size))
        )
        self._event_hooks: dict[str, Callable[[dict[str, Any]], None]] = {}
        # Rooms (the platform's Data Bus README, "Rooms Between A Card Socket And A Page Socket"): what arrives for
        # a room this socket joined, by hook key; each hook gets ("message" | "closed", the event's data).
        self._room_hooks: dict[str, Callable[[str, dict[str, Any]], Any]] = {}
        self._connected = asyncio.Event()
        self._close_lock = asyncio.Lock()
        self._closed = False
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_delay_seconds = _RECONNECT_DELAY_SECONDS
        # W1140: the gateway refuses a socket once the bearer it was admitted
        # with lapses, even for an active Card. The client renews the session
        # before that, through the same replacement a silent transport gets.
        self.session_renewal_margin_seconds = max(0.0, float(session_renewal_margin_seconds))
        self._session_renewal_min_seconds = _SESSION_RENEWAL_MIN_SECONDS
        self._renewal_task: asyncio.Task[None] | None = None
        # True from a renewal's drop until the next connect: the reconnect
        # handshakes of that episode tell the source it is a renewal.
        self._renewing = False
        # The newer credential a renewal obtained before it dropped the
        # transport; the renewal's first handshake presents it.
        self._renewal_credential: DataBusCredential | None = None
        # W573: the owner may say which connect failures are permanent. Such
        # a refusal ends this client's own reconnect in a named terminal state
        # instead of being retried on the capped delay forever; the client
        # knows no owner codes. Without a classifier every failure is retried
        # until close(), as before.
        self._refusal_classifier = refusal_classifier
        self._terminal_refusal: dict[str, Any] | None = None
        # Told exactly once when the reconnect ends on a permanent refusal; a
        # callback that raises is logged and never restarts the loop.
        self._on_terminal_refusal = on_terminal_refusal
        self._namespace_outcome: asyncio.Future[
            tuple[str, dict[str, Any] | None]
        ] | None = None
        # Every App Foundation-owned attempt gets a new Socket.IO client and
        # an identity captured by its callbacks. Engine.IO dispatches packet
        # handlers in background tasks, so a packet from a retired transport
        # can run after the next attempt starts. Its token must remain retired
        # instead of being reset for the new attempt.
        self.socket: Any
        self._active_socket_token: object | None = None
        self._connection_generation = 0
        self._socket_id = ""
        # Disconnects of the active transport over this client's lifetime. A
        # request compares it before and after, so a failure says whether the
        # transport dropped while it waited (W448).
        self._disconnect_count = 0
        # When the active transport last dropped (monotonic), until the next
        # connect. It bounds what transport_recovering calls transient.
        self._disconnected_at: float | None = None
        # The last packet the client saw from the server, as the socket token
        # it arrived on and a monotonic time: a namespace connect, a service
        # event or an ingress acknowledgement. Engine.IO pings are answered
        # inside python-engineio and never reach this client, so a quiet but
        # healthy socket can look silent here; only an acknowledgement that
        # times out turns that silence into a decision.
        self._last_inbound: tuple[object, float] | None = None
        # Old transports being closed after the client replaced them as
        # silent: each retirement task and the socket it owns until released.
        self._retiring_transports: dict[asyncio.Task[None], Any] = {}
        # Every retired transport not yet verifiably released, held strongly
        # with its current release: a failed release keeps the transport owned
        # until close() retries it. A release that closes the HTTP session
        # removes its entry, so released transports do not accumulate; they
        # are remembered only weakly. close() never shuts a retired one down.
        self._release_tasks: dict[Any, asyncio.Task[None]] = {}
        self._released_transports: weakref.WeakSet[Any] = weakref.WeakSet()
        # Monotonic start of the current namespace attempt, for the reconnect
        # handshake to report how long the transport took to open.
        self._attempt_started_at: float | None = None
        # The server's answer when it refuses the namespace: python-socketio
        # delivers it to connect_error and then raises a generic
        # ConnectionError from connect(), so the reason has to be caught here
        # or the caller cannot tell a refused credential from a dead network.
        self._connect_refusal: dict[str, Any] | None = None
        # Labels are diagnostic coordinates supplied by the owning product.
        # They must never contain credentials or other secret material.
        self._lifecycle_labels = _normalize_lifecycle_labels(lifecycle_labels)
        self._activate_socket(self._socket_factory())

    def _activate_socket(self, socket: Any) -> object:
        """Make one transport current and bind callbacks to its identity."""

        token = object()
        self.socket = socket
        self._active_socket_token = token
        # What this transport's ingress said it supports, from its session_info.
        self._server_capabilities: frozenset[str] = frozenset()

        async def on_connect() -> None:
            await self._on_connect(socket, token)

        async def on_connect_error(data: Any = None) -> None:
            await self._on_connect_error(socket, token, data)

        async def on_disconnect(*args: Any) -> None:
            await self._on_disconnect(socket, token, *args)

        async def on_service_event(payload: Any) -> None:
            await self._on_service_event(socket, token, payload)

        socket.on("connect", on_connect)
        socket.on("connect_error", on_connect_error)
        socket.on("disconnect", on_disconnect)
        socket.on("chat_service", on_service_event)

        async def on_room_message(payload: Any) -> None:
            self._on_room_event(socket, token, "message", payload)

        async def on_room_closed(payload: Any) -> None:
            self._on_room_event(socket, token, "closed", payload)

        socket.on(ROOM_MESSAGE_EVENT, on_room_message)
        socket.on(ROOM_CLOSED_EVENT, on_room_closed)

        async def on_session_info(payload: Any) -> None:
            if self._socket_is_active(socket, token) and isinstance(payload, Mapping):
                capabilities = payload.get("capabilities")
                if isinstance(capabilities, (list, tuple)):
                    self._server_capabilities = frozenset(
                        str(item) for item in capabilities if isinstance(item, str)
                    )

        socket.on("session_info", on_session_info)
        return token

    def _socket_is_active(self, socket: Any, token: object) -> bool:
        return self.socket is socket and self._active_socket_token is token

    def _deactivate_socket(self, socket: Any, token: object) -> None:
        if self._socket_is_active(socket, token):
            self._active_socket_token = None

    def _socket_for_namespace_attempt(self) -> tuple[Any, object]:
        token = self._active_socket_token
        if token is None:
            token = self._activate_socket(self._socket_factory())
        return self.socket, token

    @property
    def _client_side_expiry(self) -> int:
        """Zero means this side has no expiry to check.

        A minted token carries its own lifetime, so the client can refuse to
        use a dead one without a round trip. A delegated card carries none:
        its current state lives server-side and is resolved on every operation,
        so the only honest answer here is to let the call go and be told.
        """
        return int(getattr(self.credential, "expires_at", 0) or 0)

    def _expired(self) -> bool:
        expiry = self._client_side_expiry
        return bool(expiry and expiry <= int(self._clock()))

    @property
    def connected(self) -> bool:
        return bool(
            not self._expired()
            and self._connected.is_set()
            and getattr(self.socket, "connected", True)
        )

    @property
    def terminal_refusal(self) -> dict[str, Any] | None:
        """The permanent refusal that ended this client's reconnect, or None (W573).

        Set only when the owner's ``refusal_classifier`` called a connect
        failure permanent: ``state`` is ``refused_permanent``, with the error
        code and type. The client then stays disconnected until it is closed:
        ``connect()`` refuses with this code without an attempt, and no
        disconnect or reconnect path opens it again. There is no reset; the
        owner closes it and creates a new client.
        """

        return dict(self._terminal_refusal) if self._terminal_refusal is not None else None

    @property
    def transport_recovering(self) -> bool:
        """True while a plain transport drop is being repaired by this client.

        An owner that would replace the session after a failure can keep it
        instead: the client is bringing the transport back on its own, and
        receipts fan out to the re-authenticated session, so requests that
        were waiting still get their outcome. It is False whenever the drop is
        not just transport: the client is closed or connected, a custom socket
        factory owns the reconnect, the credential has expired on this side's
        clock, the server refused a handshake in this episode, no reconnect is
        running, or the drop is older than the recovery window. The owner
        still fences Card replacement, revocation and cancellation itself.
        """

        if self._closed or not self._owns_reconnect or self.connected:
            return False
        if self._expired() or self._episode_refused or self._terminal_refusal is not None:
            return False
        dropped_at = self._disconnected_at
        task = self._reconnect_task
        if dropped_at is None or task is None or task.done():
            return False
        return time.monotonic() - dropped_at <= _TRANSPORT_RECOVERY_WINDOW_SECONDS

    def _note_inbound(self, token: object) -> None:
        self._last_inbound = (token, time.monotonic())

    def _inbound_since(self, token: object, since: float) -> bool:
        last = self._last_inbound
        return bool(last is not None and last[0] is token and last[1] >= since)

    async def _replace_silent_transport(
        self, socket: Any, token: object, *, silent_seconds: float
    ) -> bool:
        """Drop a transport that answered nothing, so the reconnect starts now.

        Only the transport the timed-out request was sent on is touched, and
        only while it is still the active one: a request that outlived a
        reconnect never closes the newer socket. The drop goes through the
        same path as one Engine.IO reports, so pending outcome waits keep
        waiting for the reconnected session. Closing the old socket can wait
        on a dead network, so it runs beside the request.
        """

        if not self._socket_is_active(socket, token):
            return False
        logger.warning(
            "Data Bus socket lifecycle event=silent_transport_replaced "
            "connection_generation=%d socket_id=%s silent_seconds=%.3f%s",
            self._connection_generation,
            self._socket_id or "unassigned",
            silent_seconds,
            self._lifecycle_log_suffix(),
        )
        await self._drop_and_retire(socket, token, "silent transport")
        return True

    async def _drop_and_retire(self, socket: Any, token: object, reason: str) -> None:
        """Drop the active transport the way Engine.IO would, then close it beside the reconnect."""

        await self._on_disconnect(socket, token, reason)
        graceful = len(self._retiring_transports) < _MAX_RETIRING_TRANSPORTS
        retiring = asyncio.ensure_future(
            self._retire_transport(socket, graceful=graceful)
        )
        self._retiring_transports[retiring] = socket
        retiring.add_done_callback(
            lambda task: self._retiring_transports.pop(task, None)
        )

    def _session_expiry(self) -> int:
        """When the gateway stops honouring this session's credential (epoch seconds), or 0."""

        try:
            return int(getattr(self.credential, "session_expires_at", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _cancel_session_renewal(self) -> None:
        task = self._renewal_task
        self._renewal_task = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _schedule_session_renewal(self, socket: Any, token: object) -> None:
        """Plan the renewal of the session just admitted, when its credential says it lapses (W1140).

        The gateway stores the admitted bearer's expiry and refuses every
        publish after it, naming it ``delegated_card_expired`` although the
        Card is active. A relay restart reconnects every socket at once, so
        without this every channel lost its socket one bearer lifetime later.
        Only a client that owns its reconnect renews: the renewal asks the
        credential source for a newer credential first, then makes a planned
        transport drop, and the reconnect handshake presents that credential.
        """

        self._cancel_session_renewal()
        expiry = self._session_expiry()
        if not expiry or not self._owns_reconnect or self._closed:
            return
        remaining = expiry - float(self._clock())
        margin = self.session_renewal_margin_seconds
        floor = self._session_renewal_min_seconds
        delay = remaining - margin - random.uniform(0.0, margin / 4.0)
        if delay < floor:
            if remaining <= floor:
                logger.warning(
                    "Data Bus socket lifecycle event=session_renewal_skipped "
                    "connection_generation=%d socket_id=%s remaining_seconds=%.0f%s",
                    self._connection_generation,
                    self._socket_id or "unassigned",
                    remaining,
                    self._lifecycle_log_suffix(),
                )
                return
            delay = floor
        logger.info(
            "Data Bus socket lifecycle event=session_renewal_scheduled "
            "connection_generation=%d socket_id=%s in_seconds=%.0f remaining_seconds=%.0f%s",
            self._connection_generation,
            self._socket_id or "unassigned",
            delay,
            remaining,
            self._lifecycle_log_suffix(),
        )
        self._renewal_task = asyncio.create_task(
            self._renew_session(socket, token, delay)
        )

    async def _renew_session(self, socket: Any, token: object, delay: float) -> None:
        await asyncio.sleep(delay)
        while True:
            if self._closed or not self._socket_is_active(socket, token) or not self.connected:
                return
            # The newer credential first, while the old session still carries
            # traffic: the transport is dropped only once it is in hand, so a
            # slow token endpoint never leaves the channel without a socket.
            fresh = await self._renewal_credential_now()
            if self._closed or not self._socket_is_active(socket, token) or not self.connected:
                return
            remaining = self._session_expiry() - float(self._clock())
            if fresh is not None:
                break
            floor = self._session_renewal_min_seconds
            if remaining - floor <= floor:
                logger.warning(
                    "Data Bus socket lifecycle event=session_renewal_skipped "
                    "connection_generation=%d socket_id=%s remaining_seconds=%.0f "
                    "reason=no_newer_credential%s",
                    self._connection_generation,
                    self._socket_id or "unassigned",
                    remaining,
                    self._lifecycle_log_suffix(),
                )
                return
            logger.info(
                "Data Bus socket lifecycle event=session_renewal_retry "
                "connection_generation=%d socket_id=%s in_seconds=%.0f remaining_seconds=%.0f%s",
                self._connection_generation,
                self._socket_id or "unassigned",
                floor,
                remaining,
                self._lifecycle_log_suffix(),
            )
            await asyncio.sleep(floor)
        logger.info(
            "Data Bus socket lifecycle event=session_renewal connection_generation=%d "
            "socket_id=%s remaining_seconds=%.0f%s",
            self._connection_generation,
            self._socket_id or "unassigned",
            remaining,
            self._lifecycle_log_suffix(),
        )
        if await self._renew_in_place(socket, token, fresh):
            return
        if self._closed or not self._socket_is_active(socket, token):
            return
        self._renewal_credential = fresh
        self._renewing = True
        await self._drop_and_retire(socket, token, "session renewal")

    async def _renew_in_place(self, socket: Any, token: object, fresh: DataBusCredential) -> bool:
        """Renew a delegated Card's credential on the live socket, when ingress supports it (W294).

        The socket, its rooms and the input in flight stay. True when ingress
        applied it; False to renew by a new transport instead (no capability,
        not a delegated Card, a refusal, or no answer in time). A refusal
        leaves the old credential in force on the server, so falling back
        loses nothing that the drop would not.
        """

        if (CREDENTIAL_RENEW_CAPABILITY not in self._server_capabilities
                or not isinstance(fresh, DelegatedCardCredential)):
            return False
        payload = fresh.auth_payload()
        request = {
            "delegated_bearer_token": payload.get("delegated_bearer_token"),
            "delegated_resource": payload.get("delegated_resource"),
        }
        for attempt in (1, 2):
            started = time.monotonic()
            try:
                ack = await socket.call(
                    CREDENTIAL_RENEW_EVENT, request, timeout=self.ingress_timeout_seconds
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - no answer: renew by a new transport
                logger.warning(
                    "Data Bus socket lifecycle event=session_renewal_in_place_unavailable "
                    "connection_generation=%d error=%s seconds=%.3f%s",
                    self._connection_generation, type(exc).__name__,
                    time.monotonic() - started, self._lifecycle_log_suffix(),
                )
                return False
            if not self._socket_is_active(socket, token) or self._closed:
                return True  # the transport was replaced meanwhile; nothing to fall back to here
            if isinstance(ack, Mapping) and ack.get("ok") is True:
                expires_at = ack.get("expires_at")
                if (type(expires_at) is int and expires_at > 0
                        and not int(getattr(fresh, "session_expires_at", 0) or 0)):
                    fresh = dataclasses.replace(fresh, session_expires_at=expires_at)
                self._adopt_credential(fresh)
                logger.info(
                    "Data Bus socket lifecycle event=session_renewed_in_place "
                    "connection_generation=%d socket_id=%s seconds=%.3f%s",
                    self._connection_generation, self._socket_id or "unassigned",
                    time.monotonic() - started, self._lifecycle_log_suffix(),
                )
                self._schedule_session_renewal(socket, token)
                return True
            code = str(ack.get("code") or "") if isinstance(ack, Mapping) else "invalid_ack"
            logger.warning(
                "Data Bus socket lifecycle event=session_renewal_in_place_refused "
                "connection_generation=%d code=%s attempt=%d%s",
                self._connection_generation, code[:64], attempt, self._lifecycle_log_suffix(),
            )
            if code not in _RENEW_IN_PLACE_RETRYABLE or attempt == 2:
                return False
            await asyncio.sleep(min(1.0, self._session_renewal_min_seconds))
        return False

    async def _renewal_credential_now(self) -> DataBusCredential | None:
        """A credential newer than the current one, from the source, or None (W1140).

        Newer means it lapses later, or, when neither names a time, carries a
        different secret. A source that fails, returns something else, or
        returns the credential the session already holds gives None, and the
        renewal waits and asks again. Without a source the renewal reconnects
        with the credential it has, as before.
        """

        source = self._credential_source
        if source is None:
            return self.credential
        attempt = HandshakeAttempt(
            connection_generation=self._connection_generation,
            attempt=0,
            renewal=True,
        )
        started = time.monotonic()
        try:
            resolved = source(attempt)
            if inspect.isawaitable(resolved):
                resolved = await resolved
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the session keeps its socket and asks again
            logger.warning(
                "Data Bus socket lifecycle event=session_renewal_credential_unavailable "
                "connection_generation=%d error=%s source_seconds=%.3f%s",
                self._connection_generation,
                type(exc).__name__,
                time.monotonic() - started,
                self._lifecycle_log_suffix(),
            )
            return None
        if not isinstance(resolved, DataBusCredential):
            logger.warning(
                "Data Bus socket lifecycle event=session_renewal_credential_unavailable "
                "connection_generation=%d error=NotACredential source_seconds=%.3f%s",
                self._connection_generation,
                time.monotonic() - started,
                self._lifecycle_log_suffix(),
            )
            return None
        current = self.credential
        try:
            fresh_expiry = int(getattr(resolved, "session_expires_at", 0) or 0)
        except (TypeError, ValueError):
            fresh_expiry = 0
        current_expiry = self._session_expiry()
        if fresh_expiry and current_expiry:
            newer = fresh_expiry > current_expiry
        else:
            newer = resolved.auth_payload() != current.auth_payload()
        if not newer:
            return None
        logger.info(
            "Data Bus socket lifecycle event=session_renewal_credential "
            "connection_generation=%d source_seconds=%.3f%s",
            self._connection_generation,
            time.monotonic() - started,
            self._lifecycle_log_suffix(),
        )
        return resolved

    async def _retire_transport(self, socket: Any, *, graceful: bool) -> None:
        """Close a replaced transport, and release its resources whatever happens.

        The client owns the old transport until its network resources are
        gone. A graceful disconnect gets a bounded time; when it times out,
        fails, is skipped because too many transports are retiring, or is
        cancelled by close(), the release still runs.
        """

        try:
            if graceful:
                await asyncio.wait_for(
                    socket.disconnect(), timeout=_RETIRE_TRANSPORT_GRACE_SECONDS
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the transport is already replaced
            logger.info(
                "Data Bus socket lifecycle event=silent_transport_close_failed "
                "error=%s%s",
                type(exc).__name__,
                self._lifecycle_log_suffix(),
            )
        finally:
            # The release is its own task: cancelling this retirement, as
            # close() does, never stops a release that has started.
            release = self._start_release(socket)
            if release is not None:
                await asyncio.shield(release)

    def _start_release(
        self, socket: Any, *, again: bool = False
    ) -> asyncio.Task[None] | None:
        """The release of ``socket``, started now unless one is running or done.

        None when ``socket`` is already released. ``again`` starts a new one
        when the last release ended without closing the transport's HTTP
        session; close() asks for that once.
        """

        if socket in self._released_transports:
            return None
        task = self._release_tasks.get(socket)
        if task is None or (again and task.done()):
            task = asyncio.ensure_future(self._release_transport(socket))
            self._release_tasks[socket] = task
        return task

    async def _release_step(self, step: str, run: Callable[[], Awaitable[Any]]) -> bool:
        """Run one bounded release step; True when it was cancelled.

        A failed or cancelled step never skips the steps after it.
        """

        try:
            await run()
        except asyncio.CancelledError:
            return True
        except Exception as exc:  # noqa: BLE001 - the next steps still run
            logger.warning(
                "Data Bus socket lifecycle event=silent_transport_release_failed "
                "step=%s error=%s%s",
                step,
                type(exc).__name__,
                self._lifecycle_log_suffix(),
            )
        return False

    @staticmethod
    def _mark_transport_disconnected(socket: Any, eio: Any) -> None:
        """Leave a released transport's state saying what it is: disconnected.

        Engine.IO's abort sets this itself before anything that can block. When
        the abort never got that far, its loops are already cancelled and its
        HTTP session closed, so only the bookkeeping is left: the Engine.IO
        state, its process-wide list of connected clients, and Socket.IO's flag.
        """

        if getattr(eio, "state", "disconnected") != "disconnected":
            eio.state = "disconnected"
            try:
                from engineio import base_client

                base_client.connected_clients.remove(eio)
            except (ImportError, AttributeError, ValueError):
                pass
        if getattr(socket, "connected", False) is True:
            socket.connected = False

    async def _release_transport(self, socket: Any) -> None:
        """Abort a retired transport's Engine.IO session and close its resources.

        First Engine.IO's own abort, which marks the session disconnected and
        closes its WebSocket and HTTP session without waiting for the read
        loop. Whatever that leaves running is then cancelled and closed:
        closing the aiohttp session closes every connection it holds, the
        WebSocket included. So nothing of the old transport stays open even
        when its disconnect never returned. Every step is bounded and runs
        even when an earlier one failed or was cancelled; the transport counts
        as released only once its HTTP session is closed.
        """

        cancelled = False
        eio = getattr(socket, "eio", None)
        if eio is not None:
            if getattr(eio, "state", "") == "connected":
                cancelled |= await self._release_step(
                    "abort",
                    lambda: asyncio.wait_for(
                        eio.disconnect(abort=True),
                        timeout=_RETIRE_TRANSPORT_GRACE_SECONDS,
                    ),
                )
            loops = [
                task
                for task in (
                    getattr(eio, "read_loop_task", None),
                    getattr(eio, "write_loop_task", None),
                )
                if isinstance(task, asyncio.Future) and not task.done()
            ]
            for task in loops:
                task.cancel()
            if loops:
                cancelled |= await self._release_step(
                    "loops",
                    lambda: asyncio.wait(loops, timeout=_RETIRE_TRANSPORT_GRACE_SECONDS),
                )
            http = getattr(eio, "http", None)
            if (
                http is not None
                and not getattr(eio, "external_http", False)
                and not http.closed
            ):
                cancelled |= await self._release_step(
                    "http",
                    lambda: asyncio.wait_for(
                        http.close(), timeout=_RETIRE_TRANSPORT_GRACE_SECONDS
                    ),
                )
            self._mark_transport_disconnected(socket, eio)
        http = getattr(eio, "http", None) if eio is not None else None
        if http is None or getattr(http, "closed", True):
            try:
                self._released_transports.add(socket)
            except TypeError:  # pragma: no cover - a socket that cannot be weakly referenced
                pass
            # Verifiably released: the client stops owning it. Only this
            # release's own entry is removed, never a newer retry's.
            if self._release_tasks.get(socket) is asyncio.current_task():
                del self._release_tasks[socket]
        else:
            logger.warning(
                "Data Bus socket lifecycle event=silent_transport_release_incomplete%s",
                self._lifecycle_log_suffix(),
            )
        if cancelled:
            raise asyncio.CancelledError()

    @property
    def connection_generation(self) -> int:
        return self._connection_generation

    @property
    def socket_id(self) -> str:
        return self._socket_id

    def _connection_evidence(self) -> dict[str, Any]:
        return {
            "connection_generation": self._connection_generation,
            "socket_id": self._socket_id,
            "connection_active": self.connected,
        }

    def _wait_evidence(
        self,
        *,
        disconnects_at_start: int,
        waited_from: float,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        """The transport as a timed-out wait left it, beside the request start.

        ``connection`` in the error describes the transport when the request
        began. These fields describe it when the wait ended: whether it
        dropped meanwhile, and how late the timer fired. A timer that fires
        well after its deadline means the event loop or the process was not
        running, which no transport timeout can explain (W448).
        """

        elapsed = max(0.0, time.monotonic() - waited_from)
        return {
            "connection_generation_at_failure": self._connection_generation,
            "socket_id_at_failure": self._socket_id,
            "connection_active_at_failure": self.connected,
            "disconnected_during_request": (
                self._disconnect_count != disconnects_at_start
            ),
            "timeout_seconds": round(timeout_seconds, 3),
            "timer_overrun_seconds": round(max(0.0, elapsed - timeout_seconds), 3),
        }

    def _lifecycle_log_suffix(self) -> str:
        return "".join(
            f" {key}={json.dumps(value, ensure_ascii=True, separators=(',', ':'))}"
            for key, value in self._lifecycle_labels
        )

    def _current_socket_id(self, socket: Any | None = None) -> str:
        selected = self.socket if socket is None else socket
        get_sid = getattr(selected, "get_sid", None)
        if callable(get_sid):
            try:
                value = get_sid()
            except (KeyError, TypeError, ValueError):
                value = ""
            if value:
                return str(value)
        return str(getattr(selected, "sid", "") or "")

    async def _on_connect(self, socket: Any, token: object) -> None:
        if self._closed or not self._socket_is_active(socket, token):
            logger.info(
                "Data Bus socket lifecycle event=late_connect_ignored "
                "connection_generation=%d%s",
                self._connection_generation,
                self._lifecycle_log_suffix(),
            )
            return
        previous_generation = self._connection_generation
        previous_socket_id = self._socket_id
        self._connection_generation += 1
        self._socket_id = self._current_socket_id(socket)
        self._episode_attempt = 0
        self._episode_refusal = None
        self._episode_refused = False
        self._disconnected_at = None
        renewed = self._renewing
        self._renewing = False
        self._note_inbound(token)
        self._connected.set()
        outcome = self._namespace_outcome
        if outcome is not None and not outcome.done():
            outcome.set_result(("connected", None))
        logger.info(
            "Data Bus socket lifecycle event=%s connection_generation=%d "
            "socket_id=%s previous_generation=%d previous_socket_id=%s%s",
            "session_renewed" if renewed else (
                "reconnected" if previous_generation else "connected"
            ),
            self._connection_generation,
            self._socket_id or "unassigned",
            previous_generation,
            previous_socket_id or "none",
            self._lifecycle_log_suffix(),
        )
        self._schedule_session_renewal(socket, token)

    async def _on_connect_error(
        self, socket: Any, token: object, data: Any = None
    ) -> None:
        if self._closed or not self._socket_is_active(socket, token):
            logger.info(
                "Data Bus socket lifecycle event=late_connect_error_ignored "
                "connection_generation=%d%s",
                self._connection_generation,
                self._lifecycle_log_suffix(),
            )
            return
        self._connect_refusal = _refusal_payload(data)
        self._episode_refusal = dict(self._connect_refusal)
        self._episode_refused = True
        outcome = self._namespace_outcome
        if outcome is not None and not outcome.done():
            outcome.set_result(("refused", dict(self._connect_refusal)))
        logger.warning(
            "Data Bus socket lifecycle event=%s attempted_generation=%d "
            "socket_id=%s current_generation=%d current_socket_id=%s "
            "connection_active=%s generation_replaced=false reason=%s%s",
            "reconnect_refused" if self._connection_generation else "connect_refused",
            self._connection_generation + 1,
            self._current_socket_id(socket) or "unassigned",
            self._connection_generation,
            self._socket_id or "none",
            str(self.connected).lower(),
            _connection_reason(data),
            self._lifecycle_log_suffix(),
        )

    async def _on_disconnect(
        self, socket: Any, token: object, *args: Any
    ) -> None:
        if not self._socket_is_active(socket, token):
            logger.info(
                "Data Bus socket lifecycle event=late_disconnect_ignored "
                "connection_generation=%d%s",
                self._connection_generation,
                self._lifecycle_log_suffix(),
            )
            return
        self._connected.clear()
        self._cancel_session_renewal()
        self._disconnect_count += 1
        self._disconnected_at = time.monotonic()
        reason = _connection_reason(args[0] if args else None)
        logger.info(
            "Data Bus socket lifecycle event=disconnected connection_generation=%d "
            "socket_id=%s reason=%s%s",
            self._connection_generation,
            self._socket_id or "unassigned",
            reason,
            self._lifecycle_log_suffix(),
        )
        self._queue_event(
            {
                "type": "app_foundation.data_bus.disconnected",
                "timestamp": int(time.time()),
                **self._connection_evidence(),
                "reason": reason,
            }
        )
        if self._owns_reconnect:
            self._deactivate_socket(socket, token)
        if (
            self._owns_reconnect
            and self._connection_generation
            and not self._closed
            and self._terminal_refusal is None
            and (self._reconnect_task is None or self._reconnect_task.done())
        ):
            self._reconnect_task = asyncio.create_task(self._reconnect())

    def set_event_hook(self, key: str, hook: Callable[[dict[str, Any]], Any] | None) -> None:
        """Call ``hook`` with every queued push event as it arrives, beside the queue ``wait_for_event`` reads.

        One hook per ``key``: setting it again replaces it, ``None`` removes it. A hook must not block; it may
        schedule work. A failing hook is logged and never stops delivery. A hook that returns ``True`` consumes
        the event: every hook still sees it, but it is not queued for ``wait_for_event``, so content that must
        live only where its hook put it (W1068: a console read's input) leaves no copy in the generic queue.
        """

        if hook is None:
            self._event_hooks.pop(key, None)
        else:
            self._event_hooks[key] = hook

    def set_room_hook(self, key: str, hook: Callable[[str, dict[str, Any]], Any] | None) -> None:
        """Call ``hook(kind, data)`` for each room event on the current socket: ``"message"`` with
        ``{room_id, generation, from, n, data}``, ``"closed"`` with ``{room_id, code}``. One hook per key; ``None``
        removes it. A hook must not block; a failing hook is logged by type and never stops the others."""

        if hook is None:
            self._room_hooks.pop(key, None)
        else:
            self._room_hooks[key] = hook

    def _on_room_event(self, socket: Any, token: object, kind: str, payload: Any) -> None:
        if not self._socket_is_active(socket, token):
            return
        self._note_inbound(token)
        data = _mapping(payload)
        for hook in list(getattr(self, "_room_hooks", {}).values()):
            try:
                hook(kind, dict(data))
            except Exception as exc:  # noqa: BLE001 - a hook never stops delivery; its content is never logged
                logger.warning("Data Bus room hook failed error=%s", type(exc).__name__)

    async def room_join(self, room_id: str) -> dict[str, Any]:
        """Join a room as its Card member (no token: ingress admits this exact registration). The ingress answer,
        ``{"ok": True, ...}`` or ``{"ok": False, "error": <code>}``; never raises for a refusal."""

        return await self._room_call(ROOM_JOIN_EVENT, {"room_id": str(room_id)})

    async def room_send(self, room_id: str, data: Mapping[str, Any], *, n: int | None = None,
                        snapshot_member: str | None = None, snapshot_generation: str | None = None) -> dict[str, Any]:
        """Send one message (at most 16 KiB of JSON) to the room's other member: delivery is at most once, and
        ``room_peer_absent`` means nobody holds it now. The answer as for ``room_join``.

        In a room open to the owner's browsers, ``snapshot_member`` and ``snapshot_generation`` address a whole screen
        to the one browser that asked for it (its ``snapshot_request``); ``n`` is then that snapshot's boundary."""

        body: dict[str, Any] = {"room_id": str(room_id), "data": dict(data)}
        if n is not None:
            body["n"] = int(n)
        if snapshot_member is not None:
            body["snapshot_member"] = str(snapshot_member)
            body["snapshot_generation"] = str(snapshot_generation or "")
        return await self._room_call(ROOM_SEND_EVENT, body)

    async def _room_call(self, event: str, body: Mapping[str, Any]) -> dict[str, Any]:
        socket = self.socket
        if not self.connected or socket is None:
            return {"ok": False, "error": "room_not_connected"}
        try:
            answer = await socket.call(event, dict(body), timeout=self.ingress_timeout_seconds)
        except Exception as exc:  # noqa: BLE001 - a lost ack is a refusal with a fixed code
            if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or _is_socketio_timeout(exc):
                return {"ok": False, "error": "room_timeout"}
            return {"ok": False, "error": "room_unavailable"}
        answer = _mapping(answer)
        if answer.get("ok") is True:
            return answer
        return {"ok": False, "error": str(answer.get("error") or "room_refused")}

    def has_event_hook(self, key: str) -> bool:
        """Whether a hook is set under ``key`` now."""

        return key in getattr(self, "_event_hooks", {})

    def _queue_event(self, event: Mapping[str, Any]) -> None:
        consumed = False
        for hook in list(getattr(self, "_event_hooks", {}).values()):
            try:
                consumed = hook(dict(event)) is True or consumed
            except Exception:  # noqa: BLE001 - a hook never stops delivery
                logger.exception("Data Bus event hook failed")
        if consumed:
            return
        if self._events.full():
            try:
                self._events.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._events.put_nowait(dict(event))

    async def _on_service_event(
        self, socket: Any, token: object, payload: Any
    ) -> None:
        if not self._socket_is_active(socket, token):
            return
        self._note_inbound(token)
        envelope = _mapping(payload)
        body = _mapping(envelope.get("data"))
        message_id = str(body.get("message_id") or "").strip()
        event_type = str(envelope.get("type") or "").strip()
        future = self._pending.get(message_id) if message_id else None
        if event_type.startswith("kdcube.data_bus."):
            # Data Bus receipts fan out to the authenticated session so a
            # reconnecting peer can observe them. They are still replies,
            # never application push events. A client with no matching
            # in-flight request must ignore the receipt instead of waking its
            # host loop for another peer's operation.
            if future is None:
                return
            if event_type == "kdcube.data_bus.accepted":
                return
            terminal = _mapping(body.get("data"))
            if event_type == "kdcube.data_bus.error":
                outcome = DataBusOutcome(
                    message_id=message_id,
                    status="error",
                    subject=str(body.get("subject") or ""),
                    object_ref=str(body.get("object_ref") or ""),
                    data={},
                    error=terminal,
                    envelope=envelope,
                )
            else:
                outcome = DataBusOutcome(
                    message_id=message_id,
                    status=(
                        "conflict"
                        if event_type == "kdcube.data_bus.conflict"
                        else "ok"
                    ),
                    subject=str(body.get("subject") or ""),
                    object_ref=str(body.get("object_ref") or ""),
                    data=terminal,
                    error=None,
                    envelope=envelope,
                )
            if not future.done():
                future.set_result(outcome)
            return
        self._queue_event(envelope)

    async def connect(self) -> None:
        if self._closed:
            raise DataBusClientError(
                "data_bus_client_closed", "The Data Bus client is already closed."
            )
        if self._terminal_refusal is not None:
            # Terminal has no reset: the owner closes this client and builds a
            # new one, for example with a new credential (W573).
            raise DataBusClientError(
                str(self._terminal_refusal["code"]),
                "The Data Bus client stopped after a permanent refusal; close it and create a new one.",
                details={"terminal_refusal": dict(self._terminal_refusal)},
            )
        if self._expired():
            if isinstance(self.credential, DataBusClaim):
                code = "data_bus_claim_expired"
                message = "The federated Data Bus claim is expired."
            else:
                code = "data_bus_credential_expired"
                message = "The Data Bus credential is expired."
            raise DataBusClientError(
                code,
                message,
                details={"expires_at": self._client_side_expiry},
            )
        await self._connect_namespace()

    async def _connect_namespace(self) -> None:
        """Open the transport, then own the namespace outcome and its deadline."""

        socket, socket_token = self._socket_for_namespace_attempt()
        self._connect_refusal = None
        loop = asyncio.get_running_loop()
        outcome: asyncio.Future[tuple[str, dict[str, Any] | None]] = (
            loop.create_future()
        )
        self._namespace_outcome = outcome
        self._attempt_started_at = time.monotonic()
        try:
            # The auth is a coroutine function, not a payload: python-socketio
            # resolves a callable once per namespace handshake, on this connect
            # and on every reconnect it runs itself, so each handshake can
            # present the credential that is valid at that moment.
            await socket.connect(
                self.platform_url,
                socketio_path="socket.io",
                transports=["websocket", "polling"],
                auth=self._handshake_auth,
                # Return once Engine.IO is open. App Foundation waits below
                # for its own connect/connect_error outcome, so Socket.IO
                # cannot race a late namespace callback with private timeout
                # cleanup or silently restore its one-second reconnect bound.
                wait=False,
            )
        except Exception as exc:
            if self._namespace_outcome is outcome:
                self._namespace_outcome = None
            refusal = self._connect_refusal
            self._deactivate_socket(socket, socket_token)
            logger.warning(
                "Data Bus socket lifecycle event=connect_failed attempted_generation=%d "
                "transport_failed=%s refusal=%s error_chain=%s %s%s",
                self._connection_generation + 1,
                str(_transport_failed(exc)).lower(),
                str(refusal is not None).lower(),
                _failure_chain(exc),
                _failure_facts(exc),
                self._lifecycle_log_suffix(),
            )
            if refusal is None or _transport_failed(exc):
                # The transport failed before the server answered. python-socketio
                # still fires connect_error for that, with "Connection error", so
                # the refusal it left says nothing about the server. During a
                # platform restart the ingress answers the upgrade with 404 and
                # reading it as a refusal ended the relay process (dev-main,
                # 2026-09-26 03:55Z). Callers classify this as transient.
                self._connect_refusal = None
                self._episode_refusal = None
                raise
            raise DataBusIngressRejected(
                str(refusal.get("code") or "data_bus_connect_refused"),
                str(refusal.get("message") or "The Data Bus refused this connection."),
                details=refusal,
            ) from exc
        try:
            state, refusal = await asyncio.wait_for(
                asyncio.shield(outcome),
                timeout=self.namespace_admission_timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            logger.warning(
                "Data Bus socket lifecycle event=namespace_admission_timeout "
                "attempted_generation=%d timeout_seconds=%s%s",
                self._connection_generation + 1,
                self.namespace_admission_timeout_seconds,
                self._lifecycle_log_suffix(),
            )
            self._deactivate_socket(socket, socket_token)
            await socket.disconnect()
            try:
                from socketio.exceptions import ConnectionError as SocketIOConnectionError
            except ImportError:  # pragma: no cover - connect requires the extra
                raise
            raise SocketIOConnectionError(
                "One or more namespaces failed to connect"
            ) from exc
        finally:
            if self._namespace_outcome is outcome:
                self._namespace_outcome = None
        if state == "refused":
            self._deactivate_socket(socket, socket_token)
            await socket.disconnect()
            refusal = dict(refusal or {})
            raise DataBusIngressRejected(
                str(refusal.get("code") or "data_bus_connect_refused"),
                str(refusal.get("message") or "The Data Bus refused this connection."),
                details=refusal,
            )

    def _notify_terminal_refusal(self) -> None:
        callback = self._on_terminal_refusal
        if callback is None or self._terminal_refusal is None:
            return
        try:
            callback(dict(self._terminal_refusal))
        except Exception:  # noqa: BLE001 - the owner's fault never restarts the loop
            logger.warning(
                "Data Bus terminal refusal callback failed%s",
                self._lifecycle_log_suffix(),
                exc_info=True,
            )

    def _refusal_is_permanent(self, error: BaseException) -> bool:
        classifier = self._refusal_classifier
        if classifier is None:
            return False
        try:
            return bool(classifier(error))
        except Exception:  # noqa: BLE001 - a faulty classifier never ends recovery
            logger.warning(
                "Data Bus refusal classifier failed; the failure is treated as transient%s",
                self._lifecycle_log_suffix(),
                exc_info=True,
            )
            return False

    async def _reconnect(self) -> None:
        """Retry a dropped production socket without Socket.IO's wait default."""

        floor = self._reconnect_delay_seconds
        cap = floor
        delay = floor
        attempt = 0
        try:
            # A terminal client never reconnects; the fence holds however the
            # loop is entered (W573).
            while not self._closed and self._terminal_refusal is None:
                await asyncio.sleep(delay)
                if self._closed or self._terminal_refusal is not None:
                    return
                try:
                    await self._connect_namespace()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - reconnect stays resident
                    if self._terminal_refusal is None and self._refusal_is_permanent(exc):
                        self._terminal_refusal = {
                            "state": "refused_permanent",
                            "code": str(getattr(exc, "code", "") or type(exc).__name__),
                            "error_type": type(exc).__name__,
                        }
                        self._notify_terminal_refusal()
                        logger.warning(
                            "Data Bus socket lifecycle event=reconnect_stopped_permanent "
                            "connection_generation=%d code=%s%s",
                            self._connection_generation,
                            self._terminal_refusal["code"],
                            self._lifecycle_log_suffix(),
                        )
                        return
                    attempt += 1
                    cap = min(cap * 2, _RECONNECT_DELAY_MAX_SECONDS)
                    delay = _jittered_reconnect_delay(cap, floor)
                    retry_at = datetime.now(timezone.utc).timestamp() + delay
                    # Said with when it tries again. Only a failure nothing
                    # answered is "unanswered"; it is never guessed as a rate
                    # limit (no status came).
                    logger.warning(
                        "Data Bus socket lifecycle event=reconnect_attempt_failed "
                        "code=%s attempt=%d retry_at=%s "
                        "connection_generation=%d delay_seconds=%g error=%s %s%s",
                        _reconnect_failure_code(exc),
                        attempt,
                        datetime.fromtimestamp(retry_at, timezone.utc).isoformat(timespec="seconds"),
                        self._connection_generation,
                        delay,
                        type(exc).__name__,
                        _failure_facts(exc),
                        self._lifecycle_log_suffix(),
                    )
                    continue
                return
        finally:
            if asyncio.current_task() is self._reconnect_task:
                self._reconnect_task = None
                # A transport can drop immediately after its namespace
                # callback, before this task unwinds. _on_disconnect cannot
                # replace a reconnect task that is still running, so close
                # that narrow handoff race here.
                if (
                    self._owns_reconnect
                    and not self._closed
                    and not self.connected
                    and self._terminal_refusal is None
                ):
                    self._reconnect_task = asyncio.create_task(self._reconnect())

    async def _handshake_auth(self) -> dict[str, Any]:
        """The auth payload for one handshake, resolved when the transport is up.

        The first handshake presents the credential this client was built
        with. Every later one is a reconnect: it asks the credential source,
        when there is one, for the credential valid now, and presents the
        previous credential when the source fails, so a token endpoint that
        cannot be reached does not also end the reconnect.
        """

        self._handshakes += 1
        preminted = self._renewal_credential
        self._renewal_credential = None
        if self._handshakes == 1 or self._credential_source is None:
            return self.credential.auth_payload()
        if preminted is not None and self._renewing and self._episode_attempt == 0:
            # The renewal's first handshake presents the credential it obtained
            # before dropping the transport; asking the source again would mint
            # a second bearer for the same renewal.
            self._episode_attempt += 1
            try:
                self._adopt_credential(preminted)
            except Exception:  # noqa: BLE001 - fall through to the source, as any reconnect
                self._episode_attempt -= 1
                logger.warning(
                    "Data Bus socket lifecycle event=handshake_credential_unavailable "
                    "attempt=1 connection_generation=%d: the renewal's credential "
                    "was refused; asking the source%s",
                    self._connection_generation,
                    self._lifecycle_log_suffix(),
                    exc_info=True,
                )
            else:
                logger.info(
                    "Data Bus socket lifecycle event=handshake attempt=1 "
                    "connection_generation=%d credential=renewed after_refusal=false%s",
                    self._connection_generation,
                    self._lifecycle_log_suffix(),
                )
                return self.credential.auth_payload()
        # python-socketio asks for the auth once Engine.IO is open, so the
        # time since the attempt began is the transport's, and the source's
        # own time is measured apart. A reconnect that takes tens of seconds
        # then says which of the two it was waiting on.
        entered = time.monotonic()
        started = self._attempt_started_at
        dropped_at = self._disconnected_at
        self._episode_attempt += 1
        attempt = HandshakeAttempt(
            connection_generation=self._connection_generation,
            attempt=self._episode_attempt,
            previous_refusal=(
                dict(self._episode_refusal) if self._episode_refusal else None
            ),
            renewal=self._renewing,
        )
        # The value describes only the immediately preceding handshake. A
        # refusal from this attempt will set it again in _on_connect_error;
        # a transport failure or timeout must leave the next attempt with no
        # claimed server answer.
        self._episode_refusal = None
        presented = "resolved"
        try:
            resolved = self._credential_source(attempt)
            if inspect.isawaitable(resolved):
                resolved = await resolved
            self._adopt_credential(resolved)
        except Exception:  # noqa: BLE001 - the reconnect goes on with what it has
            presented = "previous"
            logger.warning(
                "Data Bus socket lifecycle event=handshake_credential_unavailable "
                "attempt=%d connection_generation=%d: presenting the previous "
                "credential%s",
                attempt.attempt,
                attempt.connection_generation,
                self._lifecycle_log_suffix(),
                exc_info=True,
            )
        resolved_at = time.monotonic()
        logger.info(
            "Data Bus socket lifecycle event=handshake attempt=%d "
            "connection_generation=%d credential=%s after_refusal=%s "
            "since_disconnect_seconds=%s transport_open_seconds=%s "
            "bearer_resolve_seconds=%.3f%s",
            attempt.attempt,
            attempt.connection_generation,
            presented,
            str(attempt.previous_refusal is not None).lower(),
            "unknown" if dropped_at is None else f"{entered - dropped_at:.3f}",
            "unknown" if started is None else f"{entered - started:.3f}",
            resolved_at - entered,
            self._lifecycle_log_suffix(),
        )
        return self.credential.auth_payload()

    def _adopt_credential(self, resolved: Any) -> None:
        """Make ``resolved`` the current credential, or refuse it.

        The source may renew the secret. It may not move the session to
        another tenant, project or bundle: that is a different session, and
        a handshake that presented it would fail somewhere that does not name
        the cause.
        """

        if not isinstance(resolved, DataBusCredential):
            raise TypeError(
                "the credential source returned "
                f"{type(resolved).__name__}, not a Data Bus credential"
            )
        current = self.credential
        for name in ("tenant", "project", "bundle_id"):
            if getattr(resolved, name) != getattr(current, name):
                raise ValueError(
                    f"the credential source changed {name} for an open session"
                )
        self.credential = resolved
        self.claim = resolved

    async def wait_until_connected(self, timeout_seconds: float) -> bool:
        """True when the socket is connected within ``timeout_seconds``.

        App Foundation reconnects its production socket after a drop. An owner
        that would otherwise tear this client down and open a new one waits
        here first, for the bound it accepts, and keeps the session when the
        socket comes back.
        """

        if self.connected:
            return True
        if self._closed:
            return False
        try:
            await asyncio.wait_for(
                self._connected.wait(), timeout=max(0.0, float(timeout_seconds))
            )
        except asyncio.TimeoutError:
            return False
        return self.connected

    async def close(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._connected.clear()
            renewal_task = self._renewal_task
            self._renewal_task = None
            if renewal_task is not None and renewal_task is not asyncio.current_task():
                renewal_task.cancel()
                await asyncio.gather(renewal_task, return_exceptions=True)
            reconnect_task = self._reconnect_task
            if reconnect_task is not None and reconnect_task is not asyncio.current_task():
                reconnect_task.cancel()
                await asyncio.gather(reconnect_task, return_exceptions=True)
            # Cancelling a retirement never stops its release. A retirement
            # cancelled before it ran never started one, so close() starts it,
            # then waits for every release to end; each step is bounded.
            retiring = dict(self._retiring_transports)
            for task in retiring:
                task.cancel()
            if retiring:
                await asyncio.gather(*retiring, return_exceptions=True)
            for old in retiring.values():
                self._start_release(old)
            # A release that ended with the HTTP session still open is not
            # done: the client still owns that transport and tries once more.
            for old in list(self._release_tasks.keys()):
                self._start_release(old, again=True)
            releases = [task for task in self._release_tasks.values() if not task.done()]
            if releases:
                await asyncio.gather(*releases, return_exceptions=True)
            if self.socket in self._release_tasks or self.socket in self._released_transports:
                # The reconnect had not replaced the retired transport yet; its
                # release already ran.
                pass
            elif callable(shutdown := getattr(self.socket, "shutdown", None)):
                # python-socketio disconnect() is a no-op while disconnected and
                # leaves its reconnect task alive. shutdown() covers both the
                # connected and reconnecting states and waits for that task to end.
                await shutdown()
            else:  # pragma: no cover - compatibility with older socket factories
                await self.socket.disconnect()
            logger.info(
                "Data Bus socket lifecycle event=closed connection_generation=%d "
                "socket_id=%s%s",
                self._connection_generation,
                self._socket_id or "unassigned",
                self._lifecycle_log_suffix(),
            )

    async def request(
        self,
        *,
        subject: str,
        object_ref: str,
        payload: Mapping[str, Any],
        idempotency_key: str,
        message_id: str | None = None,
        timeout_seconds: float | None = None,
        timing_observer: RequestTimingObserver | None = None,
    ) -> DataBusOutcome:
        if not self.connected:
            raise DataBusClientError(
                "data_bus_not_connected",
                "The Data Bus session is not connected.",
                details=self._connection_evidence(),
            )
        resolved_message_id = str(message_id or uuid.uuid4())
        connection = self._connection_evidence()
        disconnects_at_start = self._disconnect_count
        loop = asyncio.get_running_loop()
        future: asyncio.Future[DataBusOutcome] = loop.create_future()
        self._pending[resolved_message_id] = future
        accepted = False
        sent_on = self.socket
        sent_token = self._active_socket_token
        timing_started = time.monotonic() if timing_observer is not None else 0.0

        def observe(phase: RequestTimingPhase) -> None:
            if timing_observer is None:
                return
            try:
                # Existing callers may use non-UUID request IDs. They continue
                # to work, but such IDs must never enter this diagnostic path.
                diagnostic_id = str(uuid.UUID(resolved_message_id))
                observation = RequestTiming(
                    message_id=diagnostic_id,
                    phase=phase,
                    utc=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                    elapsed_seconds=max(0.0, time.monotonic() - timing_started),
                )
                returned = timing_observer(observation)
                # An accidentally async observer is not scheduled or awaited.
                if inspect.iscoroutine(returned):
                    returned.close()
            except (Exception, asyncio.CancelledError):
                # Diagnostic failure, including observer cancellation, cannot
                # cancel or replace the business operation's result.
                pass

        try:
            observe(RequestTimingPhase.START)
            waited_from = time.monotonic()
            try:
                observe(RequestTimingPhase.SEND)
                ack = await sent_on.call(
                    "data_bus.publish",
                    {
                        "schema": "kdcube.data_bus.ingress.v1",
                        "bundle_id": self.credential.bundle_id,
                        "messages": [
                            {
                                "message_id": resolved_message_id,
                                "subject": str(subject),
                                "object_ref": str(object_ref),
                                "idempotency_key": str(idempotency_key),
                                "payload": dict(payload),
                                "client": {"kind": "app-foundation.data-bus"},
                            }
                        ],
                    },
                    timeout=self.ingress_timeout_seconds,
                )
            except Exception as exc:
                if (
                    not isinstance(exc, (asyncio.TimeoutError, TimeoutError))
                    and not _is_socketio_timeout(exc)
                ):
                    raise
                if future.done() and not future.cancelled():
                    observe(RequestTimingPhase.OUTCOME)
                    return future.result()
                evidence = self._wait_evidence(
                    disconnects_at_start=disconnects_at_start,
                    waited_from=waited_from,
                    timeout_seconds=self.ingress_timeout_seconds,
                )
                evidence["silent_transport_replaced"] = False
                if (
                    self._owns_reconnect
                    and not self._closed
                    and sent_token is not None
                    and not evidence["disconnected_during_request"]
                    and evidence["timer_overrun_seconds"]
                    < _SILENT_TRANSPORT_MAX_TIMER_OVERRUN_SECONDS
                    and not self._inbound_since(sent_token, waited_from)
                ):
                    evidence["silent_transport_replaced"] = (
                        await self._replace_silent_transport(
                            sent_on,
                            sent_token,
                            silent_seconds=time.monotonic() - waited_from,
                        )
                    )
                raise DataBusOutcomeUnknown(
                    message_id=resolved_message_id,
                    accepted=False,
                    connection=connection,
                    evidence=evidence,
                ) from exc
            if self._socket_is_active(sent_on, sent_token):
                self._note_inbound(sent_token)
            acknowledgement = _mapping(ack)
            accepted_rows = acknowledgement.get("accepted")
            accepted = bool(
                acknowledgement.get("status") in {"accepted", "partial"}
                and isinstance(accepted_rows, list)
                and any(
                    str(_mapping(row).get("message_id") or "") == resolved_message_id
                    for row in accepted_rows
                )
            )
            if not accepted:
                observe(RequestTimingPhase.REJECTED)
                rejected = acknowledgement.get("rejected")
                details = {
                    "message_id": resolved_message_id,
                    "acknowledgement": acknowledgement,
                    **connection,
                }
                message = "The Data Bus ingress rejected the operation package."
                if isinstance(rejected, list) and rejected:
                    first = _mapping(rejected[0])
                    message = str(first.get("error") or message)
                    details["rejection"] = first
                    if first.get("error_type"):
                        details["error_type"] = str(first["error_type"])
                    if first.get("status") is not None:
                        details["status"] = first["status"]
                    wait = _retry_after_seconds(first)
                    if wait is not None:
                        details["retry_after_seconds"] = wait
                raise DataBusIngressRejected(
                    "data_bus_ingress_rejected", message, details=details
                )
            observe(RequestTimingPhase.ACK)
            outcome_timeout = (
                self.outcome_timeout_seconds
                if timeout_seconds is None
                else max(0.1, float(timeout_seconds))
            )
            waited_from = time.monotonic()
            try:
                outcome = await asyncio.wait_for(
                    asyncio.shield(future), timeout=outcome_timeout
                )
                observe(RequestTimingPhase.OUTCOME)
                return outcome
            except asyncio.TimeoutError as exc:
                raise DataBusOutcomeUnknown(
                    message_id=resolved_message_id,
                    accepted=True,
                    connection=connection,
                    evidence=self._wait_evidence(
                        disconnects_at_start=disconnects_at_start,
                        waited_from=waited_from,
                        timeout_seconds=outcome_timeout,
                    ),
                ) from exc
        except DataBusOutcomeUnknown:
            observe(RequestTimingPhase.UNKNOWN)
            raise
        except asyncio.CancelledError:
            observe(RequestTimingPhase.CANCELLED)
            raise
        except Exception:
            observe(RequestTimingPhase.FAILED)
            raise
        finally:
            self._pending.pop(resolved_message_id, None)
            if not future.done():
                future.cancel()
            observe(RequestTimingPhase.FINISH)

    async def wait_for_event(self, timeout_seconds: float) -> dict[str, Any] | None:
        expiry = self._client_side_expiry
        if expiry:
            remaining = float(expiry) - float(self._clock())
            if remaining <= 0:
                return None
            wait_for = min(float(timeout_seconds), remaining)
        else:
            wait_for = float(timeout_seconds)
        try:
            return await asyncio.wait_for(
                self._events.get(), timeout=max(0.1, wait_for)
            )
        except asyncio.TimeoutError:
            return None


__all__ = [
    "CredentialSource",
    "DataBusClaim",
    "DataBusCredential",
    "DataBusClientError",
    "DataBusIngressRejected",
    "DataBusOutcome",
    "DataBusOutcomeUnknown",
    "DataBusRemoteError",
    "DelegatedCardCredential",
    "FederatedDataBusClient",
    "HandshakeAttempt",
]
