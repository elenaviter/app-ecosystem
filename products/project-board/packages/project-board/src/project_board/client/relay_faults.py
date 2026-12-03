from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..contract.errors import DomainError
from .io import (
    atomic_write_json,
    component,
    exclusive_lock,
    new_id,
    parse_utc,
    read_json,
    utc_now,
)


logger = logging.getLogger(__name__)

RELAY_FAULT_SCHEMA = "problem-board.relay-fault.v1"
DEFAULT_RELAY_FAULT_TTL_SECONDS = 300
MAX_RELAY_FAULT_TTL_SECONDS = 900

# A host operator may exercise only failures the relay already classifies as
# retryable. The switch is not a general exception-injection surface.
INJECTABLE_RELAY_FAULT_CODES = frozenset(
    {
        "data_bus_outcome_unknown",
        "oauth_metadata_request_failed",
        "oauth_profile_lock_timeout",
        "oauth_server_metadata_unavailable",
        "oauth_session_lock_timeout",
        "state_lock_timeout",
        "work_mcp_tool_failed",
        "work_relay_stream_expired",
        "work_relay_transport_unavailable",
    }
)

# Where the relay raises the fault (W574). "channel_open" fails the channel's
# next poll before anything is sent through it. "lose_reply" lets one keyed
# mutation reach the board, then discards the board's reply and every late copy
# of it, so the request must be settled by the board's receipt
# (operation.receipt.get) with no second send. A lost reply is exactly an
# unknown Data Bus outcome, so that mode carries only that code.
CHANNEL_OPEN_MODE = "channel_open"
LOSE_REPLY_MODE = "lose_reply"
RELAY_FAULT_MODES = frozenset({CHANNEL_OPEN_MODE, LOSE_REPLY_MODE})
LOSE_REPLY_CODE = "data_bus_outcome_unknown"


def _fault_mode(value: Any) -> str:
    mode = str(value or CHANNEL_OPEN_MODE)
    if mode not in RELAY_FAULT_MODES:
        raise DomainError(
            "work_relay_fault_mode_invalid",
            "Relay fault injection accepts only the channel_open and lose_reply modes.",
            details={"mode": mode, "allowed_modes": sorted(RELAY_FAULT_MODES)},
        )
    return mode


def _fault_root(config_path: str | Path) -> Path:
    return Path(config_path).expanduser().resolve().parent / "relay-faults"


def _fault_path(config_path: str | Path, worker_name: str) -> Path:
    name = component(worker_name, field="worker_name")
    return _fault_root(config_path) / f"{name}.json"


def _lock_path(config_path: str | Path) -> Path:
    return _fault_root(config_path) / ".lock"


def _validated_record(
    value: Mapping[str, Any],
    *,
    worker_name: str,
) -> dict[str, Any]:
    if value.get("schema") != RELAY_FAULT_SCHEMA:
        raise DomainError(
            "work_relay_fault_record_invalid",
            "The host-local relay fault record has an unsupported schema.",
        )
    if str(value.get("worker_name") or "") != worker_name:
        raise DomainError(
            "work_relay_fault_record_invalid",
            "The host-local relay fault record does not match its worker.",
        )
    component(value.get("fault_id"), field="fault_id")
    code = str(value.get("code") or "")
    if code not in INJECTABLE_RELAY_FAULT_CODES:
        raise DomainError(
            "work_relay_fault_code_invalid",
            "The host-local relay fault record names a non-retryable code.",
            details={"code": code},
        )
    mode = _fault_mode(value.get("mode"))
    if mode == LOSE_REPLY_MODE and code != LOSE_REPLY_CODE:
        raise DomainError(
            "work_relay_fault_record_invalid",
            "A lose_reply relay fault record must carry data_bus_outcome_unknown.",
            details={"code": code},
        )
    if value.get("state") != "armed":
        raise DomainError(
            "work_relay_fault_record_invalid",
            "The host-local relay fault record is not armed.",
        )
    parse_utc(str(value.get("armed_at") or ""))
    parse_utc(str(value.get("expires_at") or ""))
    return {**value, "mode": mode}


def _is_expired(record: Mapping[str, Any]) -> bool:
    return parse_utc(str(record.get("expires_at") or "")) <= datetime.now(
        timezone.utc
    )


def inject_relay_fault(
    config_path: str | Path,
    *,
    worker_name: str,
    code: str,
    ttl_seconds: int = DEFAULT_RELAY_FAULT_TTL_SECONDS,
    mode: str = CHANNEL_OPEN_MODE,
) -> dict[str, Any]:
    """Arm one bounded relay failure (``mode``) in machine-local operator state."""

    normalized_worker = component(worker_name, field="worker_name")
    normalized_code = component(code, field="code")
    if normalized_code not in INJECTABLE_RELAY_FAULT_CODES:
        raise DomainError(
            "work_relay_fault_code_invalid",
            "Relay fault injection accepts only known retryable relay error codes.",
            details={
                "code": normalized_code,
                "allowed_codes": sorted(INJECTABLE_RELAY_FAULT_CODES),
            },
        )
    normalized_mode = _fault_mode(mode)
    if normalized_mode == LOSE_REPLY_MODE and normalized_code != LOSE_REPLY_CODE:
        raise DomainError(
            "work_relay_fault_mode_code_invalid",
            "A lost reply is an unknown Data Bus outcome: use --code data_bus_outcome_unknown "
            "with --mode lose-reply.",
            details={"code": normalized_code, "mode": normalized_mode, "required_code": LOSE_REPLY_CODE},
        )
    seconds = int(ttl_seconds)
    if not 5 <= seconds <= MAX_RELAY_FAULT_TTL_SECONDS:
        raise DomainError(
            "work_relay_fault_ttl_invalid",
            "Relay fault expiry must be between 5 and "
            f"{MAX_RELAY_FAULT_TTL_SECONDS} seconds.",
        )
    now = datetime.now(timezone.utc)
    record = {
        "schema": RELAY_FAULT_SCHEMA,
        "fault_id": new_id("relay_fault"),
        "worker_name": normalized_worker,
        "code": normalized_code,
        "mode": normalized_mode,
        "armed_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(seconds=seconds))
        .isoformat()
        .replace("+00:00", "Z"),
        "state": "armed",
    }
    path = _fault_path(config_path, normalized_worker)
    with exclusive_lock(_lock_path(config_path)):
        existing = read_json(path, required=False)
        if existing:
            try:
                existing = _validated_record(
                    existing, worker_name=normalized_worker
                )
            except DomainError:
                existing = {}
            if existing and not _is_expired(existing):
                raise DomainError(
                    "work_relay_fault_already_armed",
                    "This worker already has an unconsumed relay fault.",
                    status=409,
                    details={"fault_id": str(existing.get("fault_id") or "")},
                )
        atomic_write_json(path, record)
    return record


def clear_relay_fault(
    config_path: str | Path,
    *,
    worker_name: str,
) -> bool:
    path = _fault_path(config_path, worker_name)
    with exclusive_lock(_lock_path(config_path)):
        try:
            path.unlink()
        except FileNotFoundError:
            return False
    return True


def pending_relay_faults(
    config_path: str | Path,
    *,
    worker_names: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    selected = (
        {component(item, field="worker_name") for item in worker_names}
        if worker_names is not None
        else None
    )
    root = _fault_root(config_path)
    records: list[dict[str, Any]] = []
    with exclusive_lock(_lock_path(config_path)):
        for path in sorted(root.glob("*.json")):
            worker_name = path.stem
            if selected is not None and worker_name not in selected:
                continue
            try:
                record = _validated_record(
                    read_json(path), worker_name=worker_name
                )
            except DomainError:
                logger.warning(
                    "Discarding an invalid host-local relay fault record path=%s",
                    path,
                    exc_info=True,
                )
                path.unlink(missing_ok=True)
                continue
            if _is_expired(record):
                path.unlink(missing_ok=True)
                continue
            records.append(record)
    return records


def relay_fault_may_be_armed(config_path: str | Path, *, worker_name: str) -> bool:
    """Whether this worker has a fault file at all: no lock, no read.

    The hot path after every answered mutation asks this first, so with no
    fault armed it costs one existence check.
    """

    return _fault_path(config_path, worker_name).exists()


def consume_relay_fault(
    config_path: str | Path,
    *,
    worker_name: str,
    mode: str = CHANNEL_OPEN_MODE,
) -> dict[str, Any] | None:
    """Remove and return this worker's fault of ``mode`` before the relay raises it.

    A fault of the other mode stays armed for the step that raises it: the
    channel poll never takes a lose_reply fault, and a drained reply never
    takes a channel_open one.
    """

    return consume_relay_fault_after(config_path, worker_name=worker_name, mode=mode)


def consume_relay_fault_after(
    config_path: str | Path,
    *,
    worker_name: str,
    mode: str,
    before: Callable[[Mapping[str, Any]], None] | None = None,
) -> dict[str, Any] | None:
    """Take this worker's armed fault of ``mode`` once ``before(record)`` succeeded.

    ``before`` runs under the fault lock with the armed record and records the
    fault's effect durably (W574: the request's unknown outcome). If it raises,
    the record stays armed and the error propagates, so an effect that was not
    recorded never spends the one-shot fault.
    """

    path = _fault_path(config_path, worker_name)
    with exclusive_lock(_lock_path(config_path)):
        try:
            record = _validated_record(
                read_json(path),
                worker_name=component(worker_name, field="worker_name"),
            )
        except DomainError as exc:
            if exc.code == "field_record_not_found":
                return None
            logger.warning(
                "Discarding an invalid host-local relay fault record worker=%s",
                worker_name,
                exc_info=True,
            )
            path.unlink(missing_ok=True)
            return None
        if _is_expired(record):
            path.unlink(missing_ok=True)
            return None
        if record["mode"] != mode:
            return None
        if before is None:
            path.unlink()
        else:
            # The decision is persisted before its effect: the record is
            # retired first (a spent record is never eligible again), then the
            # effect is recorded. A failed effect re-arms it; a failed removal
            # afterwards leaves an inert spent record, so one fault never
            # affects a second request (W574 review).
            atomic_write_json(path, {**record, "state": "spent", "spent_at": utc_now()})
            try:
                before(record)
            except BaseException:
                try:
                    atomic_write_json(path, record)
                except Exception:  # noqa: BLE001 - the fault stays spent, with no effect
                    logger.warning(
                        "Could not re-arm a host-local relay fault after its effect failed "
                        "worker=%s fault_id=%s; it stays spent",
                        worker_name,
                        record.get("fault_id"),
                        exc_info=True,
                    )
                raise
            try:
                path.unlink()
            except OSError:
                logger.warning(
                    "Could not remove a spent host-local relay fault record worker=%s "
                    "fault_id=%s; it is inert",
                    worker_name,
                    record.get("fault_id"),
                    exc_info=True,
                )
    return {
        **record,
        "state": "consumed",
        "consumed_at": utc_now(),
    }


__all__ = [
    "CHANNEL_OPEN_MODE",
    "DEFAULT_RELAY_FAULT_TTL_SECONDS",
    "INJECTABLE_RELAY_FAULT_CODES",
    "LOSE_REPLY_CODE",
    "LOSE_REPLY_MODE",
    "RELAY_FAULT_MODES",
    "MAX_RELAY_FAULT_TTL_SECONDS",
    "RELAY_FAULT_SCHEMA",
    "clear_relay_fault",
    "consume_relay_fault",
    "consume_relay_fault_after",
    "relay_fault_may_be_armed",
    "inject_relay_fault",
    "pending_relay_faults",
]
