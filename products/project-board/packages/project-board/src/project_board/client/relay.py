from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any, Awaitable, Callable, Iterable, Mapping, Protocol, Sequence

try:
    from service_foundation.host_relay import HostRelayRetryableError
except ImportError:  # pragma: no cover - the relay runtime is a host-side dependency

    class HostRelayRetryableError(RuntimeError):  # type: ignore[no-redef]
        """Fallback so this module imports where no relay runtime is installed."""

        def __init__(self, code: str, message: str) -> None:
            super().__init__(message)
            self.code = str(code or "host_relay_retryable_error")
            self.message = str(message or "The host relay cycle can be retried.")


from .agent_services import is_agent_services_action
from .card_refusal import actionable_card_refusal
from project_board.client.heartbeat_team import TeamRequest, TeamSnapshots
from .heartbeat_reply import ReplyRequest, ReplySnapshots, ReplyDecodeError
from .limit_state import qualify_limit_state, session_with_limit_state, wake_deferred_until
from .limit_state import merge_codex_quota, codex_limit_state
from .codex_quota import (
    worker_use_credits,
    read_codex_quota, account_fingerprint, SOURCE_CODEX_APP_SERVER, QUOTA_REFRESH_SECONDS,
)
from .runtime_model import session_with_runtime_model
from . import builtins_cache, card_link, host_settings, knowledge_reads, machine as machine_card, machine_terminal, pb_update, relay_core_view, relay_resident, relay_transcriber
from .workspace_size import REMEASURE_SECONDS, WorkspaceSizes, directory_bytes  # noqa: F401 - directory_bytes re-exported
from .console_messages import ConsoleMessageCounts
from .work_measures import WorkMeasures
from .worktree_files import (
    MAX_OBSERVED_PATHS as MAX_OBSERVED_PATHS_DEFAULT,
    WorktreeObserverCache,
    observations_signature,
    observe_assignments,
)
from ..contract.errors import PERMANENT_CREDENTIAL_CODES, DomainError
from ..contract.heartbeat_reply import (
    MODEL_SESSION_TIMES_FEATURE, SESSION_TIME_FIELDS, SESSION_TIMES_FEATURE, STORE_READS_CHANGED_FEATURE, reply_features,
)
from ..contract.operation_identity import transport_request_hash
from ..contract.operation_outcomes import require_successful_operation_envelope
from ..contract.worker_operation_contract import (
    RUN_UTILITY_ONLY_OPERATIONS,
    operation_is_read,
    run_utility_only_error,
)
from ..contract.mail_attachments import MAX_MAIL_ATTACHMENT_BYTES, validate_mail_attachment
from ..contract.delivery_failures import resolve_delivery_failure_target
from ..contract.plan_nodes import parse_plan_node_ref
from ..contract.refs import parse_ref
from ..contract.worker_identity import WorkerSessionIdentity, normalize_worker_alias
from ..contract.runtime_account import normalize_runtime_account
from .io import FileLockBusy, content_hash, new_id, parse_utc, read_json, utc_now
from .journals import (
    JournalRefreshCancelled,
    JournalWorkspace,
    MachineHere,
    RepositoryMap,
    repository_entries,
    repository_entry,
    worker_journal_root,
)
from .mail_attachments import normalize_attachment_manifest
from .plan_authority import PLAN_REF_RESOLUTION_SCHEMA
from ..contract.plan_host import NOTE_VIEW_KIND, PLAN_HOST_CONTROL_KINDS
from .host_config import (
    DEFAULT_ALLOWED_PEER_WORKERS,
    DEFAULT_MAILBOX_RECONCILE_INTERVAL_SECONDS,
    TRANSCRIBE_DEFAULT,
    HostRelayConfig,
    WorkerChannelConfig,
    agent_workspace,
    mailbox_reconcile_interval,
    observe_worker_project_attendance,
    profile_name_of,
    remove_worker_channel,
    set_worker_channel_state,
)
from .authorization import PROFILE_METADATA_ABSENT, authorization_observation
from .runtime_account import read_host_login, read_runtime_account
from .runtime_launch import observe_session
from .claude_profile import SessionAccount, read_session_account, resume_profile
from .coordinate_queue import COORDINATE_LEASE_LOST, CoordinateQueue
from .credential_refusal import credential_refused
from .relay_pacing import HANDSHAKE_TIMEOUT_REASON, PACING_FILENAME, RelayPacing, connection_hub_failure_code
from .relay_logging import relay_log_owner
from .relay_trace import DiagnosticWriter, RelayActivityTrace, record_outbox_send
from .wake_trace import record as record_wake, WakeTrace
from .relay_admission import is_namespace_handshake_timeout, is_runtime_unavailable
from .session_delivery import (
    WAKE_EVENT_KINDS,
    notify_agent_session,
    reconcile_agent_session_queue,
)
from .resume_command import build_session_resume_command, resume_details
from .relay_faults import (
    LOSE_REPLY_CODE,
    LOSE_REPLY_MODE,
    consume_relay_fault,
    consume_relay_fault_after,
    pending_relay_faults,
    relay_fault_may_be_armed,
)
from .off_loop import ChannelExecutors, run_off_loop
from .local_work_scanner import LocalWorkScanner
from .relay_failures import (
    RelayStageError,
    failure_message,
    failure_type,
    is_descriptor_exhaustion,
    staged_failure,
)
from .local_state_maintenance import run_local_state_maintenance
from .relay_channel_status import ChannelStatusBook, write_channel_status
from .project_connect import github_repository, local_path
from .project_file_source import ProjectFileSource
from .project_file_edit import FILE_EDIT_KIND, apply_file_edit
from .read_roots import READ_ROOTS_STATE
from .local_store import last_read_summaries
from .outbox_drain import RelayOutboxDrainServer
from .outbox_store import OutboxStore
from .store import WAKE_OVERDUE_GRACE_SECONDS, SharedFieldStore, _seconds_since


logger = logging.getLogger(__name__)

# Per-channel state that must outlive the channel's adapter object, which the relay rebuilds often (dev-main, 7 Dec
# 2026 about 14:24Z: kept on the adapter, the context check ran about 10 times a second across channels and both logs
# repeated, at 106-122% CPU). Keyed by worker name and project id; touched only on the event loop.
_CONTEXT_CHECKED_AT: dict[tuple[str, str], float] = {}
_CONTEXT_OUTCOME: dict[tuple[str, str], str] = {}
_CONTEXT_TASKS: dict[tuple[str, str], "asyncio.Task[str]"] = {}
_PROGRAM_GONE: dict[str, bool] = {}


CONFIG_SCHEMA = "problem-board.host-relay-config.v1"
# W370: the card's view of one listed project file, read from this agent's clone.
FILE_VIEW_KIND = "project.file.read"
FILE_VIEW_MAX_BYTES = 256 * 1024
DEFAULT_CONTROL_KINDS = (
    "assign",
    # W1068: one PM Center console read (relay_core_view).
    "core.view",
    "journal.catalog",
    "journal.read",
    "materialize",
    "ping",
    "project.file.read",
    "project.report",
    "replan",
    "reply",
    "request",
    "resume",
    "stop",
)
# A project's journal ref can name a repository alias this machine never
# mapped. That is LOCAL host policy, decided by the operator, so it must not
# read as a channel failure: raised out of the project cycle it starved every
# control addressed to the worker (a ping waited on a journal alias) and made
# the supervisor drop the Data Bus session each cycle, so the board saw the
# relay flap between connected and stale. The cycle reports the gap and goes
# on to pull controls; journal views refuse with the same code.
LOCAL_JOURNAL_MAPPING_CODES = frozenset(
    {
        "journal_repository_unmapped",
        "journal_repository_root_missing",
        "journal_home_missing",
        "journal_repository_ref_escape",
        "journal_repository_root_invalid",
        "journal_repository_alias_invalid",
        "journal_workspace_link_conflict",
        "journal_index_refresh_failed",
        "journal_index_unavailable",
        "journal_source_changed",
    }
)
# Attendance adapters are rebuilt every cycle, so the once-per-gap log line
# is remembered at module scope, keyed by relay, project, and code.
_reported_journal_gaps: set[tuple[str, str, str]] = set()
# The binding each channel last logged per project (relay, worker, project) ->
# (journal home, revision): the first bind and each rebind get one INFO line,
# so a project that bound is visible in the log, not only one that did not.
_logged_journal_bindings: dict[tuple[str, str, str], tuple[str, int]] = {}
# W304 D13: one event when a project's journal becomes unavailable on this
# machine, one when it is back. The incident lives in a durable record in the
# field store, so a restart never repeats or loses either event.
JOURNAL_NOTICE_KIND = "worker.journal"

# The remote worker-session row is a presence projection, not a replica of the
# host's delivery ledger. Twenty control refs are enough to reconcile recently
# read controls; wake histories remain in the local shared field and never ride
# every heartbeat through the Data Bus stream.
HEARTBEAT_CONTROL_REF_LIMIT = 20
# Adapters built without their channel's store executor (tests, one-shot
# commands) still keep blocking work off the event loop (W461).
_ADAPTER_EXECUTORS = ChannelExecutors(thread_name_prefix="problem-board-adapter")
# W943: a retry or settle of an outbox row whose lease this relay no longer holds.
_OUTBOX_LOST_LEASE_CODES = frozenset({"field_outbox_not_leased", "field_outbox_lease_mismatch"})

# W423: how often the relay re-measures an agent's workspace size (W461:
# held per path by WorkspaceSizes, which the per-poll adapters share).
DISK_USAGE_REMEASURE_SECONDS = REMEASURE_SECONDS

# W458: replay-delivery can change only the recipient and the kind. A refusal of any other
# field is recovered by a fresh send, so the notice must not promise a replay that cannot help.
_REPLAY_CORRECTABLE_FIELDS = ("recipient", "kind")
_RECIPIENT_REFUSAL_CODES = frozenset({"work_worker_not_found"})
_KIND_REFUSAL_CODES = frozenset({"work_mail_kind_invalid"})


# W1249: a sender notice that can never be written (the sender has no mailbox in that project here). Its mail
# settles refused at once instead of retrying the notice for ever.
_PERMANENT_NOTICE_FAILURES = frozenset({"field_worker_not_linked"})


def mail_delivery_failure_guidance(code: str, details: Any = None, *, outbox_id: str = "") -> str:
    """The recovery a delivery_failed notice names for one refusal code: one the tools can do."""
    field = str(details.get("field") or "") if isinstance(details, Mapping) else ""
    outbox = outbox_id or "<outbox-id>"
    if code == "work_project_context_required":
        return (
            "The message was never delivered: worker-to-worker mail needs a project both workers "
            "attend, and replay-delivery cannot add one. Send it again with pb worker send "
            "--project-ref <a project you both attend> and a new idempotency key. No project is "
            "chosen for you."
        )
    if code in _RECIPIENT_REFUSAL_CODES or field == "recipient":
        return (
            "The message was never delivered. Correct the recipient to the stable worker name and "
            f"replay it: pb worker replay-delivery --outbox-id {outbox} --recipient <stable name>."
        )
    if code in _KIND_REFUSAL_CODES or field == "kind":
        return (
            "The message was never delivered. Replay it with a corrected kind: pb worker "
            f"replay-delivery --outbox-id {outbox} --recipient <stable name> --kind <kind>."
        )
    return (
        "The message was never delivered. replay-delivery can change only the recipient and the "
        "kind; to correct any other field, send the message again with the corrected value and a "
        "new idempotency key."
    )


def _sweep_summary_of(workspace: str) -> dict[str, Any] | None:
    """The agent's latest sweep counts (W547): one small file read, never a walk."""

    from .sweep_plan import read_summary

    return read_summary(workspace)


def _disk_usage_of(workspace: str) -> tuple[Any, str] | None:
    """``shutil.disk_usage`` and the resolved path of an existing workspace, else None.

    Blocking file-system calls: the caller runs this off the event loop.
    """

    if not Path(workspace).is_dir():
        return None
    try:
        return shutil.disk_usage(workspace), os.path.realpath(workspace)
    except OSError:
        return None


HEARTBEAT_SESSION_FIELDS = (
    "session_id",
    "state",
    "presence",
    "check_interval_seconds",
    "attached_at",
    "last_inbox_check_at",
    "heartbeat_at",
    "detached_at",
    "last_inbox_result_at",
    "last_mail_settled_at",
    "last_settled_message_ref",
    # W26: the runtime's own usage-limit state, read on this host, so the
    # board says "out of tokens, resets at" instead of reading silence.
    "limit_state",
    # W327: the model and reasoning effort the runtime says it runs with.
    "runtime_model",
    # W334: the wake the relay holds for a limited agent, {since, until, pending}.
    "wake_hold",
    # W405: the explicit recovery of this session's stranded wake, or {}.
    "wake_recovery",
)
HEARTBEAT_SUBSCRIPTION_FIELDS = (
    "adapter",
    "state",
    "last_event_kind",
    "last_attempt_at",
    "last_delivered_at",
    "last_error",
    "revision",
)


def session_with_wake_hold(
    session: Mapping[str, Any], *, hold: Mapping[str, Any] | None, pending: int
) -> dict[str, Any]:
    """The session row with the wake the relay holds for it (W334).

    ``wake_hold`` is ``{since, until, pending}`` while a hold stands and mail
    is waiting, and ``{}`` otherwise, so every heartbeat states it and a
    missed one is corrected by the next. ``pending`` is the count now.
    """

    row = dict(session)
    if hold and hold.get("since") and int(pending or 0) > 0:
        row["wake_hold"] = {
            "since": str(hold.get("since") or ""),
            "until": str(hold.get("until") or ""),
            # The board refuses more than a million; a summary need not.
            "pending": min(int(pending), 1_000_000),
        }
    else:
        row["wake_hold"] = {}
    return row


WAKE_RECOVERY_HEARTBEAT_FIELDS = ("wake_id", "state", "requested_at", "recorded_at", "submission_id")


def session_with_wake_recovery(session: Mapping[str, Any]) -> dict[str, Any]:
    """The session row with the recovery of its stranded wake (W405).

    ``wake_recovery`` is the recovery recorded for the session's outstanding
    wake, and ``{}`` otherwise, so every heartbeat states it and a missed one
    is corrected by the next. A matching receive clears the outstanding wake,
    and with it this field.
    """

    row = dict(session)
    subscription = row.get("subscription") if isinstance(row.get("subscription"), Mapping) else {}
    recovery = subscription.get("wake_recovery")
    outstanding = str(subscription.get("outstanding_wake_id") or "")
    if isinstance(recovery, Mapping) and outstanding and str(recovery.get("wake_id") or "") == outstanding:
        row["wake_recovery"] = {
            field: str(recovery.get(field) or "")
            for field in WAKE_RECOVERY_HEARTBEAT_FIELDS
        }
    else:
        row["wake_recovery"] = {}
    return row


def _reply_resend(response: Mapping[str, Any]) -> frozenset[str]:
    """Fields the Board could not apply from a compact form and asks in full."""

    marker = response.get("heartbeat_reply") if isinstance(response, Mapping) else None
    resend = marker.get("resend") if isinstance(marker, Mapping) else None
    return frozenset(name for name in resend if isinstance(name, str)) if isinstance(resend, list) else frozenset()


def _store_read_stable(summaries: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """A store-read summary without its per-read telemetry (``ms``, ``at``)."""

    return {
        store: {key: value for key, value in summary.items() if key not in {"ms", "at"}}
        for store, summary in summaries.items()
    }


def _store_read_signatures(summaries: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    return {store: content_hash(stable) for store, stable in _store_read_stable(summaries).items()}


def _heartbeat_session_projection(value: Mapping[str, Any]) -> dict[str, Any]:
    """Project local session state onto the remote presence contract."""

    projected = {
        field: value[field]
        for field in HEARTBEAT_SESSION_FIELDS
        if field in value
    }
    projected["last_control_refs"] = list(
        value.get("last_control_refs") or []
    )[-HEARTBEAT_CONTROL_REF_LIMIT:]
    subscription = (
        value.get("subscription")
        if isinstance(value.get("subscription"), Mapping)
        else {}
    )
    projected["subscription"] = {
        field: subscription[field]
        for field in HEARTBEAT_SUBSCRIPTION_FIELDS
        if field in subscription
    }
    return projected


def _with_model_observation(
    sessions: Sequence[Mapping[str, Any]], observation: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    return [
        {**row, **observation}
        if observation and row.get("session_id") == observation["session_id"] else dict(row)
        for row in sessions
    ]


# Upload answers that are the platform's decision about the file itself (too
# large, a type or construct it refuses): the same bytes meet the same
# decision, so asking again only repeats the refusal (W475). Every other
# answer keeps the earlier retry, because the next attempt asks for a new
# upload slot: a rejected or expired upload token (401, 403), a missing slot,
# a timeout, a rate limit or a server error can all pass on that attempt.
_UPLOAD_PERMANENT_STATUSES = frozenset({413, 415, 422})
_UPLOAD_PERMANENT_CODES = frozenset({
    "work_attachment_empty",
    "work_attachment_too_large",
    "work_attachment_rejected",
    "work_attachment_executable_binary_refused",
})
_UPLOAD_ANSWER_BYTES = 8192
_UPLOAD_CODE = re.compile(r"work_attachment_[a-z_]{1,64}")
# The only platform words carried on: the preflight's fixed reasons, matched
# whole. A response body can echo a signed URL, a token or headers, so it is
# never copied; anything unmatched is replaced by a fixed sentence.
_UPLOAD_REASONS = (
    re.compile(r"(Text|SVG) too large: \d{1,12}>\d{1,12}"),
    re.compile(r"Unsupported or unknown type: [a-z0-9.+-]{1,64}/[a-z0-9.+-]{1,64}"),
    re.compile(r"Archives \(ZIP\) are disallowed by policy"),
    re.compile(r"SVG not allowed by policy"),
)
_UPLOAD_REFUSAL_TEXT = {
    400: "The platform refused the upload.",
    413: "The file is larger than the platform accepts.",
    415: "The platform does not accept this file type.",
    422: "The file failed the platform's content checks.",
}


def _upload_refusal(status: int, body: bytes) -> tuple[str, list[str]]:
    """The answer's error code and preflight reasons, only where they are allowlisted."""

    try:
        answer = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "", []
    error = answer.get("error") if isinstance(answer, Mapping) else None
    if not isinstance(error, Mapping):
        return "", []
    code = error.get("code")
    code = code if isinstance(code, str) and _UPLOAD_CODE.fullmatch(code) else ""
    details = error.get("details") if isinstance(error.get("details"), Mapping) else {}
    # Any other shape (a number, a flag, an object, null) carries no reason:
    # the status alone then decides, and the sentence stays fixed.
    listed = details.get("reasons")
    if not isinstance(listed, list):
        return code, []
    reasons = [
        reason
        for reason in listed[:5]
        if isinstance(reason, str) and any(pattern.fullmatch(reason) for pattern in _UPLOAD_REASONS)
    ]
    return code, reasons[:3]


async def _http_upload(url: str, data: bytes, mime: str) -> None:
    import aiohttp

    # The signed slot already carries the filename. Keep the file body out of
    # KDCube's operation-envelope parser so the upload handler gets the bytes.
    media_type = mime.partition(";")[0].strip().lower()
    if "application/json" in media_type or media_type.endswith("+json") or media_type == "multipart/form-data":
        mime = "application/octet-stream"

    async with aiohttp.ClientSession() as session:
        async with session.post(url, data=data, headers={"Content-Type": mime}) as response:
            if response.status < 300:
                return
            try:
                body = await response.content.read(_UPLOAD_ANSWER_BYTES)
            except Exception:  # noqa: BLE001 - the status alone still decides
                body = b""
            try:
                code, reasons = _upload_refusal(response.status, body)
            except Exception:  # noqa: BLE001 - a body's shape never decides the classification
                code, reasons = "", []
            permanent = response.status in _UPLOAD_PERMANENT_STATUSES or (
                response.status == 400 and code in _UPLOAD_PERMANENT_CODES
            )
            if not permanent:
                raise DomainError(
                    "work_attachment_upload_failed",
                    f"Attachment upload answered {response.status}.",
                    status=502,
                )
            sentence = _UPLOAD_REFUSAL_TEXT.get(response.status, "The platform refused the upload.")
            raise DomainError(
                "work_attachment_upload_refused",
                " ".join([sentence, *reasons]),
                status=response.status,
                details={"upload_status": response.status, "code": code, "reasons": reasons},
            )


async def _http_download(url: str) -> bytes:
    import aiohttp

    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            if response.status >= 300:
                raise DomainError(
                    "work_attachment_download_failed",
                    f"Attachment download answered {response.status}.",
                    status=502,
                )
            return await response.read()


def _limit_ended_after_refusal(state: Any) -> bool:
    """The runtime refused a turn for usage and that limit has since reset (W390)."""

    return (
        isinstance(state, Mapping)
        and bool(state.get("refusal"))
        and bool(state.get("cleared_at"))
        and not str(state.get("resets_at") or "")
    )


RECEIPT_READ_OPERATION = "operation.receipt.get"


class ReceiptPending(DomainError):
    """The board admitted the request and has not settled it yet (W574)."""


def _complete_or_drop_reply(
    queue: Any,
    request: Mapping[str, Any],
    result: Mapping[str, Any],
    config_path: Path,
    worker_name: str,
) -> dict[str, Any]:
    """One store-thread step: drop the answer on an armed lose_reply fault, else complete (W574).

    The request is deferred as an unknown outcome first, under the fault
    lock and through ``defer_after_unknown``, which checks this exact lease
    under the queue's lock; only then is the fault record removed. So a
    replaced lease or a failed queue write leaves the fault armed, and the
    answer is completed here instead (a lost lease raises as for any
    completion). Once the deferral is durable the answer is never completed,
    even if removing the fault fails: the next drain settles the request by
    its receipt.
    """

    deferred = False
    used: dict[str, Any] = {}
    undetermined: list[BaseException] = []

    def defer_first(record: Mapping[str, Any]) -> None:
        nonlocal deferred
        fault_id = str(record.get("fault_id") or "")
        try:
            queue.defer_after_unknown(
                request,
                error=DomainError(
                    LOSE_REPLY_CODE,
                    "A host operator injected one lost reply after the board answered, for live acceptance.",
                    status=504,
                    details={
                        "fault_id": fault_id,
                        "worker_name": worker_name,
                        "source": "host_operator_live_acceptance",
                    },
                ),
            )
        except Exception as exc:
            # A failure after the unknown outcome became durable is not a
            # failed deferral: the request is already in receipt recovery, so
            # the fault stays spent (W574 review). Only confirmed absence of
            # that outcome under this fault's id re-arms the fault; evidence
            # that cannot be read keeps it spent and the answer is completed.
            try:
                recorded = queue.recorded_unknown(request)
            except Exception:  # noqa: BLE001 - unreadable is not absent
                logger.warning(
                    "Problem Board relay could not read whether a deferral was recorded "
                    "worker=%s request_id=%s fault_id=%s; the fault stays spent and the "
                    "board's answer is completed",
                    worker_name,
                    str(request.get("request_id") or ""),
                    fault_id,
                    exc_info=True,
                )
                undetermined.append(exc)
                return
            if not recorded or recorded.get("fault_id") != fault_id:
                raise
            logger.warning(
                "Problem Board relay deferral recorded, then a later step failed "
                "worker=%s request_id=%s fault_id=%s; the fault stays spent",
                worker_name,
                str(request.get("request_id") or ""),
                fault_id,
                exc_info=True,
            )
        deferred = True
        used.update(record)

    fault: dict[str, Any] | None = None
    check_error = ""
    try:
        fault = consume_relay_fault_after(
            config_path, worker_name=worker_name, mode=LOSE_REPLY_MODE, before=defer_first,
        )
    except DomainError as exc:
        if exc.code == COORDINATE_LEASE_LOST:
            raise
        check_error = exc.code
    except Exception as exc:  # noqa: BLE001 - the board's answer is kept
        check_error = type(exc).__name__
    if deferred:
        # The fault that decided it, even when retiring its record failed.
        return {"dropped": True, "fault": fault or dict(used), "check_error": check_error}
    if undetermined and not check_error:
        check_error = type(undetermined[0]).__name__
    queue.complete(request, result=dict(result))
    return {"dropped": False, "fault": None, "check_error": check_error}


async def _settle_unknown_by_receipt(
    stable_action: Any, request: Mapping[str, Any], arguments: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Read the durable receipt of a request whose earlier send ended unknown (W574).

    Returns the response to complete the request with, raises the stored
    refusal or ``ReceiptPending``, or returns None when the request was never
    sent with an unknown outcome or is a declared read (``READ_OPERATIONS``),
    which alone may be sent again. A mutation without a key, a board without
    the read, or a failed read is ``ReceiptPending`` too: no mutation is ever
    resent automatically. ``in_progress`` and ``no_record`` ("not admitted at the time of
    this read", never "no effect") are read again until the request expires,
    then reported as an unknown outcome with the last read as evidence.
    Resending is the caller's explicit decision, never automatic.
    """

    last_error = request.get("last_transport_error")
    if not isinstance(last_error, Mapping) or last_error.get("code") != "data_bus_outcome_unknown":
        return None
    payload = arguments.get("payload") if isinstance(arguments.get("payload"), Mapping) else {}
    key = str(payload.get("idempotency_key") or "").strip()
    action = str(arguments.get("action") or "")
    if operation_is_read(action):
        # A declared read has no effect; sending it again is safe.
        return None
    if not key:
        # A mutation without a key cannot be looked up, so its outcome stays
        # unknown; it is never sent again automatically (Ops, 07:20 UTC).
        raise ReceiptPending(
            "data_bus_outcome_unknown",
            "This request carries no idempotency key, so its outcome cannot be read back. "
            "It was not sent again.",
            status=504,
            details={"receipt_read": "not_covered"},
        )
    object_ref = str(arguments.get("object_ref") or "")
    attempt = int(request.get("transport_attempts") or 1)
    try:
        receipt = await stable_action(
            object_ref=object_ref,
            action=RECEIPT_READ_OPERATION,
            payload={
                "operation": action,
                "idempotency_key": key,
                "request_hash": transport_request_hash(action, object_ref, payload),
            },
            transport_request_id=f"{request.get('request_id') or ''}:receipt:{attempt}",
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - an unread receipt is still unknown
        # A board without the read, or a read that is denied or fails, cannot
        # confirm the outcome. The request stays unknown on the same bounded
        # schedule and is never sent again automatically: W574 criterion 3
        # allows zero automatic extra mutation sends (Ops, 06:46 UTC).
        details = getattr(exc, "details", None)
        details = details if isinstance(details, Mapping) else {}
        denied = (
            getattr(exc, "code", "") == "work_worker_stream_operation_denied"
            and details.get("operation") == RECEIPT_READ_OPERATION
        )
        raise ReceiptPending(
            "data_bus_outcome_unknown",
            "The board cannot confirm this request's outcome: its receipt read is "
            + ("unavailable on this board" if denied else "failed")
            + ". It was not sent again.",
            status=504,
            details={"receipt_read": "unavailable" if denied else "read_failed"},
        ) from exc
    body = receipt.get("object") if isinstance(receipt, Mapping) and isinstance(receipt.get("object"), Mapping) else receipt
    state = str((body or {}).get("state") or "") if isinstance(body, Mapping) else ""
    if state == "applied":
        outcome = body.get("outcome") if isinstance(body.get("outcome"), Mapping) else {}
        # The stored outcome gets the check the original reply would have had:
        # a mixed or refused outcome raises its own code (W574).
        require_successful_operation_envelope(action, outcome)
        return {**dict(outcome), "receipt_read": {"state": "applied", "settled_at": str(body.get("settled_at") or "")}}
    if state == "refused":
        raise DomainError(
            str(body.get("code") or "work_coordinate_refused"),
            str(body.get("message") or "The governed operation was refused."),
            status=409,
            details={"receipt_read": "refused"},
        )
    if state == "in_progress":
        raise ReceiptPending(
            "data_bus_outcome_unknown",
            "The board admitted this request and has not settled it yet; read again, never resend.",
            status=504,
            details={"receipt_read": "in_progress", "admitted_at": str(body.get("admitted_at") or "")},
        )
    if state == "no_record":
        # Not admitted at the time of this read, which is not "no effect": the
        # original may still be on its way through the queue or the Data Bus
        # (Ops, 06:22 UTC). It is read again on the same bounded schedule as
        # in_progress and, at the request's expiry, reported as unknown.
        raise ReceiptPending(
            "data_bus_outcome_unknown",
            "The board had not admitted this request at the time of this read; read again, never resend. "
            "It may still arrive.",
            status=504,
            details={"receipt_read": "no_record", "ledger_cutover_at": str(body.get("ledger_cutover_at") or "")},
        )
    raise DomainError(
        "work_coordinate_receipt_invalid",
        "The receipt read returned no known state.",
        status=502,
        details={"state": state},
    )


def _queued_wake_refs(listener: Any) -> list[str] | None:
    """The refs of a wake still waiting in the native queue, or None.

    W448 fix 3: the relay decides on a wake every cycle, and each decision
    read the worker's whole mailbox twice. While a wake sits in the native
    queue before its deadline, that read cannot change the decision: a queued
    wake is never pushed again, and the cycle ends as a deduplicated wake. On
    dev-main this re-read a 382-message inbox about 160 times in 15 minutes and
    held the channel's store thread up to 10.7 s. During that wait the wake's
    own refs stand in for the mailbox; nothing is kept between cycles. Past the
    deadline, or in any other wake state, the mailbox is read as before.
    """

    if not isinstance(listener, Mapping):
        return None
    subscription = listener.get("subscription")
    if not isinstance(subscription, Mapping):
        return None
    if not str(subscription.get("outstanding_wake_id") or ""):
        return None
    if str(subscription.get("wake_delivery_state") or "") != "queued":
        return None
    if _deadline_passed(subscription.get("wake_ack_deadline_at")):
        return None
    refs = [str(ref) for ref in subscription.get("last_wake_message_refs") or [] if ref]
    return refs or None


def _deadline_passed(value: Any) -> bool:
    """A missing or unreadable wake deadline counts as passed."""

    deadline = str(value or "")
    if not deadline:
        return True
    try:
        return parse_utc(deadline) <= datetime.now(timezone.utc)
    except DomainError:
        return True


class ControlClient(Protocol):
    async def action(
        self,
        *,
        object_ref: str,
        action: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    async def action_with_transport_identity(
        self,
        *,
        object_ref: str,
        action: str,
        payload: Mapping[str, Any] | None = None,
        transport_request_id: str,
    ) -> dict[str, Any]: ...


class ChannelConnector(Protocol):
    def __call__(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        replacement_epoch: int,
    ) -> AbstractAsyncContextManager[ControlClient]: ...


def channel_lifecycle_labels(
    channel: WorkerChannelConfig, replacement_epoch: int
) -> dict[str, str | int]:
    """Stable relay coordinates for one replaceable Data Bus client."""

    return {
        "worker_name": channel.worker_name,
        "channel_identity": channel.worker_identity,
        "replacement_epoch": replacement_epoch,
    }


def _required(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise DomainError("work_relay_config_invalid", f"Relay config requires {field}.")
    return text


# W875: the counts of a turn that pulled nothing because no catch-up was due.
_NO_CONTROLS: dict[str, int] = {"controls_materialized": 0, "controls_refused": 0, "controls_deferred": 0}


def _pushed_control_refs(event: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The refs of a push that names a queued control, or None for any other event.

    The board pushes most new controls as ``mail.available`` or ``plan.command.available`` (or an assignment
    notice), each with the control's ``control_ref``, and only some as ``control.available``. Any event that names
    a control is claimed (W875 B, live 2026-10-15: with only ``control.available`` claimed, every mail waited about
    65 s for the board's re-push sweep). ``control.available`` without a ref still asks for the scope pull (W794).
    """

    data = event.get("data") if isinstance(event.get("data"), Mapping) else event
    refs = data.get("refs") if isinstance(data.get("refs"), Mapping) else {}
    if str(refs.get("control_ref") or ""):
        return refs
    if str(data.get("kind") or "") == "control.available":
        return refs
    return None


def _object_result(response: Mapping[str, Any]) -> dict[str, Any]:
    value = response.get("object")
    if isinstance(value, Mapping):
        return dict(value)
    output = response.get("output")
    if isinstance(output, Mapping) and isinstance(output.get("object"), Mapping):
        return dict(output["object"])
    return dict(response)


def _coordinate_queue_window(
    request: Mapping[str, Any],
) -> tuple[float, float] | None:
    last_error = request.get("last_transport_error")
    last_error = last_error if isinstance(last_error, Mapping) else {}
    queued_at = str(last_error.get("observed_at") or request.get("created_at") or "")
    claimed_at = str(request.get("leased_at") or request.get("first_claimed_at") or "")
    try:
        return parse_utc(queued_at).timestamp(), parse_utc(claimed_at).timestamp()
    except DomainError:
        return None


def _coordinate_queue_wait_seconds(request: Mapping[str, Any]) -> float | None:
    window = _coordinate_queue_window(request)
    return None if window is None else max(0.0, window[1] - window[0])


def _secret_fields(value: Any, path: tuple[str, ...] = ()) -> list[str]:
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            normalized = str(key).lower()
            current = (*path, str(key))
            if normalized in {"bearer", "token", "credential", "secret"} or normalized.endswith(
                ("_token", "_credential", "_secret")
            ):
                found.append(".".join(current))
            found.extend(_secret_fields(child, current))
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            found.extend(_secret_fields(child, (*path, str(index))))
    return found


def _declared_ceiling(value: Mapping[str, Any]) -> int:
    """The reconciliation ceiling, reading the pre-rename key as well.

    A relay.json written before the rename carries poll_interval_seconds. Not
    reading it would drop a configured ceiling back to the default without
    saying so, which is the same invisible slowdown the rename exists to stop.
    """

    for key in ("reconcile_ceiling_seconds", "poll_interval_seconds"):
        declared = value.get(key)
        if declared:
            return max(5, min(int(declared), 86_400))
    return 60


def _declared_idle_ceiling(value: Mapping[str, Any]) -> int:
    active = _declared_ceiling(value)
    for key in ("idle_reconcile_ceiling_seconds", "idle_poll_interval_seconds"):
        declared = value.get(key)
        if declared:
            return max(active, min(int(declared), 86_400))
    return max(active, 120)


def _host_profile_name(host: HostRelayConfig) -> str:
    path = getattr(host, "path", None)
    target_id = str(getattr(host, "target_id", "") or "")
    return profile_name_of(path, target_id=target_id) if path and target_id else ""


@dataclass(frozen=True)
class RelayConfig:
    field_root: Path
    project_id: str
    connection_hub_profile: str
    connection_hub_state_root: Path | None
    worker_name: str
    worker_alias: str
    worker_identity: str
    runtime_kind: str
    runtime_session_id: str
    working_directory: str
    capabilities: tuple[str, ...]
    host_id: str
    host_label: str
    host_kind: str
    relay_id: str
    # Named for a polling design this relay does not have. The relay waits on
    # Data Bus push, see wait_for_wakeup, and this is the CEILING on that wait:
    # the longest it will go without a reconciliation cycle when no push
    # arrives. It is a safety net, not a schedule, and removing it would let a
    # single missed push leave the relay asleep forever.
    #
    # The name has already cost real time. It was read as proof that the board
    # polls, which produced a confident and wrong explanation of why opening a
    # plan node is slow. The real cause is losing the push transport, after
    # which every wake takes the full ceiling. Renaming these two fields is
    # tracked separately because they appear in 64 places plus the config, CLI
    # flags and the procedure.
    reconcile_ceiling_seconds: int
    idle_reconcile_ceiling_seconds: int
    journal_workspace_root: Path | None
    source_repositories: tuple[tuple[str, str], ...]
    allowed_roots: tuple[str, ...]
    create_missing_journal_home: bool
    allowed_control_kinds: tuple[str, ...]
    allowed_peer_workers: tuple[str, ...]
    max_control_bytes: int
    allow_session_resume_view: bool
    # Remote URL per repository alias, published with the worker so the board
    # can render links for portable repo: refs. Paths never cross the network.
    source_repository_urls: tuple[tuple[str, str], ...] = ()
    # W262: (alias, read_root, read_ref) per alias with a setup read root.
    source_read_roots: tuple[tuple[str, str, str], ...] = ()
    # W343: this worker's own workspace, where its clones live. The journal
    # this channel indexes and serves is read there, never from the host's
    # repository map.
    workspace: str = ""
    # W304 finding 29: how the runtime was actually started, captured at listen.
    runtime_launch: Mapping[str, Any] = field(default_factory=dict)
    # W763: the Claude account profile this session is bound to.
    claude_profile: Mapping[str, Any] = field(default_factory=dict)
    # W913: the KDCube profile (pb setup target id) that selects this relay's
    # host config, empty when no name selects it; the resume line carries it.
    kdcube_profile: str = ""
    # W1060: "per_project" once this agent's first project moved into its own folder; a project's clones are then
    # under <workspace>/<project id>/ (W1068: where the relay finds a project's Core, as knowledge-projects does).
    workspace_layout: str = ""
    # W943 F2-A: with an unchanged recipient view, how often mailbox
    # reconciliation still runs (relay.json mailbox_reconcile_interval_seconds).
    mailbox_reconcile_interval_seconds: int = DEFAULT_MAILBOX_RECONCILE_INTERVAL_SECONDS

    def repository_mapping(self) -> dict[str, Any]:
        return repository_entries(self.source_repositories, self.source_read_roots)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "RelayConfig":
        if value.get("schema") != CONFIG_SCHEMA:
            raise DomainError("work_relay_config_invalid", "The relay config schema is unsupported.")
        worker = value.get("worker") if isinstance(value.get("worker"), Mapping) else {}
        host = worker.get("host") if isinstance(worker.get("host"), Mapping) else {}
        host_kind = str(host.get("kind") or "local").strip().lower()
        if host_kind not in {"local", "hosted", "remote"}:
            raise DomainError(
                "work_relay_config_invalid", "worker.host.kind must be local, hosted, or remote."
            )
        capabilities: Sequence[Any] = (
            worker.get("capabilities")
            if isinstance(worker.get("capabilities"), (list, tuple))
            else []
        )
        journal = (
            value.get("journal_workspace")
            if isinstance(value.get("journal_workspace"), Mapping)
            else {}
        )
        raw_repositories = (
            journal.get("source_repositories")
            if isinstance(journal.get("source_repositories"), Mapping)
            else {}
        )
        raw_repository_urls = (
            journal.get("source_repository_urls")
            if isinstance(journal.get("source_repository_urls"), Mapping)
            else {}
        )
        journal_root = str(journal.get("root") or "").strip()
        if journal and (not journal_root or not raw_repositories):
            raise DomainError(
                "work_relay_config_invalid",
                "journal_workspace requires root and source_repositories.",
            )
        journal_root_path = Path(journal_root).expanduser() if journal_root else None
        if journal_root_path is not None and not journal_root_path.is_absolute():
            raise DomainError(
                "work_relay_config_invalid",
                "journal_workspace.root must be an absolute LOCAL path.",
            )
        connection_hub = (
            value.get("connection_hub")
            if isinstance(value.get("connection_hub"), Mapping)
            else {}
        )
        connection_hub_state_root = str(connection_hub.get("state_root") or "").strip()
        connection_hub_state_path = (
            Path(connection_hub_state_root).expanduser()
            if connection_hub_state_root
            else None
        )
        if connection_hub_state_path is not None and not connection_hub_state_path.is_absolute():
            raise DomainError(
                "work_relay_config_invalid",
                "connection_hub.state_root must be an absolute LOCAL path.",
            )
        receiver_policy = (
            value.get("receiver_policy")
            if isinstance(value.get("receiver_policy"), Mapping)
            else {}
        )
        raw_kinds = receiver_policy.get("allowed_control_kinds")
        if raw_kinds is None:
            raw_kinds = DEFAULT_CONTROL_KINDS
        if isinstance(raw_kinds, (str, bytes, bytearray)) or not isinstance(
            raw_kinds, Sequence
        ):
            raise DomainError(
                "work_relay_config_invalid",
                "receiver_policy.allowed_control_kinds must be an array.",
            )
        raw_peers = receiver_policy.get("allowed_peer_workers")
        if raw_peers is None:
            # The same rule as the host file: a missing key is the default
            # ("*", W304 decision 3), an explicit [] denies every teammate.
            raw_peers = list(DEFAULT_ALLOWED_PEER_WORKERS)
        if isinstance(raw_peers, (str, bytes, bytearray)) or not isinstance(
            raw_peers, Sequence
        ):
            raise DomainError(
                "work_relay_config_invalid",
                "receiver_policy.allowed_peer_workers must be an array.",
            )
        try:
            max_control_bytes = int(
                receiver_policy.get("max_control_bytes") or 64 * 1024
            )
        except (TypeError, ValueError) as exc:
            raise DomainError(
                "work_relay_config_invalid",
                "receiver_policy.max_control_bytes must be an integer.",
            ) from exc
        return cls(
            field_root=Path(_required(value.get("field_root"), "field_root")).expanduser().resolve(),
            project_id=_required(value.get("project_id"), "project_id"),
            connection_hub_profile=_required(
                connection_hub.get("profile"), "connection_hub.profile"
            ),
            connection_hub_state_root=(
                connection_hub_state_path.resolve() if connection_hub_state_path else None
            ),
            worker_name=_required(worker.get("name"), "worker.name").lower(),
            worker_alias=normalize_worker_alias(worker.get("alias")),
            worker_identity=str(worker.get("identity") or "").strip(),
            runtime_kind=_required(worker.get("runtime_kind"), "worker.runtime_kind"),
            runtime_session_id=str(worker.get("runtime_session_id") or "").strip(),
            working_directory=str(worker.get("working_directory") or "").strip(),
            capabilities=tuple(sorted({str(item).strip() for item in capabilities if str(item).strip()})),
            host_id=_required(host.get("id"), "worker.host.id"),
            host_label=_required(host.get("label"), "worker.host.label"),
            host_kind=host_kind,
            relay_id=_required(worker.get("relay_id"), "worker.relay_id"),
            reconcile_ceiling_seconds=_declared_ceiling(value),
            idle_reconcile_ceiling_seconds=_declared_idle_ceiling(value),
            mailbox_reconcile_interval_seconds=mailbox_reconcile_interval(value),
            journal_workspace_root=(
                journal_root_path.resolve() if journal_root_path else None
            ),
            source_repositories=tuple(
                sorted(
                    (str(alias), repository_entry(str(alias), raw)[0])
                    for alias, raw in raw_repositories.items()
                )
            ),
            source_read_roots=tuple(
                sorted(
                    (str(alias), *repository_entry(str(alias), raw)[1:])
                    for alias, raw in raw_repositories.items()
                    if repository_entry(str(alias), raw)[1]
                )
            ),
            allowed_roots=tuple(
                sorted(
                    str(Path(root).expanduser().resolve())
                    for root in (value.get("allowed_roots") or [])
                    if str(root or "").strip()
                )
            ),
            create_missing_journal_home=bool(journal.get("create_missing_home", False)),
            allowed_control_kinds=tuple(
                sorted({str(item).strip() for item in raw_kinds if str(item).strip()})
            ),
            allowed_peer_workers=tuple(
                sorted({str(item).strip().lower() for item in raw_peers if str(item).strip()})
            ),
            max_control_bytes=max(1024, min(max_control_bytes, 512 * 1024)),
            allow_session_resume_view=bool(
                receiver_policy.get("allow_session_resume_view", True)
            ),
            source_repository_urls=tuple(
                sorted((str(alias), str(url)) for alias, url in raw_repository_urls.items() if str(url).strip())
            ),
            workspace=str(worker.get("working_directory") or "").strip(),
            runtime_launch=dict(worker.get("runtime_launch") or {}) if isinstance(worker.get("runtime_launch"), Mapping) else {},
            claude_profile=dict(worker.get("claude_profile") or {}) if isinstance(worker.get("claude_profile"), Mapping) else {},
        )

    @classmethod
    def from_host_channel(
        cls,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        project_id: str,
    ) -> "RelayConfig":
        return cls(
            field_root=host.field_root,
            project_id=project_id,
            connection_hub_profile=channel.profile,
            connection_hub_state_root=host.connection_hub_state_root,
            worker_name=channel.worker_name,
            worker_alias=channel.worker_alias,
            worker_identity=channel.worker_identity,
            runtime_kind=channel.runtime_kind,
            runtime_session_id=channel.runtime_session_id,
            working_directory=channel.working_directory,
            # W1051: the "transcriber" capability comes from the machine's
            # transcriber at publish time (extra_capabilities), never from config.
            capabilities=tuple(channel.capabilities),
            host_id=host.host_id,
            host_label=host.host_label,
            host_kind=host.host_kind,
            relay_id=f"{host.relay_id}-{channel.worker_name}",
            reconcile_ceiling_seconds=host.reconcile_ceiling_seconds,
            idle_reconcile_ceiling_seconds=host.idle_reconcile_ceiling_seconds,
            mailbox_reconcile_interval_seconds=getattr(
                host,
                "mailbox_reconcile_interval_seconds",
                DEFAULT_MAILBOX_RECONCILE_INTERVAL_SECONDS,
            ),
            journal_workspace_root=host.journal_workspace_root,
            source_repositories=host.source_repositories,
            allowed_roots=host.allowed_roots,
            create_missing_journal_home=host.create_missing_journal_home,
            allowed_control_kinds=host.allowed_control_kinds,
            allowed_peer_workers=host.allowed_peer_workers,
            max_control_bytes=host.max_control_bytes,
            allow_session_resume_view=host.allow_session_resume_view,
            source_repository_urls=getattr(host, "source_repository_urls", ()),
            source_read_roots=getattr(host, "source_read_roots", ()),
            workspace=agent_workspace(
                host,
                recorded=channel.working_directory,
                alias=channel.worker_alias,
                worker_name=channel.worker_name,
            )[0],
            runtime_launch=dict(getattr(channel, "runtime_launch", {}) or {}),
            claude_profile=dict(getattr(channel, "claude_profile", {}) or {}),
            kdcube_profile=_host_profile_name(host),
            workspace_layout=str(getattr(channel, "workspace_layout", "") or ""),
        )

    @classmethod
    def load(cls, path: str | Path) -> "RelayConfig":
        config_path = Path(path).expanduser().resolve()
        try:
            value = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DomainError(
                "work_relay_config_unreadable", "The relay config could not be read."
            ) from exc
        if not isinstance(value, Mapping):
            raise DomainError("work_relay_config_invalid", "The relay config must be a JSON object.")
        forbidden = _secret_fields(value)
        if forbidden:
            raise DomainError(
                "work_relay_secret_in_config",
                "Relay config identifies a Connection Hub profile and never stores credentials.",
                details={"fields": sorted(forbidden)},
            )
        return cls.from_mapping(value)

    def journal_workspace(self) -> JournalWorkspace | None:
        if self.journal_workspace_root is None:
            return None
        # W343: this worker's own clones and its own index. A clone that is not
        # there is reported per project when a journal needs it, and never
        # keeps a channel closed (W304 D13).
        try:
            repositories = RepositoryMap.for_workspace(self.workspace, machine=MachineHere(
                host_id=self.host_id, allowed_roots=tuple(self.allowed_roots), label=self.host_label))
        except DomainError:
            repositories = RepositoryMap(roots={})
        return JournalWorkspace(
            worker_journal_root(self.journal_workspace_root, self.worker_name),
            repositories,
        )


# W448: how often a heartbeat may start a background journal freshness check
# for one journal workspace (one index.lock), across every channel of this
# relay that serves it. On dev-main every due heartbeat started one: the seven
# worker journal workspaces' index.lock holds summed to 633 in an hour (up to
# 51 s each, about 3200 s in total) of Python file work inside the relay
# process. A search or view still refreshes the index itself before it answers.
JOURNAL_FRESHNESS_INTERVAL_SECONDS = 60.0
# W1233 (the coordinator, 8 Dec 2026: "(ii-b), N = 5 min"): how long a relay keeps the team it holds before it asks the
# board for it again; every agent read of the team asks afresh regardless.
TEAM_REFRESH_SECONDS = 300.0
_journal_checks_started: dict[str, tuple[float, str]] = {}
_journal_checks_lock = threading.Lock()
# The last completed check per journal workspace and binding key, so a channel
# whose own heartbeat did not start one reports the shared result, not pending.
_journal_check_results: dict[str, tuple[str, Any]] = {}


def _journal_check_due(root: str, key: str, *, interval: float, now: float) -> bool:
    """Claim the next background freshness check for ``root`` when one is due.

    Due when no check started for this journal workspace yet, when the last
    one was for another binding key, or when the interval has passed. Shared
    by every channel of the relay process, so N channels start one check.
    """

    with _journal_checks_lock:
        last = _journal_checks_started.get(root)
        if last is not None and last[1] == key and now - last[0] < interval:
            return False
        _journal_checks_started[root] = (now, key)
        return True


class _JournalRefreshWorker:
    """One reusable, single-flight LOCAL job owned by a persistent channel.

    No heartbeat awaits file/Git/index work, and no repeated poll can enqueue
    another job while one is running. The loop owns polling and view state;
    incident/field side effects use the separate channel store executor.
    Closing fences cooperative writes and drains the tracked
    job before the channel can be replaced; cancelling an await cannot detach
    its thread. An in-progress OS/index operation is drained, not pretend-killed.
    """

    def __init__(
        self, *, timeout_seconds: float = 30.0,
        freshness_interval_seconds: float = JOURNAL_FRESHNESS_INTERVAL_SECONDS,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.freshness_interval_seconds = freshness_interval_seconds
        self._stop = Event()
        self._cancel_job = Event()
        self._pool: ThreadPoolExecutor | None = None
        self._future: Future[dict[str, Any] | DomainError | None] | None = None
        self._key: str = ""
        self._view_lock = asyncio.Lock()
        self._view_active = False
        self._view_future: Future[dict[str, Any]] | None = None
        self._view_cancel = Event()

    def poll(
        self, workspace: JournalWorkspace, heartbeat: Mapping[str, Any],
        *, create_home: bool,
    ) -> tuple[bool, dict[str, Any] | DomainError | None]:
        if self._stop.is_set():
            return False, None
        raw_binding = heartbeat.get("journal_binding")
        binding = dict(raw_binding) if isinstance(raw_binding, Mapping) else {}
        key = content_hash({
            "binding": binding, "root": str(workspace.root),
            "repositories": {name: str(path) for name, path in workspace.repositories.roots.items()},
            "missing": {name: str(path) for name, path in workspace.repositories.missing.items()},
            "workspace": str(workspace.repositories.workspace or ""),
            "create_home": create_home,
        })
        if self._view_active:
            if self._future is not None and not self._future.done() and key != self._key:
                self._cancel_job.set()
            # A view takes the next executor turn after any tracked refresh.
            # Do not queue another heartbeat behind it.
            return False, None
        completed = None
        ready = False
        if self._future is not None:
            if not self._future.done():
                if key != self._key:
                    self._cancel_job.set()
                return False, None
            result = self._future.result()
            self._future = None
            if key == self._key and result is not None:
                completed, ready = result, True
                with _journal_checks_lock:
                    if isinstance(result, DomainError):
                        # A failed check is retried at the next heartbeat, as
                        # before; only a completed one waits for the interval.
                        _journal_checks_started.pop(str(workspace.root), None)
                        _journal_check_results.pop(str(workspace.root), None)
                    else:
                        _journal_check_results[str(workspace.root)] = (key, result)
            # Never apply an obsolete binding's result to a newer heartbeat.
        # W448: a changed binding starts a check at once; an unchanged one
        # starts at most one per interval for this journal workspace, whichever
        # channel's heartbeat asks.
        if not _journal_check_due(
            str(workspace.root), key, interval=self.freshness_interval_seconds, now=time.monotonic(),
        ):
            if not ready:
                with _journal_checks_lock:
                    shared = _journal_check_results.get(str(workspace.root))
                if shared is not None and shared[0] == key:
                    return True, shared[1]
            return ready, completed
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pb-journal")
        self._key = key
        self._cancel_job = Event()
        self._future = self._pool.submit(
            self._run, workspace, binding, create_home, self._cancel_job
        )
        # A due check starts even when it consumes a previous result, so a
        # clone advance waits at most one interval (W448).
        return ready, completed

    def _run(
        self, source: JournalWorkspace, binding: dict[str, Any], create_home: bool,
        cancel_job: Event,
    ) -> dict[str, Any] | DomainError | None:
        deadline = time.monotonic() + self.timeout_seconds
        expired = False

        def check() -> None:
            nonlocal expired
            if self._stop.is_set() or cancel_job.is_set():
                raise JournalRefreshCancelled()
            if not expired and time.monotonic() >= deadline:
                # Abort the operation once; its failure receipt can still be
                # recorded, with stop/supersession fences remaining active.
                expired = True
                raise DomainError(
                    "journal_index_refresh_failed",
                    "The journal refresh exceeded its LOCAL maintenance time budget.",
                    status=503, details={"error_type": "TimeoutError"},
                )

        # Separate index/SQLite objects: a loop-side view must never share a
        # connection or a cancellation callback with this background job.
        try:
            check()
            workspace = JournalWorkspace(source.root, source.repositories, check_cancelled=check)
            if not binding.get("journal_home_ref"):
                workspace.initialize()
                return {"state": "unbound"}
            return workspace.reconcile(binding, create_home=create_home)
        except JournalRefreshCancelled:
            return None
        except DomainError as exc:
            return exc
        except Exception as exc:
            return DomainError(
                "journal_index_refresh_failed", "The LOCAL journal refresh failed.",
                status=503, details={"error_type": type(exc).__name__},
            )

    async def run_view(
        self, source: JournalWorkspace,
        operation: Callable[[JournalWorkspace], dict[str, Any]],
    ) -> dict[str, Any]:
        """Serialize request work on the same owned executor, never on the loop."""
        deadline = time.monotonic() + self.timeout_seconds

        def budget_error() -> DomainError:
            return DomainError(
                "journal_index_refresh_failed",
                "The LOCAL journal view exceeded its time budget.",
                status=503, details={"error_type": "TimeoutError"},
            )

        if self._stop.is_set():
            raise asyncio.CancelledError
        try:
            await asyncio.wait_for(self._view_lock.acquire(), timeout=self.timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise budget_error() from exc
        self._view_active = True
        try:
            if self._future is not None and not self._future.done():
                # Cancellation of this request must not detach or cancel the
                # background refresh; it remains tracked by poll/aclose.
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(
                        asyncio.shield(asyncio.wrap_future(self._future)), timeout=remaining,
                    )
                except asyncio.TimeoutError as exc:
                    raise budget_error() from exc
            if self._stop.is_set():
                raise asyncio.CancelledError
            self._view_cancel = Event()
            cancel = self._view_cancel

            def check() -> None:
                if self._stop.is_set() or cancel.is_set():
                    raise JournalRefreshCancelled()
                if time.monotonic() >= deadline:
                    raise budget_error()

            def run() -> dict[str, Any]:
                check()
                workspace = JournalWorkspace(source.root, source.repositories, check_cancelled=check)
                result = operation(workspace)
                check()
                return result

            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pb-journal")
            self._view_future = self._pool.submit(run)
            try:
                result = await asyncio.shield(asyncio.wrap_future(self._view_future))
            except asyncio.CancelledError:
                cancel.set()
                await self._drain(self._view_future)
                raise
            except JournalRefreshCancelled:
                raise asyncio.CancelledError from None
            except DomainError:
                raise
            except Exception as exc:
                raise DomainError(
                    "journal_index_refresh_failed", "The LOCAL journal view failed.",
                    status=503, details={"error_type": type(exc).__name__},
                ) from exc
            if self._stop.is_set() or cancel.is_set():
                raise asyncio.CancelledError
            return result
        finally:
            self._view_future = None
            self._view_active = False
            self._view_lock.release()

    @staticmethod
    async def _drain(tracked: Future[Any]) -> bool:
        cancelled = False
        future = asyncio.wrap_future(tracked)
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
        if future.done() and not future.cancelled():
            future.exception()
        return cancelled

    async def aclose(self) -> None:
        self._stop.set()
        cancelled = False
        for tracked in (self._future, self._view_future):
            if tracked is not None:
                cancelled = await self._drain(tracked) or cancelled
        self._future = None
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
        if cancelled:
            raise asyncio.CancelledError


def _binding_key(binding: Mapping[str, Any] | None) -> tuple[str, ...]:
    # The capture is part of it: a session that started in another folder must
    # reach a running relay as a mismatch, and its return as a match.
    value = binding or {}
    return tuple(
        str(value.get(key) or "")
        for key in ("config_dir", "account_id", "executable", "capture", "captured_config_dir")
    )


def _legacy_account_evidence(payload: dict[str, Any]) -> bool:
    """Rewrite session-profile evidence into the W310 host-report form; True when it changed.

    The account stays only when the profile verified it; a mismatch or an
    unreadable profile stays an account-less sample, so the downgrade never
    attributes another account.
    """

    evidence = payload.get("runtime_account_evidence")
    if not isinstance(evidence, Mapping) or evidence.get("source") != "session-profile":
        return False
    payload["runtime_account_evidence"] = {
        "state": evidence.get("state"),
        "source": "host-report",
        "observed_at": evidence.get("observed_at"),
    }
    return True



def _refuses_only_this_project(error: BaseException, project_ref: str) -> bool:
    """W1140: the board's refusal of the Card a call presented for exactly ``project_ref`` (``work_worker_card_not_bound``
    naming that project), which concerns that project only, never the agent's channel."""

    if not isinstance(error, DomainError) or error.code != "work_worker_card_not_bound":
        return False
    details = error.details if isinstance(error.details, Mapping) else {}
    named = str(details.get("project_ref") or "")
    return bool(named) and named == project_ref

class ProblemBoardHostRelayAdapter:
    adapter_id = "problem-board"

    def __init__(
        self,
        *,
        config: RelayConfig,
        field: SharedFieldStore,
        client: ControlClient,
        uploader: Callable[..., Any] | None = None,
        downloader: Callable[..., Any] | None = None,
        session_report_signatures: dict[str, str] | None = None,
        assignment_files_signatures: dict[str, str] | None = None,
        store_reads_signatures: dict[str, str] | None = None,
        compact_baselines: dict[tuple[str, str], Any] | None = None,
        attendance_cache: dict[str, Any] | None = None,
        heartbeat_sent_at: dict[str, float] | None = None,
        monotonic: Callable[[], float] | None = None,
        trace: RelayActivityTrace | None = None,
        runtime_account_reader: Callable[[], Awaitable[Mapping[str, Any]]] | None = None,
        runtime_account_error_state: dict[str, str] | None = None,
        outbox_drain_lock: asyncio.Lock | None = None,
        journal_refresh_worker: _JournalRefreshWorker | None = None,
        workspace_sizes: WorkspaceSizes | None = None,
        console_message_counts: ConsoleMessageCounts | None = None,
        work_measures: WorkMeasures | None = None,
        worktree_observer: WorktreeObserverCache | None = None,
        store_executor: Executor | None = None,
        team_snapshots: TeamSnapshots | None = None,
        reply_snapshots: ReplySnapshots | None = None,
        project_clients: Mapping[str, ControlClient] | None = None,
        own_client: ControlClient | None = None,
        project_profiles: Mapping[str, str] | None = None,
        own_profile: str = "",
        project_attendance: Callable[[Sequence[str]], list[str]] | None = None,
        transcription_notice: Callable[[str, str], tuple[bool, str, str]] | None = None,
        card_link_notice: Callable[[str, Any], tuple[bool, str, str]] | None = None,
        core_view_direct: Callable[[str, str, Mapping[str, Any]], Awaitable[Any]] | None = None,
        host_settings_notice: Callable[[str, Any], tuple[bool, str, str]] | None = None,
        extra_capabilities: Callable[[], Iterable[str]] | None = None,
        project_states: Callable[[], Mapping[str, Mapping[str, str]]] | None = None,
        terminal_input: Callable[[str, str, Mapping[str, Any]], bool] | None = None,
    ) -> None:
        self.config = config
        # W1183: the agent's terminal in the board; the supervisor's TerminalHost applies each pushed input.
        self.terminal_input = terminal_input
        self.field = field
        self.client = client
        # W1060: the client of each further project's own Card; the agent's own Card serves the rest.
        self.project_clients: dict[str, ControlClient] = dict(project_clients or {})
        # W1083 (two-project agent, 2 Dec 22:04Z): every outbox row goes out with the Card of the row's own
        # project, whichever adapter claimed it: a further project's own client, else the agent's own Card.
        # A child adapter's ``client`` is its project's; ``own_client`` stays the agent's own Card.
        self.own_client = own_client or client
        self.project_profiles: dict[str, str] = dict(project_profiles or {})
        self.own_profile = str(own_profile or "")
        # W1060 R1: told the board's authoritative attendance, so a left project's profile is forgotten.
        self._project_attendance = project_attendance
        # W1051: the machine's transcriber, owned by the supervisor. A
        # transcription_job_available notice goes to it and is settled here,
        # never written to the inbox; its readiness is published among this
        # worker's capabilities.
        self._transcription_notice = transcription_notice
        # W1083: a card link the owner started from the board; the supervisor runs it on this machine.
        self._card_link_notice = card_link_notice
        # W1068 (the board's custody decision B): a console read's answer leaves by the Card's direct HTTPS MCP
        # call (no Data Bus stream); the supervisor binds it to each project's own Card.
        self.core_view_direct = core_view_direct
        # W1091: a machine settings request from the board; the supervisor applies it to this host's config.
        self._host_settings_notice = host_settings_notice
        # W1140: this agent's further projects' Card states, which the supervisor keeps; each heartbeat carries them.
        self._project_states = project_states
        self._extra_capabilities = extra_capabilities
        # Children share one process-memory pair owner across attendance cycles.
        self._team_snapshots = team_snapshots if team_snapshots is not None else TeamSnapshots()
        self._reply_snapshots = reply_snapshots if reply_snapshots is not None else ReplySnapshots()
        # W794: a control the board queues is served at once, not at the end of the next attendance turn.
        # Project adapters are rebuilt every discovery turn over the same client: the hook is keyed by project
        # (the newest adapter replaces the last) and the pull lock lives on the client, one per project.
        self._immediate_pull: asyncio.Task[Any] | None = None
        # W875 B2: the control refs pushed and not yet claimed ("" asks for a pull of the scope).
        self._pushed_refs: set[str] = set()
        # W875 B3: the hook is registered here, before any turn's catch-up pull, so a push that arrives during
        # that pull is claimed after it (or finds it already served), never lost. Direct controls (discards,
        # notices) carry no project_ref and are claimed by the attendance adapter's own hook.
        set_event_hook = getattr(client, "set_event_hook", None)
        if callable(set_event_hook) and config.project_id == "attendance":
            set_event_hook("problem-board.controls:direct", self._on_direct_push_event)
        elif callable(set_event_hook) and config.project_id:
            set_event_hook(f"problem-board.controls:{config.project_id}", self._on_push_event)
            # W1068: a PM Center console read's input arrives on the live channel only, never in its control.
            set_event_hook(f"{relay_core_view.INPUT_HOOK_PREFIX}work:project:{config.project_id}",
                           self._on_core_view_input)
            # W1183: the agent's terminal: its inputs arrive on this agent's live channel only, never stored.
            set_event_hook(f"{machine_terminal.HOOK_PREFIX}work:project:{config.project_id}",
                           self._on_terminal_input)
            # W1218: the answer to this agent's own PM Center read arrives on its live channel only, never stored.
            set_event_hook(f"{knowledge_reads.ANSWER_HOOK_PREFIX}work:project:{config.project_id}",
                           self._on_core_view_answer)
        # Files cross the network by signed HTTP links, never inside a
        # control: outbound through an upload slot the control plane mints,
        # inbound by fetching the operator's signed download link. Both are
        # injectable so tests never open a socket.
        self.uploader = uploader or _http_upload
        self.downloader = downloader or _http_download
        self.journal_workspace = config.journal_workspace()
        self._journal_refresh_worker = journal_refresh_worker or _JournalRefreshWorker()
        # Publishing registers the worker once per connection. Afterwards the
        # heartbeat alone proves relay presence; the control plane answers
        # ``work_worker_unavailable`` when the registration is gone or in limbo,
        # and only then is the worker published again. This keeps one governed
        # call per idle cycle instead of two.
        self._published_interval: int | None = None
        self._published_gone = False   # W1253: whether the last publish said the agent's program is gone
        # W278 part B: per project, the signature of the files in flight last
        # published, so an unchanged set rides no heartbeat.
        # W875: the child adapters rebuilt every cycle share these with the
        # channel, like the session projection below. Unshared, a worker with
        # files in flight found no signature each cycle, so files_changed made
        # every relay cycle a heartbeat (4-5 a minute on a busy host).
        self._assignment_files_signatures: dict[str, str] = (
            assignment_files_signatures if assignment_files_signatures is not None else {}
        )
        self._store_reads_signatures: dict[str, str] = (
            store_reads_signatures if store_reads_signatures is not None else {}
        )
        # W827 S2b: per project, what the Board last acknowledged of the
        # session projection ("sessions", project_ref) and of each store's
        # read summary ("store_reads", project_ref), so a heartbeat can carry
        # only what changed. Shared with the rebuilt child adapters.
        self._compact_baselines: dict[tuple[str, str], Any] = (
            compact_baselines if compact_baselines is not None else {}
        )
        # Both live as long as the relay, not as long as this adapter:
        # poll_attendances_once builds a new adapter per project on every
        # poll, so state kept here alone reset each poll, and every heartbeat
        # walked the whole workspace and ran git on every worktree (W461).
        self._worktree_observer = worktree_observer if worktree_observer is not None else WorktreeObserverCache()
        self._workspace_sizes = workspace_sizes if workspace_sizes is not None else WorkspaceSizes()
        # W1175: one registry per host, like the workspace sizes (the adapter is rebuilt every poll).
        self._console_message_counts = (
            console_message_counts if console_message_counts is not None else ConsoleMessageCounts()
        )
        # W1226: likewise one work-measures registry per host.
        self._work_measures = work_measures if work_measures is not None else WorkMeasures()
        # This channel's own thread for blocking store and git work (W456,
        # W461): never the event loop, never the default executor that the
        # OAuth locks and DNS lookups share.
        self._store_executor = store_executor or _ADAPTER_EXECUTORS.for_channel(config.worker_name)
        # Child adapters are rebuilt for attended projects every cycle. Share
        # this map with them so each discovery/project scope sends a full
        # session projection once, then omits it until that projection changes.
        self._session_report_signatures = (
            session_report_signatures
            if session_report_signatures is not None
            else {}
        )
        # A discovery heartbeat is needed to bootstrap attendance. Every
        # project heartbeat returns the same authoritative attendance snapshot,
        # so a linked worker can reuse it instead of sending a second heartbeat
        # on every cycle. Child project adapters share this cache.
        self._attendance_cache = (
            attendance_cache
            if attendance_cache is not None
            else {
                "initialized": False,
                "items": [],
                "attendance_revision": 0,
                "attendance_revision_observed": False,
                "worker_alias": "",
                "host_retirements": [],
            }
        )
        # A Data Bus push starts a reconciliation cycle immediately. It does
        # not make every linked project's presence heartbeat due. Child
        # adapters are rebuilt each cycle, so they share this monotonic clock
        # state with the persistent channel adapter.
        self._heartbeat_sent_at = (
            heartbeat_sent_at if heartbeat_sent_at is not None else {}
        )
        self._monotonic = monotonic or time.monotonic
        self._trace = trace or RelayActivityTrace(log=logger)
        # Outbox settles running on after a cancelled turn, kept referenced.
        self._outbox_finishes: set[asyncio.Future] = set()
        self._runtime_account_reader = runtime_account_reader
        self._runtime_account_error_state = (
            runtime_account_error_state
            if runtime_account_error_state is not None
            else {"code": ""}
        )
        # Child attendance adapters and the beside-cycle drain share this
        # lock, so one worker never sends two outbox rows concurrently through
        # the same Card channel.
        self._outbox_drain_lock = outbox_drain_lock
        # The LOCAL journal mapping gap this cycle found, if any, so a journal
        # view in the same cycle refuses with the cause instead of "unbound".
        self._journal_mapping_gap: dict[str, Any] | None = None

    async def _runtime_account(
        self,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Read one account sample and state what that sample established.

        A missing evidence object means "legacy sender / unchanged" to the
        board, so a current relay always sends one. A failed read is ``stale``
        rather than ``missing``: the board may retain the last successful
        identity while making its age explicit. Only a successful empty read,
        or a relay with no applicable reader, positively establishes
        ``missing``.
        """

        if self._runtime_account_reader is None:
            return {}, {
                "state": "missing",
                "source": "host-report",
                "observed_at": utc_now(),
            }
        try:
            sample = await self._runtime_account_reader()
            if isinstance(sample, SessionAccount):
                # W763: read from the session's own profile; a mismatch or an
                # unreadable profile attributes no account at all.
                account = normalize_runtime_account(sample.account) if sample.account else {}
                evidence = {
                    "state": "reported" if account else "missing",
                    "source": "session-profile",
                    "profile_state": sample.profile_state,
                    "observed_at": utc_now(),
                }
                self._runtime_account_error_state["code"] = ""
                return account, evidence
            account = normalize_runtime_account(sample)
        except DomainError as exc:
            definitely_missing = exc.code in {
                "work_runtime_account_missing",
                "work_runtime_account_unsupported",
            }
            if self._runtime_account_error_state.get("code") != exc.code:
                logger.warning(
                    "Problem Board could not read runtime account identity "
                    "worker_name=%s error_code=%s",
                    self.config.worker_name,
                    exc.code,
                )
                self._runtime_account_error_state["code"] = exc.code
            return {}, {
                "state": "missing" if definitely_missing else "stale",
                "source": "host-report",
                "observed_at": utc_now(),
            }
        self._runtime_account_error_state["code"] = ""
        return account, {
            "state": "reported" if account else "missing",
            "source": "host-report",
            "observed_at": utc_now(),
        }

    async def _add_runtime_account(self, payload: dict[str, Any]) -> None:
        account, evidence = await self._runtime_account()
        payload["runtime_account_evidence"] = evidence
        if account:
            payload["runtime_account"] = account
        if self._runtime_account_error_state.get("legacy_evidence"):
            _legacy_account_evidence(payload)

    def _add_project_states(self, payload: dict[str, Any]) -> None:
        """W1140: each further project's Card state ``{state, code, since}`` for the board's one diagnosis.

        Only an agent with further projects sends it. A board that predates it ignores the key (the heartbeat's
        payload is read field by field), so it needs no negotiation.
        """

        reader = getattr(self, "_project_states", None)
        if reader is None:
            return
        try:
            states = reader()
        except Exception as exc:  # noqa: BLE001 - advisory; the heartbeat goes without it
            logger.warning("Problem Board project states not read worker=%s code=work_relay_project_states_unread "
                           "error=%s", self.config.worker_name, type(exc).__name__)
            return
        if states:
            payload["project_states"] = {str(ref): dict(entry) for ref, entry in states.items()}

    def rebind_claude_profile(self, binding: Mapping[str, Any]) -> bool:
        """Take a binding the operator changed on this host; True when it changed (W763).

        The session stays open: only the resume line and the account read
        follow the new binding, from the next cycle on.
        """

        if _binding_key(self.config.claude_profile) == _binding_key(binding):
            return False
        self.config = replace(self.config, claude_profile=dict(binding))
        if self.config.runtime_kind == "claude-code":
            self._runtime_account_reader = lambda: read_session_account(self.config.claude_profile)
        return True

    async def _account_action(self, payload: dict[str, Any], send: Any) -> Any:
        """Publish or heartbeat; a board that predates W763 gets the evidence it reads.

        ``send`` makes the call itself, so every operation the relay issues
        stays a literal at its call site, where the worker profile contract
        enumerates them. A board without session-profile evidence refuses the
        whole call over its unknown field. Once refused, this relay rewrites
        ``payload`` (which ``send`` sends) to the W310 form, sends it again,
        and keeps that form from then on, so a client installed before its
        board loses no heartbeat.
        """

        try:
            return await send()
        except DomainError as exc:
            if exc.code != "work_runtime_account_evidence_invalid" or not _legacy_account_evidence(payload):
                raise
            # Shared with the per-project adapters, which are rebuilt every poll.
            if not self._runtime_account_error_state.get("legacy_evidence"):
                logger.warning(
                    "Problem Board board predates session-profile account evidence; sending the host-report form "
                    "worker_name=%s",
                    self.config.worker_name,
                )
            self._runtime_account_error_state["legacy_evidence"] = True
            return await send()

    def _trace_stage(self, stage: str, *, operation: str):
        return self._trace.stage(
            stage,
            channel=self.config.worker_name,
            operation=operation,
        )

    def _session_report_delta(
        self,
        *,
        project_ref: str,
        sessions: Sequence[Mapping[str, Any]],
    ) -> tuple[list[dict[str, Any]] | None, str]:
        projected = [_heartbeat_session_projection(value) for value in sessions]
        signature = content_hash(projected)
        if self._session_report_signatures.get(project_ref) == signature:
            return None, signature
        return projected, signature

    def _store_reads_delta(self, *, project_ref: str) -> tuple[dict[str, Any] | None, str]:
        """The last read of each local store by this worker, when it changed (W287).

        What range of which store the relay last read, per agent, so the board
        can show it. It never forces a heartbeat: it rides on the next one.
        """

        summaries = last_read_summaries(self.config.worker_name)
        signature = content_hash(_store_read_stable(summaries))
        if not summaries or self._store_reads_signatures.get(project_ref) == signature:
            return None, signature
        return summaries, signature

    def _compact_baseline_map(self) -> dict[tuple[str, str], Any]:
        # Narrow tests/one-shot adapters may be built without __init__.
        baselines = getattr(self, "_compact_baselines", None)
        if baselines is None:
            baselines = self._compact_baselines = {}
        return baselines

    def _forget_compact_baselines(self, project_ref: str) -> None:
        baselines = self._compact_baseline_map()
        baselines.pop(("sessions", project_ref), None)
        baselines.pop(("store_reads", project_ref), None)

    def _session_times(
        self, *, project_ref: str, projected: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]] | None:
        """The times-only form of a session report, or None when more changed (W827 S2b).

        Against the projection the Board last acknowledged: the same sessions
        in the same order, each differing at most in ``SESSION_TIME_FIELDS``
        (present in both or absent in both). Anything else is a full report.
        """

        previous = self._compact_baseline_map().get(("sessions", project_ref))
        if not isinstance(previous, list) or len(previous) != len(projected) or not projected:
            return None

        def stable(row: Mapping[str, Any]) -> tuple[dict[str, Any], tuple[bool, ...]]:
            return ({key: value for key, value in row.items() if key not in SESSION_TIME_FIELDS},
                    tuple(key in row for key in SESSION_TIME_FIELDS))

        times = []
        for old, new in zip(previous, projected):
            if stable(old) != stable(new):
                return None
            times.append({"session_id": new.get("session_id"),
                          **{key: new[key] for key in SESSION_TIME_FIELDS if key in new}})
        return times

    def _store_reads_changed(
        self, *, project_ref: str, summaries: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, dict[str, Any]] | None:
        """Only the stores whose read summary changed, or None for the full map (W827 S2b).

        Changed means what ``_store_reads_delta`` compares: everything but the
        ``ms``/``at`` telemetry. A store the Board never acknowledged, or one
        that disappeared, needs the full map, which replaces the stored one.
        """

        previous = self._compact_baseline_map().get(("store_reads", project_ref))
        if not isinstance(previous, dict) or not set(previous) <= set(summaries):
            return None
        signatures = _store_read_signatures(summaries)
        changed = {store: dict(summaries[store]) for store, signature in signatures.items()
                   if previous.get(store) != signature}
        return changed or None

    def _assignment_files_delta(
        self, *, project_ref: str, fresh: bool = False
    ) -> tuple[list[dict[str, Any]] | None, str]:
        """The tracked files in flight per active assignment and repository (W278 part B).

        Read from the worktrees this worker declared on this host (``pb worker
        workspace``), against the base commit the assignment binds for that
        repository. Published only when the set changed: a derived signal, not
        the handoff. No declaration means nothing here, and the board says so.
        """

        workspaces = self.field.workspaces(self.config.worker_name)
        observations = (
            observe_assignments(
                workspaces,
                self.field.list_assignments(self.config.project_id),
                worker_name=self.config.worker_name,
                observe=lambda path, *, base_commit="", limit=MAX_OBSERVED_PATHS_DEFAULT: self._worktree_observer(
                    path, base_commit=base_commit, limit=limit, fresh=fresh
                ),
            )
            if workspaces
            else []
        )
        signature = observations_signature(observations)
        if self._assignment_files_signatures.get(project_ref) == signature:
            return None, signature
        return observations, signature

    def _record_session_report(self, *, project_ref: str, signature: str) -> None:
        self._session_report_signatures[project_ref] = signature

    def _defer_until_attendance_read(self, command_ref: str) -> bool:
        """Whether a "not linked" refusal waits for a fresher attendance read (W304 join race).

        The local record is the only evidence at hand, and it can predate a
        link the board committed seconds ago (the relay re-stamps an unchanged
        cached snapshot, so its time says nothing about the link). The first
        refusal of a control forces a read from the board and defers; the
        refusal stands only once a read that completed after that first
        refusal still says "not linked". Both moments are this relay's own
        monotonic clock, so no two hosts' clocks are ever compared.
        """

        deferrals = self._attendance_cache.setdefault("not_linked_deferrals", {})
        first = deferrals.get(command_ref)
        if first is None:
            deferrals[command_ref] = self._monotonic()
            self._attendance_cache["initialized"] = False
            return True
        read_at = self._attendance_cache.get("board_read_monotonic")
        if read_at is not None and read_at > first:
            deferrals.pop(command_ref, None)
            return False
        self._attendance_cache["initialized"] = False
        return True

    def _board_project_refs(self) -> list[str]:
        """The projects the board's last attendance read lists; loop state."""

        return [
            str(entry.get("project_ref") or "")
            for entry in self._attendance_cache.get("items") or []
            if isinstance(entry, Mapping) and entry.get("project_ref")
        ]

    def _materialize_after_board_read(
        self, item: Mapping[str, Any], board_refs: Sequence[str]
    ) -> dict[str, Any] | None:
        """Deliver on the board's own attendance when it lists the control's project, else None.

        Writes the host record and the mailbox, so it runs in the channel's
        store thread; ``board_refs`` is read on the loop before (W461).
        """

        project_ref = str(item.get("project_ref") or "")
        board_refs = list(board_refs)
        if not project_ref or project_ref not in board_refs:
            return None
        try:
            self.field.sync_worker_attendances(self.config.worker_name, board_refs)
            return self._materialize_control_traced(item)
        except DomainError:
            return None

    def _materialize_control_traced(self, item: Mapping[str, Any]) -> dict[str, Any]:
        """Observe a completed store call on its existing executor, not an inferred arrival."""
        started = time.monotonic()
        receipt = self.field.materialize_control(item)
        payload = item.get("payload") or {}
        mail = payload.get("mail") if isinstance(payload, Mapping) else None
        record_wake(
            getattr(self, "_trace", None),
            "mail_replayed" if receipt.get("replayed") else "mail_materialized",
            str(item.get("recipient") or ""),
            reason="replayed_store_returned" if receipt.get("replayed") else "local_store_returned",
            control_ref=item.get("ref") or item.get("command_ref"),
            message_ref=receipt.get("message_ref"),
            source_message_ref=mail.get("source_message_ref") if isinstance(mail, Mapping) else None,
            remote_created_at=item.get("created_at"), delivery_status=receipt.get("delivery_status"),
            seconds=time.monotonic() - started,
        )
        return receipt

    async def _read_attendance_for_deferred_control(self) -> str:
        """Read attendance immediately after a cached not-linked result.

        The control is already leased, so waiting for the next supervisor poll
        adds the idle interval to a just-linked worker's welcome. Reuse the
        discovery heartbeat in this cycle. A failed optimization leaves the
        control deferred and cannot abort the rest of its leased batch.
        """

        # This is a best-effort latency read; no failure may strand its batch.
        try:
            discovery, republished = await self._heartbeat_with_republish(
                {"availability": "available"}, materialize=self._record_attendance_observation
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Problem Board immediate attendance read failed; controls remain "
                "deferred worker=%s error=%s",
                self.config.worker_name,
                str(getattr(exc, "code", "") or type(exc).__name__),
                exc_info=True,
            )
            return "unavailable"
        if (
            republished is not None
            and republished["remote"].get("pool_status") == "limbo"
        ):
            return "limbo"
        self._record_project_heartbeat("")
        refreshed = (
            "attendances" in discovery
            and bool(self._attendance_cache.get("initialized"))
        )
        if not refreshed:
            logger.warning(
                "Problem Board immediate attendance read returned no current "
                "snapshot; controls remain deferred worker=%s",
                self.config.worker_name,
            )
        return "refreshed" if refreshed else "unavailable"

    def _record_attendance_observation(self, value: Mapping[str, Any]) -> None:
        own = value.get("self")
        if isinstance(own, Mapping):
            # The worker's own owner and account, for whoami and context
            # (W304 finding 47). A record the host cannot keep never fails
            # the heartbeat that carried it.
            try:
                self.field.record_worker_board_record(self.config.worker_name, own)
            except DomainError:
                logger.debug("Could not keep the board's own record for %s.", self.config.worker_name, exc_info=True)
        if "attendances" in value:
            snapshot_is_current = True
            if "attendance_revision" in value:
                try:
                    revision = max(
                        0, int(value.get("attendance_revision") or 0)
                    )
                except (TypeError, ValueError):
                    revision = 0
                observed_revision = int(
                    self._attendance_cache.get("attendance_revision") or 0
                )
                snapshot_is_current = (
                    not self._attendance_cache.get(
                        "attendance_revision_observed"
                    )
                    or revision >= observed_revision
                )
                if snapshot_is_current:
                    self._attendance_cache["attendance_revision"] = revision
                    self._attendance_cache[
                        "attendance_revision_observed"
                    ] = True
            elif self._attendance_cache.get("attendance_revision_observed"):
                snapshot_is_current = False
            if snapshot_is_current:
                # When the board last answered with the attendance, on this
                # relay's clock (W304 join race).
                self._attendance_cache["board_read_monotonic"] = self._monotonic()
                self._attendance_cache["initialized"] = True
                self._attendance_cache["items"] = [
                    dict(item)
                    for item in value.get("attendances") or []
                    if isinstance(item, Mapping) and item.get("project_ref")
                ]
                self._heartbeat_teams().retain_projects({
                    str(item["project_ref"]) for item in self._attendance_cache["items"]
                })
                self._heartbeat_replies().retain_projects({
                    str(item["project_ref"]) for item in self._attendance_cache["items"]
                })
        if value.get("worker_alias"):
            self._attendance_cache["worker_alias"] = str(value["worker_alias"])
        if "host_retirements" in value:
            self._attendance_cache["host_retirements"] = [
                dict(item)
                for item in value.get("host_retirements") or []
                if isinstance(item, Mapping)
            ]

    def _invalidate_cached_project(self, project_ref: str) -> None:
        self._heartbeat_teams().forget(project_ref)
        self._heartbeat_replies().forget(project_ref)
        self._attendance_cache["initialized"] = False
        self._attendance_cache["items"] = [
            dict(item)
            for item in self._attendance_cache.get("items") or []
            if isinstance(item, Mapping)
            and str(item.get("project_ref") or "") != project_ref
        ]
        self._session_report_signatures.pop(project_ref, None)
        self._forget_compact_baselines(project_ref)
        self._heartbeat_sent_at.pop(project_ref, None)

    def _active_poll_interval(
        self, sessions: Sequence[Mapping[str, Any]]
    ) -> int:
        intervals = [
            max(5, int(session.get("check_interval_seconds") or 30))
            for session in sessions
        ]
        return min(
            [self.config.reconcile_ceiling_seconds, *intervals]
            if intervals
            else [self.config.reconcile_ceiling_seconds]
        )

    def _project_heartbeat_wait(
        self,
        *,
        project_ref: str,
        sessions: Sequence[Mapping[str, Any]],
        interval_seconds: int | None = None,
    ) -> float:
        last_sent = self._heartbeat_sent_at.get(project_ref)
        if last_sent is None:
            return 0.0
        elapsed = max(0.0, self._monotonic() - last_sent)
        interval = (
            max(1, int(interval_seconds))
            if interval_seconds is not None
            else self._active_poll_interval(sessions)
        )
        return max(0.0, float(interval) - elapsed)

    def _discovery_heartbeat_wait(
        self, sessions: Sequence[Mapping[str, Any]]
    ) -> float:
        interval = (
            self.config.idle_reconcile_ceiling_seconds
            if self._attendance_cache.get("initialized")
            and not self._attendance_cache.get("items")
            else self._active_poll_interval(sessions)
        )
        return self._project_heartbeat_wait(
            project_ref="",
            sessions=sessions,
            interval_seconds=interval,
        )

    def _record_project_heartbeat(self, project_ref: str, *, started_at: float | None = None) -> None:
        """Note an answered heartbeat. The next one is timed from when this one STARTED (``started_at``, monotonic):
        a slow answer (5-60 s on a busy board) must never push the next heartbeat back by its own latency, or the
        board sees the interval plus that latency between heartbeats and calls a live relay stale."""

        self._heartbeat_sent_at[project_ref] = self._monotonic() if started_at is None else float(started_at)

    def _model_session_report(
        self, project_ref: str, sessions: Sequence[Mapping[str, Any]], cadence_of: Callable[[], int],
    ) -> dict[str, Any] | None:
        """Sample only when sending a heartbeat. Keep process identity on the host.

        ``cadence_of`` is read only once a sample is taken, so a heartbeat without
        this session's native binding needs no cadence."""

        native_id = getattr(self.config, "runtime_session_id", "")
        if not native_id or not any(row.get("session_id") == native_id for row in sessions):
            return None
        worker = self.field.read_worker(self.config.worker_name)
        binding = worker.get("model_session_binding")
        listener = worker.get("listener")
        if not isinstance(binding, Mapping) or binding.get("session_id") != native_id:
            return None
        if not isinstance(listener, Mapping):
            return None
        cadence = cadence_of()
        last_sent = self._heartbeat_sent_at.get(project_ref)
        late = max(0, math.ceil(self._monotonic() - last_sent - cadence)) if last_sent is not None else 0
        sample = {
            "bound_at": binding.get("bound_at"),
            "observed_at": utc_now(),
            "state": "detached" if listener.get("state") == "detached" else observe_session(binding),
            "cadence_seconds": cadence,
            "jitter_seconds": min(cadence, max(5, late)),
        }
        return {"session_id": native_id, "model_session": sample}

    def request_attendance_refresh(
        self,
        *,
        kind: str,
        refs: Mapping[str, Any] | None = None,
    ) -> bool:
        """Invalidate for one attendance revision newer than the snapshot."""

        clean_kind = str(kind or "")
        clean_refs = dict(refs or {})
        if clean_kind not in {
            "project.linked",
            "project.unlinked",
            "worker.retired",
        }:
            return False

        try:
            hint_revision = max(
                0, int(clean_refs.get("attendance_revision") or 0)
            )
        except (TypeError, ValueError):
            hint_revision = 0
        observed_revision = int(
            self._attendance_cache.get("attendance_revision") or 0
        )
        if hint_revision:
            if hint_revision <= observed_revision:
                return False
            if not self._attendance_cache.get("initialized"):
                return False
            self._attendance_cache["initialized"] = False
            return True

        # Once this relay has observed the revisioned snapshot contract, a
        # legacy unversioned hint cannot be ordered and therefore cannot force
        # presence traffic. The idle deadline remains the compatibility path.
        if self._attendance_cache.get("attendance_revision_observed"):
            return False

        if clean_kind == "worker.retired":
            if self._attendance_cache.get("retirement_hint_seen"):
                return False
            self._attendance_cache["retirement_hint_seen"] = True
            if not self._attendance_cache.get("initialized"):
                return False
            self._attendance_cache["initialized"] = False
            return True

        if not self._attendance_cache.get("initialized"):
            return False

        project_ref = str(clean_refs.get("project_ref") or "")
        if not project_ref:
            return False
        attendance = next(
            (
                item
                for item in self._attendance_cache.get("items") or []
                if isinstance(item, Mapping)
                and str(item.get("project_ref") or "") == project_ref
            ),
            None,
        )
        if clean_kind == "project.linked":
            hinted_role = str(clean_refs.get("role") or "")
            if attendance is not None and (
                not hinted_role
                or str(attendance.get("role") or "") == hinted_role
            ):
                return False
        elif attendance is None:
            return False

        self._attendance_cache["initialized"] = False
        return True

    def _next_project_heartbeat_seconds(
        self,
        *,
        project_ref: str,
        sessions: Sequence[Mapping[str, Any]],
    ) -> int:
        remaining = self._project_heartbeat_wait(
            project_ref=project_ref,
            sessions=sessions,
        )
        return max(1, math.ceil(remaining))

    def _receiver_refusal(self, control: Mapping[str, Any]) -> str:
        kind = str(control.get("kind") or "")
        if kind == "session.resume":
            return (
                ""
                if self.config.allow_session_resume_view
                else "receiver_policy_session_resume_view_denied"
            )
        # A reply answers a message this worker sent to the operator. The
        # receiver policy gates new authority arriving at the host, not the
        # operator's answer to the worker's own question, so it is never
        # refused for its kind.
        # W370: a project-file view is a read-only view of a file the board
        # lists, like a journal view, so a host that allows journal views
        # allows it without editing its stored policy.
        # W1068: a PM Center console read is read-only too, and is allowed the same way.
        allowed = kind in self.config.allowed_control_kinds or (
            kind in {FILE_VIEW_KIND, relay_core_view.CORE_VIEW_KIND}
            and "journal.read" in self.config.allowed_control_kinds
        )
        if kind != "reply" and not allowed:
            return "receiver_policy_control_kind_denied"
        payload = control.get("payload") if isinstance(control.get("payload"), Mapping) else {}
        payload_bytes = len(
            json.dumps(
                payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        )
        if payload_bytes > self.config.max_control_bytes:
            return "receiver_policy_control_too_large"
        if kind == "mail":
            sender = str(control.get("sender") or "").strip().lower()
            peers = set(self.config.allowed_peer_workers)
            if not sender or ("*" not in peers and sender not in peers):
                return "receiver_policy_peer_denied"
        return ""

    # What each receiver-policy refusal names, so the sender and the host
    # owner see the setting that decided it (W304 finding 38).
    RECEIVER_POLICY_SETTINGS = {
        "receiver_policy_peer_denied": "receiver_policy.allowed_peer_workers",
        "receiver_policy_control_kind_denied": "receiver_policy.allowed_control_kinds",
        "receiver_policy_control_too_large": "receiver_policy.max_control_bytes",
        "receiver_policy_session_resume_view_denied": "receiver_policy.allow_session_resume_view",
    }

    def _receiver_policy_failure(self, control: Mapping[str, Any], code: str) -> dict[str, Any]:
        setting = self.RECEIVER_POLICY_SETTINGS.get(code, "receiver_policy")
        sender = str(control.get("sender") or "")
        reason = (
            f"The receiving host accepts mail only from the peers in {setting}, and {sender or 'this sender'} is not one. "
            "The host owner changes it with `pb host configure --allow-peer-worker`."
            if code == "receiver_policy_peer_denied"
            else f"The receiving host's {setting} refused this {control.get('kind') or 'control'}."
        )
        payload = control.get("payload") if isinstance(control.get("payload"), Mapping) else {}
        mail = payload.get("mail") if isinstance(payload.get("mail"), Mapping) else {}
        return {
            "message_ref": str(control.get("ref") or control.get("command_ref") or ""),
            # The sender's own ref for the mail, so its delivery row is marked refused.
            "source_message_ref": str(mail.get("source_message_ref") or ""),
            "code": code,
            "field": setting,
            "field_source": "receiver_policy",
            "value": sender if code == "receiver_policy_peer_denied" else str(control.get("kind") or ""),
            "reason": reason,
        }

    async def _settle_leased_control(
        self,
        command_ref: str,
        *,
        action: str,
        payload: Mapping[str, Any],
        kind: str = "",
        sender: str = "",
    ) -> bool:
        """Settle one leased control, log a refusal with its reason, and never close the channel.

        W304 finding 38: a refusal logged nothing, and the board's receipt for
        an applied refusal (the control, state "refused") was read as a
        refused operation, which closed the worker channel. A board that
        predates the applied marker is recognized by that state. Any other
        failure is logged, and the lease expires so the control plane offers
        the control again: one control never stops the rest.
        """

        target_state = "refused" if action == "control.refuse" else "acknowledged"
        if action == "control.refuse":
            logger.warning(
                "Problem Board relay refused control control=%s kind=%s sender=%s worker=%s summary=%s",
                command_ref,
                kind or "unknown",
                sender or "unknown",
                self.config.worker_name,
                str(payload.get("result_summary") or ""),
            )
        try:
            # Literal actions, so the worker profile's coverage stays provable
            # from this file (applications test_bundle_contract).
            if action == "control.refuse":
                await self.client.action(object_ref=command_ref, action="control.refuse", payload=dict(payload))
            else:
                await self.client.action(object_ref=command_ref, action="control.acknowledge", payload=dict(payload))
            return True
        except DomainError as exc:
            details = dict(exc.details or {})
            if details.get("outcome_state") == target_state and details.get("applied") is not False:
                # The board applied it and returned the control, whose own
                # state is the settled one (a board before the applied marker).
                return True
            logger.warning(
                "Problem Board relay could not settle control control=%s action=%s kind=%s code=%s status=%s reason=%s; "
                "the lease expires and the control is offered again",
                command_ref,
                action,
                kind or "unknown",
                exc.code,
                exc.status,
                str(exc),
            )
            return False

    async def _refuse_malformed_control(
        self,
        *,
        command_ref: str,
        kind: str,
        lease_id: str,
        error: Exception,
    ) -> dict[str, Any]:
        if isinstance(error, DomainError):
            code = error.code
            reason = str(error)
            details = dict(error.details)
        else:
            code = "field_control_payload_invalid"
            reason = str(error) or type(error).__name__
            details = {"field": "payload", "value_type": type(error).__name__}
        target = resolve_delivery_failure_target(
            {"code": code, "details": details}
        )
        failure = {
            "message_ref": command_ref,
            "code": code,
            **target.as_payload(),
            "reason": reason,
        }
        logger.warning(
            "Problem Board rejected malformed control control=%s kind=%s "
            "code=%s field=%s; continuing with the batch",
            command_ref,
            kind,
            code,
            failure["field"] or "unreported",
        )
        await self._settle_leased_control(
            command_ref,
            action="control.refuse",
            kind=kind,
            payload={
                "lease_id": lease_id,
                "lease_owner": self.config.relay_id,
                "result_summary": f"Local materialization refused: {code}",
                "result": {"delivery_failure": failure},
            },
        )
        return failure

    def _journal_notice_event(self, *, key: str, summary: str, metadata: Mapping[str, Any]) -> bool:
        try:
            self.field.enqueue_service_event(
                str(self.config.project_id),
                worker_name=self.config.worker_name,
                kind=JOURNAL_NOTICE_KIND,
                summary=summary,
                source_event_ref=f"relay:{key}",
                metadata=dict(metadata),
                idempotency_key=key,
            )
            return True
        except DomainError:
            # The project is not materialized here yet: the next cycle tries again.
            return False

    def _journal_record(self, project_ref: str) -> dict[str, Any]:
        try:
            return dict(self.field.journal_incident_record(self.config.worker_name, project_ref) or {})
        except DomainError:
            return {}

    def _write_journal_record(self, project_ref: str, record: Mapping[str, Any] | None) -> bool:
        try:
            self.field.write_journal_incident_record(self.config.worker_name, project_ref, record)
            return True
        except DomainError:
            logger.debug("Could not write the journal incident record.", exc_info=True)
            return False

    def _journal_open_key(self, record: Mapping[str, Any]) -> str:
        return f"journal:{self.config.worker_name}:{record.get('project_ref')}:{record.get('since')}"

    def _journal_close_key(self, record: Mapping[str, Any]) -> str:
        return f"{self._journal_open_key(record)}:restored"

    def _queue_journal_open(self, record: Mapping[str, Any]) -> bool:
        metadata = {
            "notice": "journal",
            "state": "unavailable",
            "project_ref": str(record.get("project_ref") or ""),
            "repository": str(record.get("repository") or ""),
            "path": str(record.get("path") or ""),
            "error_code": str(record.get("error_code") or ""),
            "since": str(record.get("since") or ""),
            "runtime_kind": self.config.runtime_kind,
            "runtime_session_id": self.config.runtime_session_id,
            "worker_alias": self.config.worker_alias or "",
            "reported_by": "relay",
        }
        return self._journal_notice_event(
            key=self._journal_open_key(record), summary=str(record.get("message") or ""), metadata=metadata
        )

    def _queue_journal_close(self, record: Mapping[str, Any]) -> bool:
        metadata = {
            "notice": "journal",
            "state": "available",
            "project_ref": str(record.get("project_ref") or ""),
            "since": str(record.get("since") or ""),
            "restored_at": str(record.get("closed_at") or ""),
            "reported_by": "relay",
        }
        return self._journal_notice_event(
            key=self._journal_close_key(record),
            summary=f"journal available again for {record.get('project_ref')}",
            metadata=metadata,
        )

    def _report_journal_incident(self, project_ref: str, gap: Mapping[str, Any] | None) -> None:
        """Report a project's journal being unavailable once, and its return once (W304 D13).

        The same record and phases as the notification-path incident: the
        record is written before the first event (the intent is the gate), each
        event's phase moves from pending to enqueued, a phase lost after an
        enqueue is repaired from the outbox receipt, and a relay rebuilt or
        restarted in the middle resumes from the record it finds. So the card
        is told once that the journal is unavailable and once that it is back.
        """

        record = self._journal_record(project_ref)
        if record and record.get("close_note") == "pending":
            if self._note_exists(self._journal_close_key(record)) or self._queue_journal_close(record):
                self._write_journal_record(project_ref, None)
                record = {}
            else:
                return
        if gap is not None:
            same = (
                record
                and record.get("error_code") == gap["error_code"]
                and record.get("path", "") == gap.get("path", "")
            )
            if same:
                if record.get("open_note") == "enqueued":
                    return
                if self._note_exists(self._journal_open_key(record)) or self._queue_journal_open(record):
                    record["open_note"] = "enqueued"
                    self._write_journal_record(project_ref, record)
                return
            if record:
                # A different gap replaced the one on record: close the old one if it was ever told.
                if record.get("open_note") == "enqueued" or self._note_exists(self._journal_open_key(record)):
                    record["closed_at"] = utc_now()
                    if not self._queue_journal_close(record):
                        record["close_note"] = "pending"
                        self._write_journal_record(project_ref, record)
                        return
                self._write_journal_record(project_ref, None)
            record = {
                "project_ref": project_ref,
                "since": utc_now(),
                "repository": str(gap.get("repository") or ""),
                "path": str(gap.get("path") or ""),
                "error_code": str(gap["error_code"]),
                "message": str(gap["message"]),
                "open_note": "pending",
            }
            if not self._write_journal_record(project_ref, record):
                return
            if self._queue_journal_open(record):
                record["open_note"] = "enqueued"
                self._write_journal_record(project_ref, record)
            return
        if not record:
            return
        told = record.get("open_note") == "enqueued" or self._note_exists(self._journal_open_key(record))
        if not told:
            # Back before anyone was told: nothing to close.
            self._write_journal_record(project_ref, None)
            return
        record["open_note"] = "enqueued"
        record["closed_at"] = record.get("closed_at") or utc_now()
        record["close_note"] = "pending"
        if not self._write_journal_record(project_ref, record):
            return
        if self._queue_journal_close(record):
            self._write_journal_record(project_ref, None)

    def _reconcile_journal_binding(self, heartbeat: Mapping[str, Any]) -> dict[str, Any]:
        if self.journal_workspace is None:
            return {"state": "disabled"}
        binding = heartbeat.get("journal_binding")
        if not isinstance(binding, Mapping) or not binding.get("journal_home_ref"):
            self.journal_workspace.initialize()
            return {"state": "unbound", "project_ref": f"work:project:{self.config.project_id}"}
        project_ref = f"work:project:{self.config.project_id}"
        try:
            result = self.journal_workspace.reconcile(
                binding,
                create_home=self.config.create_missing_journal_home,
            )
        except DomainError as exc:
            return self._journal_binding_error(binding, exc)
        return self._journal_binding_result(result)

    async def _reconcile_journal_binding_background(self, heartbeat: Mapping[str, Any]) -> dict[str, Any]:
        if self.journal_workspace is None:
            return {"state": "disabled"}
        # Poll and the view lock belong to this loop. Slow journal work has
        # its own executor; only its completed incident/field effects share
        # the channel's serialized store executor (W461).
        ready, result = self._journal_refresh_worker.poll(
            self.journal_workspace, heartbeat,
            create_home=self.config.create_missing_journal_home,
        )
        if not ready:
            return {"state": "refresh_pending"}
        if isinstance(result, DomainError):
            binding = dict(heartbeat.get("journal_binding") or {})
            return await run_off_loop(
                self._journal_binding_error, binding, result,
                executor=self._store_thread(),
            )
        if result and result.get("state") == "unbound":
            return {**result, "project_ref": f"work:project:{self.config.project_id}"}
        assert result is not None
        return await run_off_loop(
            self._journal_binding_result, result, executor=self._store_thread(),
        )

    async def aclose(self) -> None:
        await self._journal_refresh_worker.aclose()

    def _journal_binding_error(self, binding: Mapping[str, Any], exc: DomainError) -> dict[str, Any]:
        if exc.code not in LOCAL_JOURNAL_MAPPING_CODES:
            raise exc
        assert self.journal_workspace is not None
        project_ref = f"work:project:{self.config.project_id}"
        details = dict(exc.details or {})
        repository = str(details.get("repository") or details.get("alias") or "")
        path = str(details.get("path") or "")
        gap = {
            "state": "index_unavailable" if exc.code.startswith(("journal_index_", "journal_source_")) else "unmapped",
            "project_ref": project_ref,
            "journal_home_ref": str(binding.get("journal_home_ref") or ""),
            "error_code": exc.code,
            "error_summary": str(exc),
            "repository": repository,
            "path": path,
            # One sentence for the worker and the operator (W304 D13).
            "message": (
                f"journal unavailable for {project_ref}: {repository} not found at {path}"
                if path else f"journal unavailable for {project_ref}: {exc}"
            ),
            "mapped_repositories": sorted(self.journal_workspace.repositories.roots),
            "workspace": str(self.journal_workspace.repositories.workspace or ""),
        }
        self._journal_mapping_gap = gap
        key = (self.config.relay_id, project_ref, exc.code)
        if key not in _reported_journal_gaps:
            _reported_journal_gaps.add(key)
            logger.warning(
                "Problem Board %s (code=%s ref=%s workspace=%s); controls still flow, "
                "journal views refuse until the worker clones the repository into "
                "its workspace (project-workspace.md step 2)",
                gap["message"], exc.code, gap["journal_home_ref"], gap["workspace"] or "-",
            )
        self._report_journal_incident(project_ref, gap)
        return gap

    def _journal_binding_result(self, result: Mapping[str, Any]) -> dict[str, Any]:
        project_ref = f"work:project:{self.config.project_id}"
        self._report_journal_incident(project_ref, None)
        self._journal_mapping_gap = None
        _reported_journal_gaps.difference_update(
            {key for key in _reported_journal_gaps if key[:2] == (self.config.relay_id, project_ref)}
        )
        channel = (self.config.relay_id, self.config.worker_name, project_ref)
        bound = (str(result["journal_home_ref"]), int(result.get("revision") or 0))
        previous = _logged_journal_bindings.get(channel)
        if previous != bound:
            _logged_journal_bindings[channel] = bound
            logger.info(
                "Problem Board journal %s for %s on worker=%s: %s (revision %s)",
                "bound" if previous is None else "rebound",
                project_ref,
                self.config.worker_name,
                bound[0],
                bound[1],
            )
        return {
            "state": "bound",
            "journal_home_ref": result["journal_home_ref"],
            "project_artifact_ref": result["project_artifact_ref"],
            "local_project_artifact": result["local_project_artifact"],
            "revision": result["revision"],
            "changed": result["changed"],
            "indexed_entries": result["indexed_entries"],
        }

    async def _publish_worker(
        self,
        *,
        reconcile_ceiling_seconds: int | None = None,
        relay_degraded_intervals: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        capabilities = set(self.config.capabilities)
        if self.journal_workspace is not None:
            capabilities.add("journal-view")
        # W370: this relay serves views of the project's listed files.
        capabilities.add("file-view")
        if self._extra_capabilities is not None:
            capabilities.update(str(item) for item in self._extra_capabilities() if str(item))
        # W1068: this relay serves the PM Center console when the package is installed here and one attended
        # project's Core is on this machine.
        if await asyncio.to_thread(self._serves_core_view):
            capabilities.add(relay_core_view.CORE_VIEW_CAPABILITY)
        published_capabilities = sorted(capabilities)
        # The advertised interval sizes the board's relay window (three
        # intervals), so an idling worker publishes the interval it will
        # actually keep rather than reporting stale between slow cycles.
        interval = int(reconcile_ceiling_seconds or self.config.reconcile_ceiling_seconds)
        payload: dict[str, Any] = {
            "worker_name": self.config.worker_name,
            "worker_alias": self.config.worker_alias,
            "worker_identity": self.config.worker_identity,
            "runtime_kind": self.config.runtime_kind,
            "runtime_session_id": self.config.runtime_session_id,
            "capabilities": published_capabilities,
            "host_id": self.config.host_id,
            "host_label": self.config.host_label,
            "host_kind": self.config.host_kind,
            "relay_id": self.config.relay_id,
            "reconcile_ceiling_seconds": interval,
            # The pre-rename key stays on the wire for one transition so a
            # board or widget still reading it does not lose the value and
            # quietly fall back to a default ceiling.
            "poll_interval_seconds": interval,
            "repository_urls": dict(self.config.source_repository_urls),
        }
        await self._add_runtime_account(payload)
        completed = [
            {
                "code": str(item.get("code") or ""),
                "started_at": str(item.get("started_at") or ""),
                "ended_at": str(item.get("ended_at") or ""),
            }
            for item in relay_degraded_intervals
            if isinstance(item, Mapping)
            and item.get("code")
            and item.get("started_at")
            and item.get("ended_at")
        ][-20:]
        if completed:
            payload["relay_degraded_intervals"] = completed
        # W1014: the board builds the last known resume line from these while this relay is offline.
        # Review P2: a host that refuses the live Resume view (receiver_policy.
        # allow_session_resume_view false) sends none of it either; the marker
        # replaces any line an earlier, allowed publish stored.
        details = {"unavailable": "receiver_policy_session_resume_view_denied"} if not self.config.allow_session_resume_view else resume_details(
            runtime_kind=self.config.runtime_kind,
            runtime_session_id=self.config.runtime_session_id,
            working_directory=self.config.workspace or self.config.working_directory,
            launch=self.config.runtime_launch,
            profile=resume_profile(self.config.claude_profile),
            kdcube_profile=self.config.kdcube_profile,
        )
        # Always sent by this client: {"unavailable": code} replaces an earlier line
        # (review P2); only a client older than W1014 omits the field.
        payload["resume_details"] = details
        # W1253: a channel whose agent program clearly doesn't run (quit, or gone before this relay restarted) is
        # never published as present. Opening its channel once counted as a heartbeat and kept it shown running for
        # three intervals; the board keeps its last heartbeat when this says so. An unknown answer sends nothing.
        gone = await asyncio.to_thread(self._program_gone)
        if gone:
            payload["program_running"] = False
        response = await self._account_action(
            payload,
            lambda: self.client.action(object_ref="work:worker:self", action="worker.publish", payload=payload),
        )
        self._published_interval = interval
        self._published_gone = gone
        remote = _object_result(response)
        self._record_attendance_observation(remote)
        local = await run_off_loop(
            self.field.register_worker,
            executor=self._store_thread(),
            worker_name=self.config.worker_name,
            worker_alias=str(remote.get("worker_alias") or self.config.worker_alias),
            worker_identity=str(
                remote.get("worker_identity") or self.config.worker_identity
            ),
            runtime_kind=self.config.runtime_kind,
            runtime_session_id=str(
                remote.get("runtime_session_id") or self.config.runtime_session_id
            ),
            capabilities=published_capabilities,
            authority_label=str(remote.get("authority_label") or "remote-authority"),
            host_id=self.config.host_id,
            host_label=self.config.host_label,
            host_kind=self.config.host_kind,
            relay_id=self.config.relay_id,
            reconcile_ceiling_seconds=interval,
            attended_project_refs=[
                str(item.get("project_ref") or "")
                for item in remote.get("attendances") or []
                if isinstance(item, Mapping) and item.get("project_ref")
            ] if "attendances" in remote else None,
            worker_ref=str(remote.get("worker_ref") or ""),
            worker_id=str(remote.get("worker_id") or ""),
            control_plane_state="published",
        )
        remote_status = str(remote.get("pool_status") or "active")
        if local.get("pool_status") != remote_status and remote_status in {"active", "limbo"}:
            local = self.field.set_worker_status(
                self.config.worker_name,
                remote_status,
                actor="control-plane",
                reason=str(remote.get("eviction_reason") or "remote pool state"),
            )
        return {"remote": remote, "local": local}

    async def publish_relay_degraded_intervals(
        self, intervals: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Offer completed local outages once the Card-authorized route recovers."""

        return await self._publish_worker(
            reconcile_ceiling_seconds=self._published_interval,
            relay_degraded_intervals=intervals,
        )

    def _pull_lock(self) -> asyncio.Lock:
        locks = getattr(self.client, "_problem_board_pull_locks", None)
        if not isinstance(locks, dict):
            locks = {}
            try:
                setattr(self.client, "_problem_board_pull_locks", locks)
            except AttributeError:  # a client that takes no attributes: one lock per adapter
                pass
        return locks.setdefault(self.config.project_id, asyncio.Lock())

    def _on_push_event(self, event: Mapping[str, Any]) -> None:
        """W794, W875: a ``control.available`` push for this project claims that control now.

        Operator, 2026-10-13: "why requesting the doc should care if coord busy or no at all". Operator,
        2026-10-15 (W875), verbatim: "this pulling is wrong. we have data bus. why its pull if this must be push."
        """

        refs = _pushed_control_refs(event)
        if refs is None or str(refs.get("project_ref") or "") != f"work:project:{self.config.project_id}":
            return
        self._claim_pushed(str(refs.get("control_ref") or ""))

    def _on_core_view_input(self, event: Mapping[str, Any]) -> bool:
        """W1068: hold a pushed console input for this project's read; codes and sizes are logged, never the input.

        True for every console-input push, held or refused: the Data Bus client then keeps no copy of it in its
        generic event queue (review of #1051), so the only copy is the expiring one in ``INPUT_STORE``.
        """

        if not relay_core_view.is_input_event(event):
            return False
        try:
            parsed = relay_core_view.input_event(event)
        except Exception as exc:  # noqa: BLE001 - review of #1051: consumed whatever the parse raised
            relay_core_view.LOGGER.warning("Problem Board core view input outcome=refused code=%s project=%s",
                                           getattr(exc, "code", "") or "core_view_input_invalid",
                                           f"work:project:{self.config.project_id}")
            return True
        if parsed is None:
            return False
        project_ref, request_id, tool, value, size = parsed
        if project_ref == f"work:project:{self.config.project_id}":
            relay_core_view.INPUT_STORE.put(project_ref, request_id, tool, value, size)
        return True

    def _on_core_view_answer(self, event: Mapping[str, Any]) -> bool:
        """W1218: hold the board's answer to this agent's PM Center read for the command waiting on it; True for every
        such push for this project, so the Data Bus client keeps no copy in its generic event queue."""

        if not knowledge_reads.is_answer_event(event):
            return False
        parsed = knowledge_reads.answer_event(event)
        own = f"work:project:{self.config.project_id}"
        if parsed is None:
            knowledge_reads.LOGGER.warning("Problem Board knowledge read outcome=refused code=knowledge_answer_invalid "
                                           "project=%s", own)
            return True
        project_ref, request_id, payload = parsed
        if project_ref != own:
            return False   # another project's adapter on this client holds it
        knowledge_reads.hold_answer(self.field.root, request_id, payload)
        return True

    def _on_terminal_input(self, event: Mapping[str, Any]) -> bool:
        """W1183: a terminal input pushed to this agent's channel goes to the machine's TerminalHost; True for every
        terminal input, so the Data Bus client keeps no copy of it in its generic event queue."""

        if not machine_terminal.is_input_event(event):
            return False
        handler = getattr(self, "terminal_input", None)
        if handler is None:
            machine_terminal.logger.warning("Problem Board agent terminal outcome=refused "
                                            "code=work_agent_terminal_no_host agent=%s", self.config.worker_name)
            return True
        # The operator's live test (7 Dec 2026 11:00Z): a terminal belongs to the agent, not to one project. A push for
        # any project this agent attends goes through for that project (its screen leaves with that project's Card);
        # one for a project it doesn't attend is refused by the terminal host, which tells the board.
        own = f"work:project:{self.config.project_id}"
        pushed = machine_terminal.pushed_project(event)
        project = pushed if pushed and (pushed == own or pushed in self._board_project_refs()) else own
        return bool(handler(self.config.worker_name, project, event))

    def _on_direct_push_event(self, event: Mapping[str, Any]) -> None:
        """W875: a pushed direct control (no project_ref: discards, attendance notices) is claimed in the direct scope."""

        refs = _pushed_control_refs(event)
        if refs is None or str(refs.get("project_ref") or ""):
            return
        self._claim_pushed(str(refs.get("control_ref") or ""), project_ref="")

    def _claim_pushed(self, control_ref: str, *, project_ref: str | None = None) -> None:
        """Queue one pushed control for its claim; one task per adapter claims them in turn under the pull lock.

        The claim is ``control.pull`` with ``control_ref`` (EMain, 2026-10-15: "GO with (i)"): the board leases
        only that control under the pull's fence, so of two live sessions of one Card exactly one handles it.
        A board without the field returns every available control of the scope, the W794 pull. A failed claim
        is not retried here: the board pushes an unclaimed control again on the worker's heartbeat (W875 B1).
        """

        self._pushed_refs.add(control_ref)
        if self._immediate_pull is not None and not self._immediate_pull.done():
            return
        try:
            self._immediate_pull = asyncio.get_running_loop().create_task(
                self._claim_pushed_controls(project_ref)
            )
        except RuntimeError:  # no running loop: the ref waits for the next push or catch-up
            self._immediate_pull = None

    async def _claim_pushed_controls(self, project_ref: str | None) -> dict[str, int]:
        served: dict[str, int] = {}
        while self._pushed_refs:
            # A pull of the whole scope ("") serves every pushed ref with it.
            control_ref = "" if "" in self._pushed_refs else self._pushed_refs.pop()
            if not control_ref:
                self._pushed_refs.clear()
            try:
                async with self._pull_lock():
                    counts = await self._pull_controls(project_ref=project_ref, control_ref=control_ref)
            except Exception as exc:  # noqa: BLE001 - the board pushes it again (W875 B1)
                logger.warning(
                    "Problem Board relay pushed control claim failed worker=%s code=%s",
                    self.config.worker_name, getattr(exc, "code", "") or type(exc).__name__,
                )
                continue
            for key, value in counts.items():
                served[key] = served.get(key, 0) + int(value or 0)
        return served

    def _catch_up_due(self, scope: str) -> tuple[bool, int | None]:
        """W875 B3: a scope is pulled once per Data Bus connection (cold start or reconnect), never per turn.

        Pushes are at most once and a socket drop loses those sent meanwhile, so the first turn on each new
        connection generation pulls the scope once. A client that reports no generation pulls every turn, as
        before W875.
        """

        generation = getattr(self.client, "connection_generation", None)
        if type(generation) is not int or generation < 1:
            return True, None
        if self._caught_up_generations().get(scope) != generation:
            return True, generation
        # W1116: a wake the board sent to another session, or one a socket lost without reconnecting, is found by
        # the next periodic pull, never after hours of silence.
        pulled = self._scope_pulled_at().get(scope)
        return pulled is None or self._monotonic() - pulled >= SCOPE_REPULL_SECONDS, generation

    def _record_caught_up(self, scope: str, generation: int | None,
                          controls: Mapping[str, Any] | None = None) -> None:
        reason = "connection"
        if generation is not None:
            caught = self._caught_up_generations()
            reason = "periodic" if caught.get(scope) == generation else "connection"
            caught[scope] = generation
            self._scope_pulled_at()[scope] = self._monotonic()
        logger.info(
            "Problem Board relay scope pulled worker_name=%s project=%s reason=%s controls_materialized=%s",
            self.config.worker_name, scope or "direct", reason,
            (controls or {}).get("controls_materialized", 0),
        )

    def _scope_pulled_at(self) -> dict[str, float]:
        # On the client, like the caught-up generations: project adapters are rebuilt every discovery turn.
        pulled = getattr(self.client, "_problem_board_pulled_at", None)
        if pulled is None:
            pulled = {}
            try:
                setattr(self.client, "_problem_board_pulled_at", pulled)
            except AttributeError:
                pulled = self.__dict__.setdefault("_problem_board_pulled_at", {})
        return pulled

    def _caught_up_generations(self) -> dict[str, int]:
        # On the client, like the pull locks: project adapters are rebuilt every discovery turn.
        caught = getattr(self.client, "_problem_board_caught_up", None)
        if caught is None:
            caught = {}
            try:
                setattr(self.client, "_problem_board_caught_up", caught)
            except AttributeError:
                caught = self.__dict__.setdefault("_problem_board_caught_up", {})
        return caught

    async def _pull_controls(self, *, project_ref: str | None = None, control_ref: str = "") -> dict[str, int]:
        requested_project_ref = (
            f"work:project:{self.config.project_id}"
            if project_ref is None
            else str(project_ref)
        )
        response = await self.client.action(
            object_ref="work:worker:self",
            action="control.pull",
            payload={
                "project_ref": requested_project_ref,
                "lease_owner": self.config.relay_id,
                "lease_seconds": max(60, self.config.reconcile_ceiling_seconds * 3),
                "limit": 20,
                **({"control_ref": control_ref} if control_ref else {}),
            },
        )
        result = _object_result(response)
        lease_id = str(result.get("lease_id") or "")
        items = result.get("items") if isinstance(result.get("items"), list) else []
        # Materialize and assign controls create the local state every other
        # control needs. The control plane leases in creation order, but this
        # host must not depend on it: live, a ping handled before the
        # project's own materialize control in the same pull was refused as
        # "project not materialized". Creation order breaks ties.
        items = sorted(
            (item for item in items if isinstance(item, Mapping)),
            key=lambda item: (
                {"discard": 0, "materialize": 1, "assign": 2}.get(
                    str(item.get("kind") or ""), 3
                ),
                str(item.get("created_at") or ""),
            ),
        )
        counts = {
            "controls_materialized": 0,
            "controls_refused": 0,
            "controls_deferred": 0,
            "controls_discarded": 0,
            "discard_notices": 0,
            "journal_views_published": 0,
            "note_views_published": 0,
            "plan_commands_applied": 0,
            "plan_commands_refused": 0,
        }
        attendance_refresh_state: str | None = None
        for item in items:
            if not isinstance(item, Mapping):
                continue
            command_ref = str(item.get("ref") or item.get("command_ref") or "")
            kind = str(item.get("kind") or "")
            record_wake(getattr(self, "_trace", None), "control_received", str(item.get("recipient") or ""),
                        control_ref=command_ref, remote_created_at=item.get("created_at"))
            if not isinstance(item.get("payload"), Mapping):
                await self._refuse_malformed_control(
                    command_ref=command_ref,
                    kind=kind,
                    lease_id=lease_id,
                    error=DomainError(
                        "field_control_payload_invalid",
                        "A leased control payload must be a JSON object.",
                        details={
                            "field": "payload",
                            "value_type": type(item.get("payload")).__name__,
                        },
                    ),
                )
                counts["controls_refused"] += 1
                continue
            if kind == "discard":
                payload = (
                    dict(item.get("payload") or {})
                    if isinstance(item.get("payload"), Mapping)
                    else {}
                )
                if content_hash(payload) != str(item.get("payload_hash") or ""):
                    await self._refuse_malformed_control(
                        command_ref=command_ref,
                        kind=kind,
                        lease_id=lease_id,
                        error=DomainError(
                            "field_control_hash_invalid",
                            "The discard payload does not match its declared hash.",
                            status=409,
                            details={"field": "payload_hash"},
                        ),
                    )
                    counts["controls_refused"] += 1
                    continue
                discarded = self.field.discard_control_messages(
                    worker_name=self.config.worker_name,
                    discard_ref=command_ref,
                    sender_label=str(payload.get("sender_label") or "operator"),
                    reason=str(payload.get("reason") or ""),
                    targets=[
                        dict(value)
                        for value in payload.get("targets") or []
                        if isinstance(value, Mapping)
                    ],
                )
                notice = (
                    discarded.get("soft_notice")
                    if isinstance(discarded.get("soft_notice"), Mapping)
                    else {}
                )
                await self.client.action(
                    object_ref=command_ref,
                    action="control.discard_complete",
                    payload={
                        "lease_id": lease_id,
                        "lease_owner": self.config.relay_id,
                        "outcomes": list(discarded.get("outcomes") or []),
                        "notice_ref": str(notice.get("message_ref") or ""),
                    },
                )
                counts["controls_discarded"] += sum(
                    1
                    for value in discarded.get("outcomes") or []
                    if value.get("outcome")
                    in {"discarded_before_receipt", "already_discarded", "not_present"}
                )
                counts["discard_notices"] += 1 if notice else 0
                continue
            if kind in PLAN_HOST_CONTROL_KINDS:
                # Plan mutations and note reads now execute against PostgreSQL
                # at the operation boundary. A queued command can only be a
                # pre-cutover artifact; applying it to the local field would
                # recreate a second plan authority.
                payload = (
                    dict(item.get("payload") or {})
                    if isinstance(item.get("payload"), Mapping)
                    else {}
                )
                error_code = "work_plan_host_protocol_retired"
                error_message = (
                    "This pre-cutover plan-host command cannot run locally. "
                    "Retry the operation so PostgreSQL applies it directly."
                )
                if kind == NOTE_VIEW_KIND and payload.get("view_ref"):
                    try:
                        await self.client.action(
                            object_ref=str(payload.get("view_ref") or ""),
                            action="note.view.fail",
                            payload={
                                "error_code": error_code,
                                "error_summary": error_message,
                            },
                        )
                    except DomainError:
                        pass
                result_payload = {
                    "operation": kind,
                    "work_ref": str(item.get("work_ref") or ""),
                    "expected_revision": payload.get("expected_revision"),
                    "observed_revision": None,
                    "error": {
                        "code": error_code,
                        "message": error_message,
                        "details": {"retryable": True},
                    },
                }
                await self._settle_leased_control(
                    command_ref,
                    action="control.refuse",
                    kind=kind,
                    payload={
                        "lease_id": lease_id,
                        "lease_owner": self.config.relay_id,
                        "result_summary": f"Plan host refused: {error_code}",
                        "result": result_payload,
                    },
                )
                counts["plan_commands_refused"] += 1
                continue
            refusal = self._receiver_refusal(item)
            if refusal:
                await self._settle_leased_control(
                    command_ref,
                    action="control.refuse",
                    kind=kind,
                    sender=str(item.get("sender") or ""),
                    payload={
                        "lease_id": lease_id,
                        "lease_owner": self.config.relay_id,
                        "result_summary": f"Receiving host refused control: {refusal}",
                        "result": {"delivery_failure": self._receiver_policy_failure(item, refusal)},
                    },
                )
                counts["controls_refused"] += 1
                continue
            # W1083: a card link the owner started from the board is run here, never written to the inbox.
            try:
                link = card_link.notice(item)
                link_refusal = ""
            except DomainError as exc:
                link, link_refusal = None, exc.code
            link_handler = getattr(self, "_card_link_notice", None)
            if link is not None or link_refusal:
                if link is not None and link_handler is not None:
                    handled, summary, link_refusal = link_handler(self.config.worker_name, link)
                else:
                    handled, summary = False, "card link refused"
                    link_refusal = link_refusal or "work_relay_card_link_unavailable"
                settle_link: dict[str, Any] = {
                    "lease_id": lease_id,
                    "lease_owner": self.config.relay_id,
                    "result_summary": summary,
                }
                if handled:
                    settle_link["result_ref"] = ""
                else:
                    settle_link["result"] = {"card_link": {"refused": link_refusal}}
                await self._settle_leased_control(
                    command_ref,
                    action="control.acknowledge" if handled else "control.refuse",
                    kind=kind,
                    payload=settle_link,
                )
                continue
            # W1091: a machine settings request from the board is applied by this machine's relay, never written to
            # the inbox.
            try:
                settings_request = host_settings.notice(item)
                settings_refusal = ""
            except DomainError as exc:
                settings_request, settings_refusal = None, exc.code
            if settings_request is not None or settings_refusal:
                settings_handler = getattr(self, "_host_settings_notice", None)
                if settings_request is not None and settings_handler is not None:
                    handled, summary, settings_refusal = settings_handler(self.config.worker_name, settings_request)
                else:
                    handled, summary = False, "machine settings refused"
                    settings_refusal = settings_refusal or "work_relay_host_settings_unavailable"
                settle_settings: dict[str, Any] = {
                    "lease_id": lease_id,
                    "lease_owner": self.config.relay_id,
                    "result_summary": summary,
                }
                if handled:
                    settle_settings["result_ref"] = ""
                else:
                    settle_settings["result"] = {"host_settings": {"refused": settings_refusal}}
                await self._settle_leased_control(
                    command_ref,
                    action="control.acknowledge" if handled else "control.refuse",
                    kind=kind,
                    payload=settle_settings,
                )
                continue
            transcription_project = (
                relay_transcriber.notice_project(item, f"work:project:{self.config.project_id}")
                if self._transcription_notice is not None
                else ""
            )
            if transcription_project:
                # W1051: the machine's transcriber takes it; no inbox file, no wake.
                # Acknowledged: a claim follows. Refused: this machine cannot
                # transcribe now, and the board ends the dispatch at once.
                handled, summary, reason = self._transcription_notice(self.config.worker_name, transcription_project)
                settle: dict[str, Any] = {
                    "lease_id": lease_id,
                    "lease_owner": self.config.relay_id,
                    "result_summary": summary,
                }
                if handled:
                    settle["result_ref"] = ""
                else:
                    settle["result"] = {"transcriber": {"declined": reason}}
                await self._settle_leased_control(
                    command_ref,
                    action="control.acknowledge" if handled else "control.refuse",
                    kind=kind,
                    payload=settle,
                )
                continue
            if kind == FILE_EDIT_KIND:
                edit_ref, summary = await self._serve_file_edit(item)
                await self._settle_leased_control(
                    command_ref,
                    action="control.acknowledge",
                    kind=kind,
                    payload={
                        "lease_id": lease_id,
                        "lease_owner": self.config.relay_id,
                        "result_summary": summary,
                        "result_ref": edit_ref,
                    },
                )
                continue
            if kind == relay_core_view.CORE_VIEW_KIND:
                answered, summary, code = await self._serve_core_view(item)
                settle_core: dict[str, Any] = {
                    "lease_id": lease_id,
                    "lease_owner": self.config.relay_id,
                    "result_summary": summary,
                }
                if answered:
                    settle_core["result_ref"] = ""
                else:
                    settle_core["result"] = {"core_view": {"refused": code}}
                await self._settle_leased_control(
                    command_ref,
                    action="control.acknowledge" if answered else "control.refuse",
                    kind=kind,
                    payload=settle_core,
                )
                if not answered:
                    counts["controls_refused"] += 1
                continue
            if kind in {"journal.catalog", "journal.read", FILE_VIEW_KIND}:
                try:
                    view_ref = await (
                        self._serve_file_view(item) if kind == FILE_VIEW_KIND else self._serve_journal_view(item)
                    )
                except DomainError as exc:
                    payload = dict(item.get("payload") or {})
                    view_ref = str(payload.get("view_ref") or "")
                    if view_ref:
                        try:
                            await self.client.action(
                                object_ref=view_ref,
                                action="journal.view.fail",
                                payload={
                                    "error_code": exc.code,
                                    "error_summary": str(exc),
                                },
                            )
                        except DomainError:
                            pass
                    await self._settle_leased_control(
                        command_ref,
                        action="control.refuse",
                        kind=kind,
                        payload={
                            "lease_id": lease_id,
                            "lease_owner": self.config.relay_id,
                            "result_summary": f"Journal view refused: {exc.code}",
                        },
                    )
                    counts["controls_refused"] += 1
                    continue
                await self._settle_leased_control(
                    command_ref,
                    action="control.acknowledge",
                    kind=kind,
                    payload={
                        "lease_id": lease_id,
                        "lease_owner": self.config.relay_id,
                        "result_summary": "Journal view published for the requesting user.",
                        "result_ref": view_ref,
                    },
                )
                counts["journal_views_published"] += 1
                continue
            if kind == "session.resume":
                try:
                    view_ref = await self._serve_session_resume_view(item)
                except DomainError as exc:
                    payload = dict(item.get("payload") or {})
                    view_ref = str(payload.get("view_ref") or "")
                    if view_ref:
                        try:
                            await self.client.action(
                                object_ref=view_ref,
                                action="session.resume.fail",
                                payload={
                                    "error_code": exc.code,
                                    "error_summary": str(exc),
                                },
                            )
                        except DomainError:
                            pass
                    await self._settle_leased_control(
                        command_ref,
                        action="control.refuse",
                        kind=kind,
                        payload={
                            "lease_id": lease_id,
                            "lease_owner": self.config.relay_id,
                            "result_summary": f"Session resume view refused: {exc.code}",
                        },
                    )
                    counts["controls_refused"] += 1
                    continue
                await self._settle_leased_control(
                    command_ref,
                    action="control.acknowledge",
                    kind=kind,
                    payload={
                        "lease_id": lease_id,
                        "lease_owner": self.config.relay_id,
                        "result_summary": "Resume command prepared for the requesting user.",
                        "result_ref": view_ref,
                    },
                )
                counts["session_resume_views_published"] = 1
                continue
            try:
                await self._fetch_attachments(item)
                receipt = await run_off_loop(
                    self._materialize_control_traced, item, executor=self._store_thread()
                )
                self._attendance_cache.get("not_linked_deferrals", {}).pop(command_ref, None)
            except DomainError as exc:
                if exc.code == "field_project_not_materialized":
                    # Not a refusal: the project's materialize control has not
                    # reached this host yet. The lease is left to expire so the
                    # control plane offers the control again next cycle, after
                    # the project exists locally. Refusing here was terminal.
                    logger.warning(
                        "Problem Board control deferred until the project is "
                        "materialized locally project=%s control=%s kind=%s",
                        requested_project_ref or "direct",
                        command_ref,
                        kind,
                    )
                    counts["controls_deferred"] += 1
                    continue
                if exc.code == "field_worker_not_linked":
                    should_defer = self._defer_until_attendance_read(command_ref)
                    if should_defer:
                        if attendance_refresh_state is None:
                            attendance_refresh_state = (
                                await self._read_attendance_for_deferred_control()
                            )
                        if attendance_refresh_state == "limbo":
                            logger.warning(
                                "Problem Board stopped the leased control batch because "
                                "the worker entered limbo worker=%s",
                                self.config.worker_name,
                            )
                            counts["controls_deferred"] += 1
                            break
                        if attendance_refresh_state == "refreshed":
                            # Every item was leased before this one batch read,
                            # so the same authoritative snapshot resolves every
                            # cached not-linked result in the pull.
                            self._attendance_cache.get(
                                "not_linked_deferrals", {}
                            ).pop(command_ref, None)
                            should_defer = False
                    if not should_defer:
                        # The board lists the control's project when the local
                        # host record is what lags. Synchronize that attendance
                        # and deliver the already-leased control.
                        receipt = await run_off_loop(
                            self._materialize_after_board_read,
                            item,
                            self._board_project_refs(),
                            executor=self._store_thread(),
                        )
                        if receipt is not None:
                            await self._settle_leased_control(
                                command_ref,
                                action="control.acknowledge",
                                kind=kind,
                                payload={
                                    "lease_id": lease_id,
                                    "lease_owner": self.config.relay_id,
                                    "result_summary": str(
                                        receipt.get("delivery_status")
                                        or "materialized"
                                    ),
                                    "result_ref": str(
                                        receipt.get("message_ref") or ""
                                    ),
                                },
                            )
                            counts["controls_materialized"] += 1
                            continue
                    if should_defer:
                        # No authoritative board snapshot arrived. The one
                        # batch read already logged why; keep this lease
                        # eligible for a later cycle and continue with peers.
                        logger.debug(
                            "Problem Board control remains deferred after attendance "
                            "read control=%s kind=%s worker=%s",
                            command_ref,
                            kind,
                            self.config.worker_name,
                        )
                        counts["controls_deferred"] += 1
                        continue
                await self._refuse_malformed_control(
                    command_ref=command_ref,
                    kind=kind,
                    lease_id=lease_id,
                    error=exc,
                )
                counts["controls_refused"] += 1
                continue
            await self._settle_leased_control(
                command_ref,
                action="control.acknowledge",
                kind=kind,
                payload={
                    "lease_id": lease_id,
                    "lease_owner": self.config.relay_id,
                    "result_summary": str(receipt.get("delivery_status") or "materialized"),
                    "result_ref": str(receipt.get("message_ref") or ""),
                },
            )
            counts["controls_materialized"] += 1
        return counts

    async def _upload_attachments(self, files: Sequence[Mapping[str, Any]], client: Any = None,
                                  project_ref: str = "") -> list[str]:
        """Each outbound file goes into a slot the control plane mints; the mail names the staged refs.

        ``client`` is the Card the mail itself goes out with (W1083): a slot staged under one Card is used by
        the send under the same Card. ``project_ref`` is the mail's project (W1128): the slot is asked in that
        project, the operation's declared object, so the board holds a further project's Card to it; a mail that
        names no project asks for the worker itself.
        """
        client = client or self.client
        slot_object = project_ref if str(project_ref or "").startswith(PROJECT_REF_PREFIX) else "work:worker:self"
        refs: list[str] = []
        for item in files:
            path = Path(str(item.get("path") or ""))
            filename = str(item.get("filename") or path.name)

            def read_snapshot() -> bytes:
                try:
                    with path.open("rb") as stream:
                        data = stream.read(MAX_MAIL_ATTACHMENT_BYTES + 1)
                except OSError as exc:
                    raise DomainError("field_attachment_missing", "The queued attachment snapshot is not readable.") from exc
                validate_mail_attachment(data, filename=filename, mime=str(item.get("mime") or ""))
                if ((item.get("size") is not None and int(item["size"]) != len(data))
                        or (item.get("sha256") and hashlib.sha256(data).hexdigest() != item["sha256"])):
                    raise DomainError("field_attachment_integrity_mismatch", "The queued attachment snapshot changed before upload.", status=409)
                return data

            # The existing tracked channel executor keeps a slow file read
            # off the shared socket loop and drains it on cancellation.
            data = await run_off_loop(read_snapshot, executor=self._store_executor)
            slot = _object_result(
                await client.action(
                    object_ref=slot_object,
                    action="attachment.request_upload",
                    payload={"filename": filename},
                )
            )
            await self.uploader(
                str(slot.get("upload_url") or ""),
                data,
                str(item.get("mime") or "application/octet-stream"),
            )
            refs.append(str(slot.get("staged_ref") or ""))
        return refs

    async def _fetch_attachments(self, item: Mapping[str, Any]) -> None:
        """Inbound files named by signed links land in this field before the envelope is written."""
        payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
        descriptors = payload.get("attachments") if isinstance(payload.get("attachments"), list) else []
        if not descriptors:
            return
        command_id = parse_ref(str(item.get("ref") or item.get("command_ref") or "")).object_id
        project_ref = str(item.get("project_ref") or "")
        project_id = parse_ref(project_ref).object_id if project_ref else ""
        recipient = str(item.get("recipient") or self.config.worker_name).lower()
        folder = self.field._mail_root(project_id, recipient) / "attachments" / command_id
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        # The payload is hashed by the control plane; the local paths sit
        # beside it so the envelope's hash check still passes.
        normalized_descriptors = normalize_attachment_manifest(
            descriptors,
            require_local_path=False,
        )
        local_paths: dict[str, str] = {}
        local_files: dict[str, dict[str, Any]] = {}
        for descriptor, normalized in zip(
            descriptors,
            normalized_descriptors,
            strict=True,
        ):
            url = str(descriptor.get("download_url") or "")
            filename = str(normalized["filename"])
            file_ref = str(normalized["file_ref"])
            if not url:
                raise DomainError(
                    "field_control_attachment_url_missing",
                    "Every control attachment must carry a signed download URL.",
                    details={"file_ref": file_ref, "filename": filename},
                )
            data = await self.downloader(url)
            declared_size = int(normalized["size"])
            if declared_size != len(data):
                raise DomainError(
                    "field_control_attachment_size_mismatch",
                    "The downloaded attachment size does not match its descriptor.",
                    status=409,
                    details={
                        "file_ref": file_ref,
                        "declared_size": declared_size,
                        "downloaded_size": len(data),
                    },
                )
            # W363: the board records a checksum at receipt; bytes that do not
            # match it are refused before they land, never silently accepted.
            expected_sha256 = str(normalized.get("sha256") or "")
            actual_sha256 = hashlib.sha256(data).hexdigest()
            if expected_sha256 and expected_sha256 != actual_sha256:
                raise DomainError(
                    "field_control_attachment_digest_mismatch",
                    "The downloaded attachment does not match the checksum recorded at receipt.",
                    status=409,
                    details={
                        "file_ref": file_ref,
                        "expected_sha256": expected_sha256,
                        "actual_sha256": actual_sha256,
                    },
                )
            attachment_id = hashlib.sha256(file_ref.encode("utf-8")).hexdigest()[:16]
            target = folder / attachment_id / filename
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.write_bytes(data)
            local_paths[file_ref] = str(target)
            local_files[file_ref] = {
                "local_path": str(target),
                "size": len(data),
                "sha256": actual_sha256,
            }
        if local_paths and isinstance(item, dict):
            item["attachment_local_paths"] = local_paths
            item["attachment_local_files"] = local_files

    # --- W1068: PM Center console reads ------------------------------------------------------------------------

    def _core_view_per_project(self, project_ref: str) -> bool:
        """Whether ``project_ref``'s clones are in ``<workspace>/<project id>/`` (``uses_project_folder``, W1060)."""

        from .host_config import WORKSPACE_LAYOUT_PER_PROJECT

        return (
            str(getattr(self.config, "workspace_layout", "") or "") == WORKSPACE_LAYOUT_PER_PROJECT
            or str(project_ref or "") in getattr(self, "project_profiles", {})
        )

    def _serves_core_view(self) -> bool:
        """The ``core-view`` capability: PM Center installed here and one attended project's PM Center readable here."""

        if not relay_core_view.package_available():
            return False
        return relay_core_view.serves_some_core(
            self.field, self.config.worker_name, workspace=str(getattr(self.config, "workspace", "") or ""),
            alias=self.config.worker_alias, per_project=self._core_view_per_project,
        )

    def _core_view_state_root(self) -> Path:
        """Snapshots and per-read configurations, beside the host's field, outside agent workspaces."""

        return Path(self.field.root).parent / "core-view"

    async def _core_view_input(self, control: Mapping[str, Any]) -> Any:
        """This request's input, taken once from the live-channel store, or None when the tool takes none.

        W1068, the board's custody decision B: the control carries only ``{request_id, tool, input_bytes}``; the
        input itself was pushed just before it (``_on_core_view_input``). A late push is waited for briefly; a
        missing, expired or mismatched one fails ``core_view_input_unavailable``.
        """

        payload = control.get("payload") if isinstance(control.get("payload"), Mapping) else {}
        project_ref = str(control.get("project_ref") or f"work:project:{self.config.project_id}")
        request_id = str(payload.get("request_id") or "")
        tool = str(payload.get("tool") or "")[:64]
        if tool in relay_core_view.EMPTY_TOOLS or not int(payload.get("input_bytes") or 0):
            relay_core_view.INPUT_STORE.drop(project_ref, request_id)
            return None
        return await relay_core_view.INPUT_STORE.take(project_ref, request_id, tool)

    async def _core_view_send(self, project_ref: str, action: str, payload: Mapping[str, Any]) -> None:
        """W1068: the only way a console read's answer or failure leaves this relay: the direct HTTPS MCP call.

        The Data Bus ingress keeps a command in a retained Redis stream, so it is never used here; without a direct
        route nothing is sent and the read's own timeout tells the page (codex-app's custody review).
        """

        direct = getattr(self, "core_view_direct", None)
        if direct is None:
            relay_core_view.LOGGER.warning(
                "Problem Board core view outcome=refused code=core_view_direct_unavailable step=answer project=%s "
                "request=%s", project_ref, str(payload.get("request_id") or ""))
            raise DomainError("core_view_direct_unavailable",
                              "This machine has no direct route to the board for console answers.", status=503)
        await direct(project_ref, action, payload)

    async def _core_view_answer(self, project_ref: str, request_id: str, answer: Mapping[str, Any],
                                source_commit: str) -> None:
        """Hand the viewer's MCP result back, unchanged (the one place an answer leaves this relay)."""

        await self._core_view_send(project_ref, relay_core_view.PUBLISH_ACTION,
                                   {"request_id": request_id, "answer": dict(answer), "source_commit": source_commit})

    async def _core_view_fail(self, project_ref: str, request_id: str, code: str, reason: str) -> None:
        """Hand a failure back: a lower-case code and a safe reason (the one place a failure leaves this relay)."""

        await self._core_view_send(project_ref, relay_core_view.FAIL_ACTION,
                                   {"request_id": request_id, "code": code,
                                    "reason": reason[: relay_core_view.REASON_MAX]})

    async def _core_view_source(self, project_ref: str) -> "relay_core_view.CoreSource":
        """What the viewer reads for this project: its Core at the default branch's newest commit, or built-ins."""

        project_id = self.config.project_id
        location = await asyncio.to_thread(
            relay_core_view.core_location, self.field, project_id,
            workspace=str(getattr(self.config, "workspace", "") or ""), alias=self.config.worker_alias,
            per_project=self._core_view_per_project(project_ref),
        )
        state = str(location.get("knowledge_state") or "")
        if state in {"unset", "unknown"}:
            # The operator: "Show the package's built-in content until a project's own Core is adopted".
            return relay_core_view.builtin_source(Path(relay_core_view.package_paths()["package_root"]),
                                                  snapshot_root=self._core_view_state_root() / "not-set-up")
        if state != "present":
            raise relay_core_view.CoreViewError(
                "core_view_core_unavailable",
                f"This machine cannot read the project's PM Center (its location here is {state}); run "
                "pb worker knowledge-projects on this machine to see why.",
                step="location",
            )
        local = Path(str(location.get("knowledge_local_path") or ""))
        if location.get("knowledge_kind") != "git":
            # A host: folder has no commit; it is read in place.
            return relay_core_view.CoreSource(
                project_root=local, source_commit="", builtin=False,
                config_base=await asyncio.to_thread(relay_core_view.project_config, local),
            )
        alias = str(location.get("knowledge_alias") or "")
        clone = local
        for _ in PurePosixPath(str(location.get("knowledge_path") or "")).parts:
            clone = clone.parent
        # Review of #1051: one read of the card's repositories gives both the repository the fetch is bound to and
        # the one the GitHub key is issued for, so the two can never differ.
        listed = await asyncio.to_thread(
            lambda: next((str(row.get("url") or "") for row in
                          (self.field.read_project_repositories(project_id).get("repositories") or [])
                          if str(row.get("alias") or "") == alias), ""))
        repository = github_repository(listed)
        if relay_core_view.pins_supported():
            # PM Center 0.2.2: the viewer reads the fetched commit itself; the relay extracts nothing.
            return await relay_core_view.git_pin(
                clone=clone, core_path=str(location.get("knowledge_path") or ""),
                state_root=self._core_view_state_root(), project_id=project_id, label=alias,
                token=self._core_view_token(project_ref, repository), expected_repository=repository,
            )
        root, commit = await relay_core_view.git_snapshot(
            clone=clone, core_path=str(location.get("knowledge_path") or ""),
            state_root=self._core_view_state_root(), project_id=project_id,
            token=self._core_view_token(project_ref, repository), expected_repository=repository,
        )
        return relay_core_view.CoreSource(
            project_root=root, source_commit=commit, builtin=False,
            config_base=await asyncio.to_thread(relay_core_view.project_config, root),
        )

    def _schedule_context_check(self) -> None:
        """W1190 C: at most every ``CONTEXT_CHECK_SECONDS``, look for a newer commit of this agent's data place.

        Runs beside the cycle, never in it: a slow fetch never delays a heartbeat, and only one runs at a time.
        """

        key = (str(self.config.worker_name), str(self.config.project_id))
        now = time.monotonic()
        last = _CONTEXT_CHECKED_AT.get(key)
        running = _CONTEXT_TASKS.get(key)
        if (running is not None and not running.done()) or (
                last is not None and now - last < relay_core_view.CONTEXT_CHECK_SECONDS):
            return
        _CONTEXT_CHECKED_AT[key] = now     # every outcome waits the full interval, a quiet one included
        _CONTEXT_TASKS[key] = asyncio.create_task(self._context_check())

    async def _context_check(self) -> str:
        """Fetch the data place's newest commit and note it beside the agent's context views (W1190 C).

        The agent's next ``pb worker receive`` then says its instructions and skills are behind, and
        ``pb worker context`` brings them, links included. Returns the outcome; each change of outcome is logged once.
        """

        project_ref = f"work:project:{self.config.project_id}"
        project_id = self.config.project_id
        outcome = "noted"
        try:
            per_project = self._core_view_per_project(project_ref)
            workspace = str(getattr(self.config, "workspace", "") or "")
            location = await asyncio.to_thread(
                relay_core_view.core_location, self.field, project_id, workspace=workspace,
                alias=self.config.worker_alias, per_project=per_project)
            if location.get("knowledge_state") != "present" or location.get("knowledge_kind") != "git":
                outcome = "no_git_core"
            else:
                alias = str(location.get("knowledge_alias") or "")
                core_path = str(location.get("knowledge_path") or "")
                clone = Path(str(location.get("knowledge_local_path") or ""))
                for _ in PurePosixPath(core_path).parts:
                    clone = clone.parent
                listed = await asyncio.to_thread(
                    lambda: next((str(row.get("url") or "") for row in
                                  (self.field.read_project_repositories(project_id).get("repositories") or [])
                                  if str(row.get("alias") or "") == alias), ""))
                repository = github_repository(listed)
                commit, _branch = await relay_core_view._fetch_newest_for_reads(
                    clone=clone, core_path=core_path, state_root=self._core_view_state_root(),
                    project_id=project_id, token=self._core_view_token(project_ref, repository),
                    expected_repository=repository)
                folder = Path(relay_core_view.project_folder(workspace, project_ref, per_project=per_project))
                noted = await asyncio.to_thread(relay_core_view.note_newest, folder / ".pb", project_id, commit)
                outcome = "noted" if noted else "no_context_yet"
        except relay_core_view.CoreViewError as exc:
            outcome = exc.code
        except Exception as exc:  # noqa: BLE001 - a background check never fails the relay; its type is logged
            outcome = f"context_check_failed:{type(exc).__name__}"
        key = (str(self.config.worker_name), str(project_id))
        if outcome != _CONTEXT_OUTCOME.get(key):
            _CONTEXT_OUTCOME[key] = outcome
            log = logger.info if outcome in {"noted", "no_git_core", "no_context_yet"} else logger.warning
            log("Problem Board context check worker=%s project=%s outcome=%s", self.config.worker_name,
                project_id, outcome)
        return outcome

    def _core_view_token(self, project_ref: str, repository: str) -> Callable[[], Awaitable[str]] | None:
        """The Card's GitHub key for ``repository`` (W416), or None for a repository that is not on GitHub."""

        issuer = getattr(self.client, "github_key", None)
        if not repository or issuer is None:
            return None

        async def token() -> str:
            try:
                issued = await issuer(project_ref, repository)
            except Exception as exc:  # noqa: BLE001 - the refusal is named, never the token
                raise relay_core_view.CoreViewError(
                    "core_view_github_key_refused",
                    "Connection Hub gave this machine no GitHub key for the Core's repository: "
                    f"{getattr(exc, 'code', '') or type(exc).__name__}.",
                    step="snapshot",
                ) from exc
            return str(getattr(issued, "token", "") or "")

        return token

    async def _serve_core_view(self, control: Mapping[str, Any]) -> tuple[bool, str, str]:
        """Answer one console read: (answered, summary, code). Every outcome is logged once and told to the board."""

        started = time.monotonic()
        payload = control.get("payload") if isinstance(control.get("payload"), Mapping) else {}
        project_ref = f"work:project:{self.config.project_id}"
        request_id = str(payload.get("request_id") or "")
        tool = str(payload.get("tool") or "")[:64]
        commit = ""
        step = "request"
        # Where a read's time goes (operator, 4 Dec 2026: a warm read took 4-7 s): each step's milliseconds and the
        # control's age when picked up, on the one outcome line.
        timing: dict[str, Any] = {"steps": {}, "age_ms": relay_core_view.control_age_ms(control.get("created_at")),
                                  "worker": self.config.worker_name, "mark": started}
        self._core_view_timing = timing

        def lap(name: str) -> None:
            now = time.monotonic()
            timing["steps"][name] = int((now - timing["mark"]) * 1000)
            timing["mark"] = now

        try:
            if str(control.get("project_ref") or "") != project_ref:
                raise relay_core_view.CoreViewError(
                    "core_view_project_mismatch", "The console read names another project than this channel's.",
                    step="request")
            request = relay_core_view.parse_request(payload)
            step = "input"
            request = relay_core_view.with_input(request, await self._core_view_input(control))
            lap("input")
            step = "package"
            paths = relay_core_view.package_paths()
            step = "location"
            source = await self._core_view_source(project_ref)
            commit = source.source_commit
            lap("location")
            step = "viewer"
            answer = await relay_core_view.answer_read(request, source, paths, state_root=self._core_view_state_root())
            size = relay_core_view.answer_bytes(answer)
            lap("viewer")
            step = "publish"
            await self._core_view_answer(project_ref, request.request_id, answer, commit)
            lap("publish")
        except relay_core_view.CoreViewError as exc:
            return await self._core_view_failed(project_ref, request_id, tool, exc.code, exc.reason, exc.step,
                                                commit, started)
        except DomainError as exc:
            if step != "publish":
                # A local refusal (a project folder, a store read): told to the board like any other failure.
                return await self._core_view_failed(
                    project_ref, request_id, tool, exc.code if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", exc.code or "")
                    else "core_view_relay_error", "This machine could not prepare the read.", step, commit, started)
            # The board refused the publish (expired, already answered, too large): logged, nothing more to tell it.
            lap(step)
            relay_core_view.log_outcome("refused", exc.code, step, project=project_ref, tool=tool, request=request_id,
                                        commit=commit, elapsed_ms=int((time.monotonic() - started) * 1000),
                                        **self._core_view_timing_fields())
            return False, f"PM Center view refused by the board: {exc.code}", exc.code
        except Exception as exc:  # noqa: BLE001 - every outcome is told and logged, never a silent branch
            # Review of #1051: fixed safe metadata only, never a traceback (it can carry input or answer text).
            logger.warning("Problem Board core view unexpected failure code=core_view_relay_error step=%s request=%s "
                           "error_type=%s", step, request_id, type(exc).__name__)
            return await self._core_view_failed(
                project_ref, request_id, tool, "core_view_relay_error",
                f"This machine's relay failed while answering ({type(exc).__name__}).", step, commit, started)
        relay_core_view.log_outcome("answered", "", "publish", project=project_ref, tool=tool, request=request_id,
                                    commit=commit, answer_size=size,
                                    elapsed_ms=int((time.monotonic() - started) * 1000),
                                    **self._core_view_timing_fields())
        return True, "PM Center view answered.", ""

    async def _core_view_failed(self, project_ref: str, request_id: str, tool: str, code: str, reason: str,
                                step: str, commit: str, started: float) -> tuple[bool, str, str]:
        told = "told"
        if request_id:
            try:
                await self._core_view_fail(project_ref, request_id, code, reason)
            except DomainError as exc:
                told = f"not_told:{exc.code}"
        else:
            told = "not_told:no_request_id"
        relay_core_view.log_outcome(f"failed:{told}", code, step, project=project_ref, tool=tool, request=request_id,
                                    commit=commit, elapsed_ms=int((time.monotonic() - started) * 1000),
                                    **self._core_view_timing_fields())
        return False, f"PM Center view failed: {code}", code

    def _core_view_timing_fields(self) -> dict[str, Any]:
        """The serving worker, each step's milliseconds and the control's age, for the read being logged."""

        timing = getattr(self, "_core_view_timing", None) or {}
        return {"worker": str(timing.get("worker") or self.config.worker_name),
                "steps": dict(timing.get("steps") or {}), "age_ms": timing.get("age_ms")}

    async def _serve_journal_view(self, control: Mapping[str, Any]) -> str:
        if self.journal_workspace is None:
            raise DomainError(
                "work_journal_workspace_disabled",
                "This relay has no LOCAL journal workspace mapping.",
            )
        gap = self._journal_mapping_gap
        if gap is not None:
            raise DomainError(
                str(gap["error_code"]),
                str(gap["error_summary"]),
                details={
                    "repository": gap["repository"],
                    "journal_home_ref": gap["journal_home_ref"],
                    "mapped_repositories": list(gap["mapped_repositories"]),
                },
            )
        payload = dict(control.get("payload") or {})
        if content_hash(payload) != str(control.get("payload_hash") or ""):
            raise DomainError(
                "field_control_hash_invalid",
                "The journal-view control payload does not match its declared hash.",
                status=409,
            )
        project_ref = str(control.get("project_ref") or "")
        if project_ref != f"work:project:{self.config.project_id}":
            raise DomainError(
                "work_journal_view_project_mismatch",
                "The journal-view request targets another configured project.",
                status=409,
            )
        view_ref = str(payload.get("view_ref") or "")
        if parse_ref(view_ref).kind != "journal_view":
            raise DomainError(
                "work_journal_view_ref_invalid",
                "Expected a Project Board journal-view reference.",
            )
        mode = str(payload.get("mode") or "")
        kind = str(control.get("kind") or "")
        if (mode, kind) not in {("catalog", "journal.catalog"), ("document", "journal.read")}:
            raise DomainError(
                "work_journal_view_mode_mismatch",
                "The journal-view mode does not match its control kind.",
                status=409,
            )
        action_payload = await self._journal_refresh_worker.run_view(
            self.journal_workspace,
            lambda workspace: ProblemBoardHostRelayAdapter._journal_view_payload(
                workspace, payload, project_ref, mode, kind,
            ),
        )
        await self.client.action(
            object_ref=view_ref,
            action="journal.view.publish",
            payload=action_payload,
        )
        return view_ref

    @staticmethod
    def _journal_snapshot_status(
        workspace: JournalWorkspace, page: Mapping[str, Any], stamp: Mapping[str, Any],
    ) -> dict[str, Any]:
        """A bounded remote projection; local diagnostics and paths never travel."""
        try:
            index = workspace.index_status()
        except (DomainError, OSError):
            index = {"state": "unavailable", "freshness": "unverified", "issue_count": 1}
        states = {"ready", "ready_with_issues", "partial", "stale", "not_built", "unavailable"}
        state = str(index.get("state") or "unknown")
        state = state if state in states else "unknown"
        clone = stamp.get("journal_clone")
        clone = clone if isinstance(clone, Mapping) else {}
        clone_state = str(clone.get("state") or "unknown")
        if clone_state not in {"current", "ahead", "behind", "diverged", "no_upstream", "missing"}:
            clone_state = "unknown"

        def count(value: Any) -> int:
            try:
                return max(0, min(int(value or 0), 1_000_000))
            except (ValueError, TypeError, OverflowError):
                return 0

        issues = max(count(index.get("issue_count")), len(page.get("index_issues") or []))
        excluded = max(count(index.get("excluded_count")), len(page.get("index_exclusions") or []))
        recorded_at = str(index.get("recorded_at") or "")
        try:
            parsed = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None or len(recorded_at) > 40:
                recorded_at = ""
        except ValueError:
            recorded_at = ""
        compared = str(clone.get("compared_commit") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", compared):
            compared = ""
        return {
            "schema": "problem-board.journal-snapshot-status.v1",
            "index_state": state,
            "local_freshness": "current_local_source"
            if index.get("freshness") == "current_local_source" else "unverified",
            "indexed_at": recorded_at, "indexed_entries": count(index.get("indexed_entries")),
            "issue_count": min(issues, 1_000_000), "excluded_count": min(excluded, 1_000_000),
            "issue_codes": (["compatibility_warning" if state == "ready_with_issues" else "index_issue"]
                            if issues else []),
            "exclusion_codes": ["excluded_entry"] if excluded else [],
            "clone_state": clone_state, "compared_commit": compared,
            "behind": count(clone.get("behind")),
            "origin_freshness": "last_fetched_ref_only" if compared else "unverified",
        }

    @staticmethod
    def _journal_view_payload(
        workspace: JournalWorkspace, payload: Mapping[str, Any],
        project_ref: str, mode: str, kind: str,
    ) -> dict[str, Any]:
        before = workspace.clone_stamp(project_ref)
        if mode == "catalog" and kind == "journal.catalog":
            page = workspace.view_catalog_page(
                project_ref=project_ref,
                query=str(payload.get("query") or ""),
                cursor=str(payload.get("cursor") or ""),
                limit=max(1, min(int(payload.get("limit") or 100), 100)),
                worker_name=str(payload.get("author") or ""),
                date_from=str(payload.get("date_from") or ""),
                date_to=str(payload.get("date_to") or ""),
                statuses=[str(value) for value in payload.get("statuses") or []],
                weights=(payload.get("weights") if isinstance(payload.get("weights"), Mapping) else None),
            )
            entries = page["entries"]
            next_cursor = str(page.get("next_cursor") or "")
            stamp = workspace.clone_stamp(project_ref)
            snapshot_status = ProblemBoardHostRelayAdapter._journal_snapshot_status(workspace, page, stamp)
            source_commit = str(stamp.get("journal_home_commit") or "")
            hashed = {"entries": entries, "next_cursor": next_cursor,
                      "source_commit": source_commit, "snapshot_status": snapshot_status}
            action_payload: dict[str, Any] = {
                "entries": entries,
                "title": "",
                "content": "",
                "content_hash": content_hash(hashed),
                "next_cursor": next_cursor,
                "source_commit": source_commit,
                "snapshot_status": snapshot_status,
            }
        elif mode == "document" and kind == "journal.read":
            result = workspace.read_for_project(
                project_ref=project_ref,
                repository_journal_ref=str(payload.get("repository_journal_ref") or ""),
            )
            metadata = (
                result.get("metadata")
                if isinstance(result.get("metadata"), Mapping)
                else {}
            )
            stamp = workspace.clone_stamp(project_ref)
            action_payload = {
                "entries": [],
                "title": str(metadata.get("title") or "Journal entry"),
                "content": str(result.get("content") or ""),
                "content_hash": str(result.get("content_hash") or ""),
                "repository_journal_ref": str(result["repository_journal_ref"]),
                "next_cursor": "",
                "source_commit": str(stamp.get("journal_home_commit") or ""),
                "snapshot_status": ProblemBoardHostRelayAdapter._journal_snapshot_status(workspace, {}, stamp),
            }
        else:
            raise DomainError(
                "work_journal_view_mode_mismatch",
                "The journal-view mode does not match its control kind.",
                status=409,
            )
        if before.get("journal_home_commit") != stamp.get("journal_home_commit"):
            raise DomainError("journal_source_changed", "The local journal checkout changed during this view; retry.", status=409)
        return action_payload

    async def _serve_file_edit(self, control: Mapping[str, Any]) -> tuple[str, str]:
        """Apply a project-file edit made on the card, in this coordinator's clone (W370).

        The board sends it only to the project's coordinator, for a person
        allowed to edit, with the branch and the repository's file_edits
        policy already resolved. The result always goes back to the edit; a
        request that cannot be applied is a ``refused`` result, never a silent
        drop.
        """

        payload = dict(control.get("payload") or {})
        edit_ref = str(payload.get("edit_ref") or "")
        requested = payload.get("requested_by") if isinstance(payload.get("requested_by"), Mapping) else {}

        async def publish(result: Mapping[str, Any]) -> tuple[str, str]:
            outcome = str(result.get("outcome") or "refused")
            reason = str(result.get("reason") or "")
            # The board's result shape (claude-app, 2026-09-27): the compare link
            # rides in pr_url for a pushed branch.
            body = {
                "edit_ref": edit_ref,
                "outcome": outcome,
                "commit": str(result.get("commit") or ""),
                "pr_url": str(result.get("pr_url") or result.get("compare_url") or ""),
                "reason": reason,
                "reason_code": str(result.get("reason_code") or ""),
            }
            if edit_ref:
                try:
                    await self.client.action(object_ref=edit_ref, action="project.file.edit.result", payload=body)
                except DomainError as exc:
                    if outcome != "refused":
                        # Something was written and the board will not say so:
                        # the coordinator hears it on its next receive.
                        self.field.add_file_edit_notice(
                            self.config.worker_name,
                            self.config.project_id,
                            {
                                "edit_id": hashlib.sha256(edit_ref.encode("utf-8")).hexdigest()[:12],
                                "edit_ref": edit_ref,
                                "path": f"{payload.get('alias') or ''}:{payload.get('path') or ''}",
                                "requested_by": str(requested.get("label") or requested.get("subject") or "a person"),
                                **body,
                                "not_accepted": exc.code,
                            },
                        )
                    return edit_ref, f"File edit {outcome}; the result was not accepted: {exc.code}"
            return edit_ref, f"File edit {outcome}" + (f": {reason}" if reason else "")

        def refused(code: str, reason: str) -> dict[str, str]:
            return {"outcome": "refused", "reason_code": code, "reason": reason}

        if content_hash(payload) != str(control.get("payload_hash") or ""):
            return await publish(refused("field_control_hash_invalid", "the edit request does not match its hash"))
        if str(control.get("project_ref") or "") != f"work:project:{self.config.project_id}":
            return await publish(refused("project_mismatch", "the edit targets another project"))
        alias = str(payload.get("alias") or "")
        path = str(payload.get("path") or "")
        content = payload.get("content")
        if not isinstance(content, str):
            return await publish(refused("edit_invalid", "the edit carries no content"))
        if hashlib.sha256(content.encode("utf-8")).hexdigest() != str(payload.get("content_sha256") or ""):
            return await publish(refused("edit_invalid", "the content does not match its sha256"))
        listed = self.field.read_project_files(self.config.project_id)
        if not any(
            str(row.get("alias") or "") == alias and str(row.get("path") or "") == path
            for row in listed.get("files") or []
        ):
            return await publish(refused("file_not_listed", "this file is not on the project's list"))
        repositories = self.field.read_project_repositories(self.config.project_id)
        url = next(
            (str(row.get("url") or "") for row in repositories.get("repositories") or [] if row.get("alias") == alias),
            "",
        )
        # W371: the coordinator's owner's GitHub key, when Connection Hub gives
        # it for this repository. W1098: without it a GitHub repository's edit
        # is refused (needs_github_grant); nothing goes through a deploy key or
        # the machine's gh.
        github_token = None
        key_code = ""
        issuer = getattr(self.client, "github_key", None)
        repository = github_repository(url)
        if issuer is not None and repository:
            try:
                github_token = await issuer(f"work:project:{self.config.project_id}", repository)
            except Exception as exc:  # noqa: BLE001 - a refused key refuses the edit, with its code
                key_code = str(getattr(exc, "code", "") or type(exc).__name__)
                logger.info(
                    "[relay.file_edit] owner's GitHub key refused step=file_edit project=%s repository=%s code=%s",
                    f"work:project:{self.config.project_id}",
                    repository,
                    key_code,
                )
        result = await asyncio.to_thread(
            apply_file_edit,
            workspace=self.config.workspace,
            alias=alias,
            path=path,
            url=url,
            branch=str(payload.get("branch") or ""),
            base_commit=str(payload.get("base_commit") or ""),
            content=content,
            author_name=self.config.worker_alias,
            author_email=str(repositories.get("commit_identity_email") or ""),
            requested_by=str(requested.get("label") or requested.get("subject") or "a person"),
            edit_id=hashlib.sha256(edit_ref.encode("utf-8")).hexdigest()[:12],
            policy=str(payload.get("file_edits") or ""),
            github_token=github_token,
            project_ref=f"work:project:{self.config.project_id}",
            key_code=key_code,
        )
        return await publish(result)

    def _project_file_source(self) -> ProjectFileSource:
        """W794: this machine's per-project copies of the listed files, beside the host's field, outside agent workspaces."""

        source = getattr(self, "_file_source", None)
        if source is None:
            source = self._file_source = ProjectFileSource(Path(self.field.root).parent / "project-files")
        return source

    async def _serve_file_view(self, control: Mapping[str, Any]) -> str:
        """Publish one listed project file from this agent's clone, stamped with its commit (W370).

        Only a path the project's files list names is read, from the clean
        clone at ``<workspace>/<alias>``; the board stores nothing and the
        view expires like a journal view.
        """

        payload = dict(control.get("payload") or {})
        if content_hash(payload) != str(control.get("payload_hash") or ""):
            raise DomainError(
                "field_control_hash_invalid",
                "The file-view control payload does not match its declared hash.",
                status=409,
            )
        project_ref = str(control.get("project_ref") or "")
        if project_ref != f"work:project:{self.config.project_id}":
            raise DomainError(
                "work_journal_view_project_mismatch",
                "The file-view request targets another configured project.",
                status=409,
            )
        view_ref = str(payload.get("view_ref") or "")
        if parse_ref(view_ref).kind != "journal_view" or str(payload.get("mode") or "") != "file":
            raise DomainError(
                "work_journal_view_ref_invalid",
                "Expected a Project Board journal-view reference in file mode.",
            )
        alias = str(payload.get("alias") or "")
        path = str(payload.get("path") or "")
        repository_ref = f"repo:{alias}/{path}"
        if str(payload.get("repository_ref") or "") != repository_ref:
            raise DomainError("file_not_listed", "The file-view names a path that does not match its reference.")
        listed = self.field.read_project_files(self.config.project_id)
        if not any(
            str(row.get("alias") or "") == alias and str(row.get("path") or "") == path
            for row in listed.get("files") or []
        ):
            raise DomainError("file_not_listed", "This host's project files list does not name that file.")
        # W794 (operator, 2026-10-13: "we need the machine with coordinator and its credential"; "last one" =
        # "A"): served from this machine's own per-project copy, never an agent's clone, at the default
        # branch's newest commit, with the coordinator Card's GitHub key held by this relay process.
        repositories = self.field.read_project_repositories(self.config.project_id)
        url = next(
            (str(row.get("url") or "") for row in repositories.get("repositories") or [] if row.get("alias") == alias),
            "",
        )
        repository = github_repository(url)
        issuer = getattr(self.client, "github_key", None)
        # W848 (operator, 2026-10-14: "B: the client reads local repositories directly << of course this! this is
        # special type of project. where we do not have any github"): a repository at a path on this machine is
        # read in place, at its default branch's newest commit, with no GitHub key.
        local = "" if repository else local_path(url)
        if local:
            # Confined to this host's own repository map for the alias, never a path the board alone names: the
            # board's URL may say which mapped root, but cannot open any other repository on this machine.
            mapped = {Path(root).expanduser().resolve() for name, root in self.config.source_repositories if name == alias}
            mapped |= {Path(root).expanduser().resolve() for name, root, _ in self.config.source_read_roots if name == alias}
            if Path(local).expanduser().resolve() not in mapped:
                raise DomainError(
                    "repository_not_mapped",
                    f"{alias} is not a repository this machine's repository map names at that address.",
                )
            content, source_commit = await self._project_file_source().read_local(
                repository_path=local, path=path, max_bytes=FILE_VIEW_MAX_BYTES,
            )
            return await self._publish_file_view(view_ref, repository_ref, path, content, source_commit)
        if not repository:
            raise DomainError("repository_not_on_github", f"{alias} is not a GitHub repository this machine can read.")
        if issuer is None:
            raise DomainError("github_key_unavailable", "This relay has no GitHub key path for the coordinator's Card.")

        async def token(name: str) -> str:
            try:
                issued = await issuer(project_ref, name)
            except Exception as exc:  # noqa: BLE001 - the refusal is named on the view, never the token
                raise DomainError(
                    "github_key_refused",
                    f"Connection Hub gave the coordinator no GitHub key for {name}: "
                    f"{getattr(exc, 'code', '') or type(exc).__name__}.",
                ) from exc
            return str(getattr(issued, "token", "") or "")

        content, source_commit = await self._project_file_source().read(
            project_id=self.config.project_id, alias=alias, repository=repository, path=path, token=token,
        )
        return await self._publish_file_view(view_ref, repository_ref, path, content, source_commit)

    async def _publish_file_view(
        self, view_ref: str, repository_ref: str, path: str, content: str, source_commit: str,
    ) -> str:
        if len(content.encode("utf-8")) > FILE_VIEW_MAX_BYTES:
            raise DomainError(
                "file_too_large",
                f"{path} is {len(content.encode('utf-8'))} bytes; a file view carries at most {FILE_VIEW_MAX_BYTES}.",
            )
        await self.client.action(
            object_ref=view_ref,
            action="journal.view.publish",
            payload={
                "entries": [],
                "title": path,
                "content": content,
                "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "repository_journal_ref": repository_ref,
                "next_cursor": "",
                "source_commit": source_commit,
            },
        )
        return view_ref

    async def _serve_session_resume_view(self, control: Mapping[str, Any]) -> str:
        payload = dict(control.get("payload") or {})
        if content_hash(payload) != str(control.get("payload_hash") or ""):
            raise DomainError(
                "field_control_hash_invalid",
                "The session-resume payload does not match its declared hash.",
                status=409,
            )
        project_ref = str(control.get("project_ref") or "")
        if project_ref and project_ref != f"work:project:{self.config.project_id}":
            raise DomainError(
                "work_session_resume_project_mismatch",
                "The resume request targets another configured project.",
                status=409,
            )
        view_ref = str(payload.get("view_ref") or "")
        if parse_ref(view_ref).kind != "session_resume":
            raise DomainError(
                "work_session_resume_ref_invalid",
                "Expected a Project Board session-resume reference.",
            )
        generated = build_session_resume_command(
            runtime_kind=self.config.runtime_kind,
            runtime_session_id=self.config.runtime_session_id,
            working_directory=self.config.workspace or self.config.working_directory,
            launch=self.config.runtime_launch,
            profile=resume_profile(self.config.claude_profile),
            kdcube_profile=self.config.kdcube_profile,
        )
        command = str(generated["command"])
        await self.client.action(
            object_ref=view_ref,
            action="session.resume.publish",
            payload={
                "runtime_kind": self.config.runtime_kind,
                "runtime_session_id": self.config.runtime_session_id,
                "command": command,
                "command_hash": hashlib.sha256(command.encode("utf-8")).hexdigest(),
            },
        )
        return view_ref

    # A Claude Code worker whose inbox checks have lapsed has no watch process
    # and cannot be reached through the board. A Codex session's inbox checks
    # are expected to lapse while it idles, so for it the reportable
    # conditions are about its wake: a retry that never reached the queue or
    # a wake taken twice without acknowledgement are dead paths, and a wake
    # the native queue still holds past the report threshold is a factual
    # queue notice, not a verdict. Retired and detached sessions are not
    # dead paths.
    DEAD_PATH_RUNTIMES = ("claude-code", "codex")

    def _report_dead_notification_path(self) -> dict[str, Any]:
        """Act on a dead notification path instead of only exposing it.

        On 2026-09-18 two Claude Code workers sat unreachable for hours while
        every listing carried `reachability.overdue_by_seconds` for them and
        nothing read it. The worker that has the dead path cannot report it,
        because reporting needs the path. This relay can: it serves that worker
        and keeps running when the session's watch has stopped. Once per cycle
        it reads the local reachability record and, on the transition into a
        reportable condition, queues one update to the operator through the
        worker's own outbox, and one more when the condition ends.

        Conditions come in kinds, and the kind decides everything the operator
        sees. A Claude Code session whose inbox checks have lapsed, a Codex
        wake consumed twice without acknowledgement, and a Codex retry that
        never reached the queue are dead paths: they open as "notification
        path dead" and close as "restored". A Codex wake still queued past the
        report threshold is a fact about the queue, not a verdict on the
        session: it opens as "wake still queued" and closes as "wake no longer
        queued", and its state is never "dead"; reporting is state-specific.

        The relay builds a fresh adapter per worker per cycle, so the incident
        being reported lives in a durable record in the field store: kind,
        wake id, start, and a phase for each of the two notes, pending once
        the intent is written and enqueued once the outbox holds it. Every
        cycle resumes from the phase it finds. The initial intent gates the
        first enqueue, a lost phase after an enqueue is repaired from the
        outbox receipt, and a condition that ends or changes kind before the
        next cycle still gets each transition reported exactly once.
        """
        if self.config.runtime_kind not in self.DEAD_PATH_RUNTIMES:
            return {"state": "exempt"}
        try:
            reach = self.field.worker_reachability(self.config.worker_name)
        except DomainError:
            return {"state": "unknown"}
        current = self._current_incident(reach)
        try:
            record = dict(self.field.dead_path_record(self.config.worker_name) or {})
        except DomainError:
            record = {}
        if record and not record.get("kind"):
            # A v1 row from before kinds existed: everything it reported was
            # a dead path.
            record["kind"] = "dead_path"
        open_state = current["state"] if current else "alive"

        # An incident the record still holds whose close note is pending is
        # finished before anything else is looked at: the enqueue was refused,
        # or the process died after the enqueue and before the phase moved.
        # The outbox receipt tells which.
        if record and str(record.get("close_note") or "") == "pending":
            already_out = self._note_exists(self._close_key(record))
            if already_out or self._queue_close_note(record, reach):
                self._write_record(None)
                if not current:
                    self._log_close(record)
                    return {
                        "state": self._close_state(record),
                        "since": record["since"],
                        "reported": not already_out,
                    }
                record = {}
            else:
                return {
                    "state": self._close_state(record),
                    "since": record["since"],
                    "reported": False,
                    "retry": True,
                }

        if current:
            same = record and self._same_incident(record, current)
            if same:
                if str(record.get("open_note") or "") == "enqueued":
                    return {"state": open_state, "since": record["since"], "reported": False}
                # Intent was written and the note is not known to be out.
                if self._note_exists(self._open_key(record)) or self._queue_open_note(
                    record, reach
                ):
                    record["open_note"] = "enqueued"
                    self._write_record(record)
                    self._log_open(record)
                    return {"state": open_state, "since": record["since"], "reported": True}
                self._log_open_refused(record)
                return {"state": open_state, "since": record["since"], "reported": False, "retry": True}
            if record:
                # A different incident is on record and the session was never
                # seen clear in between: the old one ended and this one began
                # inside one cycle, or the kind changed on the same wake. Close
                # the old one first, if its open note ever went out.
                if str(record.get("open_note") or "") == "enqueued" or self._note_exists(
                    self._open_key(record)
                ):
                    if not self._queue_close_note(record, reach):
                        record["close_note"] = "pending"
                        self._write_record(record)
                        return {
                            "state": self._close_state(record),
                            "since": record["since"],
                            "reported": False,
                            "retry": True,
                        }
                self._write_record(None)
            # A new incident: the intent is a gate. With no record, a note that
            # went out before the process died could never be matched to its
            # close, so nothing is enqueued until the intent is durable.
            record = {
                "kind": current["kind"],
                "wake_id": current["wake_id"],
                "since": current["since"],
                "open_note": "pending",
                # Frozen at the open, so a retried event carries the same
                # facts and replays instead of conflicting.
                "pending": reach.get("pending_messages"),
            }
            if not self._write_record(record):
                logger.warning(
                    "Problem Board worker %s: %s since %s; the incident record could "
                    "not be written and the report is retried next cycle.",
                    self.config.worker_name,
                    self._open_phrase(record),
                    record["since"],
                )
                return {"state": open_state, "since": record["since"], "reported": False, "retry": True}
            if self._queue_open_note(record, reach):
                record["open_note"] = "enqueued"
                self._write_record(record)
                self._log_open(record)
                return {"state": open_state, "since": record["since"], "reported": True}
            self._log_open_refused(record)
            return {"state": open_state, "since": record["since"], "reported": False, "retry": True}

        if not record:
            return {"state": "alive", "since": "", "reported": False}
        # Clear, with an incident on record. Was its open note ever out? The
        # phase says so, or the receipt does when the phase never advanced.
        told = str(record.get("open_note") or "") == "enqueued" or self._note_exists(
            self._open_key(record)
        )
        if not told:
            # The condition ended before the operator heard of it. Nothing to
            # close; drop the record.
            self._write_record(None)
            return {"state": "alive", "since": "", "reported": False}
        record["open_note"] = "enqueued"
        record.setdefault("closed_at", str(reach.get("last_inbox_check_at") or "") or utc_now())
        record["close_note"] = "pending"
        if not self._write_record(record):
            # The record still says the incident is open, which is the truth
            # until the close intent is durable. Retry next cycle.
            return {
                "state": self._close_state(record),
                "since": record["since"],
                "reported": False,
                "retry": True,
            }
        if self._queue_close_note(record, reach):
            self._write_record(None)
            self._log_close(record)
            return {"state": self._close_state(record), "since": record["since"], "reported": True}
        logger.info(
            "Problem Board worker %s: %s since %s has ended; the closing note was "
            "refused and is retried next cycle.",
            self.config.worker_name,
            self._open_phrase(record),
            record["since"],
        )
        return {
            "state": self._close_state(record),
            "since": record["since"],
            "reported": False,
            "retry": True,
        }

    # Incident kinds. dead_path: a Claude Code session whose inbox checks have
    # lapsed. consumed_overdue and failed_overdue: a Codex session that took a
    # wake and either took its one retry too or could not be offered it, and
    # acknowledged nothing. queued: a Codex wake the native queue still holds
    # past the report threshold, a fact about the queue and not a verdict.
    DEAD_PATH_KINDS = ("dead_path", "consumed_overdue", "failed_overdue")

    def _current_incident(self, reach: Mapping[str, Any]) -> dict[str, str] | None:
        session_state = str(reach.get("session_state") or "")
        if session_state not in {"working", "waiting"}:
            return None
        if self.config.runtime_kind == "codex":
            wake_state = str(reach.get("wake_state") or "")
            since = str(reach.get("wake_overdue_since") or "") or "unknown"
            wake_id = str(reach.get("outstanding_wake_id") or "")
            if wake_state in {"consumed_overdue", "failed_overdue"}:
                return {"kind": wake_state, "since": since, "wake_id": wake_id, "state": "dead"}
            if wake_state == "queued_overdue":
                return {"kind": "queued", "since": since, "wake_id": wake_id, "state": "queued"}
            return None
        if reach.get("state") == "not_listening":
            return {
                "kind": "dead_path",
                "since": str(reach.get("last_inbox_check_at") or "") or "unknown",
                "wake_id": "",
                "state": "dead",
            }
        return None

    @staticmethod
    def _same_incident(record: Mapping[str, Any], current: Mapping[str, str]) -> bool:
        return (
            str(record.get("kind") or "") == current["kind"]
            and str(record.get("since") or "") == current["since"]
            and str(record.get("wake_id") or "") == current["wake_id"]
        )

    def _identity(self, record: Mapping[str, Any]) -> str:
        """The incident's identity, the same one _same_incident compares.

        Kind, wake id and start together. Two incidents that differ in kind
        on the same wake and stamp (a failed retry read as consumed a cycle
        later) are two incidents, and keys that carried only the start let
        the second one's open note replay the first's.
        """
        return (
            f"{self.config.worker_name}:{record.get('kind') or 'dead_path'}:"
            f"{record.get('wake_id') or '-'}:{record.get('since')}"
        )

    def _open_key(self, record: Mapping[str, Any]) -> str:
        prefix = "wake-queued" if record.get("kind") == "queued" else "dead-path"
        return f"{prefix}:{self._identity(record)}"

    def _close_key(self, record: Mapping[str, Any]) -> str:
        prefix = "wake-queued-cleared" if record.get("kind") == "queued" else "dead-path-restored"
        return f"{prefix}:{self._identity(record)}"

    @staticmethod
    def _close_state(record: Mapping[str, Any]) -> str:
        return "queue_cleared" if record.get("kind") == "queued" else "restored"

    @staticmethod
    def _open_phrase(record: Mapping[str, Any]) -> str:
        return (
            "wake still queued"
            if record.get("kind") == "queued"
            else "dead notification path"
        )

    def _log_open(self, record: Mapping[str, Any]) -> None:
        logger.warning(
            "Problem Board worker %s has a %s since %s; the operator has been told "
            "through the outbox.",
            self.config.worker_name,
            self._open_phrase(record),
            record.get("since"),
        )

    def _log_open_refused(self, record: Mapping[str, Any]) -> None:
        logger.warning(
            "Problem Board worker %s has a %s since %s; the operator note was refused "
            "and is retried next cycle.",
            self.config.worker_name,
            self._open_phrase(record),
            record.get("since"),
        )

    def _log_close(self, record: Mapping[str, Any]) -> None:
        if record.get("kind") == "queued":
            logger.info(
                "Problem Board worker %s: wake no longer queued (queued since %s).",
                self.config.worker_name,
                record.get("since"),
            )
            return
        logger.info(
            "Problem Board worker %s notification path restored (dead since %s).",
            self.config.worker_name,
            record.get("since"),
        )

    def _write_record(self, record: Mapping[str, Any] | None) -> bool:
        """Persist the incident record.

        A failed phase advance after an enqueue is repaired next cycle from
        the outbox receipt. A failed write of the initial intent is not
        repairable that way, because without the record nothing later knows
        which incident to look for, so the caller treats it as a gate.
        """
        try:
            self.field.write_dead_path_record(self.config.worker_name, record)
            return True
        except DomainError:
            logger.debug("Could not write the dead-path record.", exc_info=True)
            return False

    def _note_exists(self, key: str) -> bool:
        try:
            return bool(
                self.field.service_event_receipt_exists(
                    worker_name=self.config.worker_name, idempotency_key=key
                )
            )
        except DomainError:
            return False

    def _queue_open_note(self, record: Mapping[str, Any], reach: Mapping[str, Any]) -> bool:
        alias = self.config.worker_alias or self.config.worker_name
        pending = record.get("pending", reach.get("pending_messages"))
        kind = str(record.get("kind") or "")
        since = str(record.get("since") or "")
        wake_id = str(record.get("wake_id") or "")
        if kind == "consumed_overdue":
            subject = f"{alias}: notification path dead since {since}, {pending} message(s) waiting"
            body = (
                f"The relay for {alias} ({self.config.worker_name}) enqueued a wake "
                f"({wake_id}) into the session's native queue. The session took it, "
                "and took the one retry, without acknowledging either; overdue again "
                f"at {since}. The model ran turns that did not run pb worker receive "
                "with the wake id, so nothing on the board can tell whether it read "
                "its mail. Mail and assignments queue and are not lost. Pending now: "
                f"{pending}. The session is Codex {self.config.runtime_session_id}. "
                f"Running `pb worker receive --wake-id {wake_id}` in it clears the "
                "wake. The relay will not enqueue another for the same input. This "
                "notice is published by the relay, not by the model, which is why the "
                "model has not answered."
            )
        elif kind == "failed_overdue":
            subject = f"{alias}: notification path dead since {since}, {pending} message(s) waiting"
            body = (
                f"The relay for {alias} ({self.config.worker_name}) enqueued a wake "
                f"({wake_id}) into the session's native queue. The session took it "
                "without acknowledging it, and the one retry the relay is allowed "
                "could not be queued: the queue command answered "
                f"{reach.get('wake_last_error') or 'an error'}. Overdue again at "
                f"{since}. Nothing on the board can tell whether the model read its "
                "mail, and the relay cannot reach its queue. Mail and assignments "
                f"queue and are not lost. Pending now: {pending}. The session is Codex "
                f"{self.config.runtime_session_id}. Running `pb worker receive "
                f"--wake-id {wake_id}` in it clears the wake; if the queue command "
                "keeps failing, the Codex app-server for that session is the place to "
                "look. The relay will not enqueue another for the same input. This "
                "notice is published by the relay, not by the model, which is why the "
                "model has not answered."
            )
        elif kind == "queued":
            subject = f"{alias}: wake still queued since {since}, {pending} message(s) waiting"
            body = (
                f"Wake still queued. The relay for {alias} ({self.config.worker_name}) "
                f"enqueued a wake ({wake_id}) into the session's native queue. Its "
                f"first acknowledgement deadline passed at {since}, about a minute "
                "after it was enqueued, and a listing taken "
                f"{reach.get('wake_overdue_grace_seconds') or 300} seconds or more "
                f"after that (at {reach.get('wake_queued_confirmed_at') or 'unknown'}) "
                "still found it in the queue. This says the session has not started a turn "
                "on it, and nothing more: a Codex turn already running takes the wake "
                "when it ends, and the session's own presence reads "
                f"{reach.get('session_state') or 'unknown'} from its inbox checks. "
                f"Mail and assignments queue and are not lost. Pending now: {pending}. "
                f"The session is Codex {self.config.runtime_session_id}. If it is not "
                "mid-turn, typing anything in it makes it drain its queue and receive. "
                "The relay will not enqueue a second wake for the same input. This "
                "notice is published by the relay, not by the model."
            )
        else:
            subject = f"{alias}: notification path dead since {since}, {pending} message(s) waiting"
            body = (
                f"The relay for {alias} ({self.config.worker_name}) reports that the "
                f"session's inbox checks stopped at {since}. For a Claude Code worker "
                "that means its watch process has ended and nothing on the board can "
                "reach the model. Mail and assignments queue and are not lost. "
                f"Pending now: {pending}. The session is Claude Code "
                f"{self.config.runtime_session_id}. Typing anything in it, or its "
                "scheduled guard, restores the path. This notice is published by the "
                "relay, not by the model, which is why the model has not answered."
            )
        state = "wake_queued" if kind == "queued" else "dead"
        return self._queue_operator_note(
            key=self._open_key(record), subject=subject, body=body, record=record, state=state
        )

    def _queue_close_note(self, record: Mapping[str, Any], reach: Mapping[str, Any]) -> bool:
        alias = self.config.worker_alias or self.config.worker_name
        kind = str(record.get("kind") or "")
        since = str(record.get("since") or "")
        wake_id = str(record.get("wake_id") or "")
        seen = reach.get("last_inbox_check_at")
        if kind == "queued":
            subject = f"{alias}: wake no longer queued (queued since {since})"
            body = (
                f"The wake ({wake_id}) the relay for {alias} ({self.config.worker_name}) "
                f"reported as still queued since {since} is no longer in the session's "
                f"queue as of {seen}: the session took it or acknowledged it. Queued mail "
                "reaches the session on its next receive. No action is needed."
            )
        elif kind in {"consumed_overdue", "failed_overdue"}:
            subject = f"{alias}: notification path restored (dead since {since})"
            body = (
                f"The relay for {alias} ({self.config.worker_name}) no longer sees an "
                f"overdue wake for the session as of {seen}. The wake ({wake_id}) it "
                f"reported at {since} has been acknowledged or replaced, and queued mail "
                "reaches the session on its next receive."
            )
        else:
            subject = f"{alias}: notification path restored (dead since {since})"
            body = (
                f"The relay for {alias} ({self.config.worker_name}) sees inbox checks "
                f"again as of {seen}. The path that died at {since} is back, and queued "
                "mail reaches the session on its next receive."
            )
        state = "wake_dequeued" if kind == "queued" else "restored"
        return self._queue_operator_note(
            key=self._close_key(record), subject=subject, body=body, record=record, state=state
        )

    NOTICE_EVENT_KIND = "worker.notification_path"

    def _queue_operator_note(
        self,
        *,
        key: str,
        subject: str,
        body: str,
        record: Mapping[str, Any] | None = None,
        state: str = "",
    ) -> bool:
        """Publish one notification-path notice as a project event, never as mail.

        Operator ruling, 2026-09-23: notices the tooling writes on a worker's
        behalf are events, not messages (W182). The event carries its facts,
        is attributed to the relay's reporting of this worker rather than to
        the worker as a message sender, and is never indexed as mail. The
        board shows the path state on the worker's card from its inbox
        checks, so a worker that attends no project has no event to publish
        and loses nothing: its card already says stale or unreachable.

        True when the event under this key is queued, now or on an earlier
        attempt (its receipt). False on a refusal, so the caller keeps its
        record and tries again next cycle.
        """
        project_id = str(self.config.project_id or "").strip()
        if not project_id:
            logger.info(
                "Problem Board worker %s: %s. No project attended, so no event; "
                "the worker card shows the path state.",
                self.config.worker_name,
                subject,
            )
            return True
        facts = dict(record or {})
        metadata = {
            "notice": "notification_path",
            "state": state,
            "incident_kind": str(facts.get("kind") or "dead_path"),
            "since": str(facts.get("since") or ""),
            "pending_messages": facts.get("pending"),
            "wake_id": str(facts.get("wake_id") or ""),
            "runtime_kind": self.config.runtime_kind,
            "runtime_session_id": self.config.runtime_session_id,
            "worker_alias": self.config.worker_alias or "",
            "reported_by": "relay",
        }
        try:
            self.field.enqueue_service_event(
                project_id,
                worker_name=self.config.worker_name,
                kind=self.NOTICE_EVENT_KIND,
                summary=f"{subject}. {body}",
                source_event_ref=f"relay:{key}",
                metadata=metadata,
                idempotency_key=key,
            )
            return True
        except DomainError:
            # Telling the operator must not become a second failure on top of
            # the first. The caller logs and retries.
            logger.debug("Could not queue the notice event %s.", key, exc_info=True)
            return False

    async def _flush_outbox(
        self,
        *,
        kinds: set[str] | None = None,
        project_ref: str | None = None,
    ) -> dict[str, int]:
        with self._trace_stage(
            "attendance.outbox",
            operation="outbox.flush",
        ):
            if self._outbox_drain_lock is None:
                return await self._flush_outbox_unlocked(
                    kinds=kinds,
                    project_ref=project_ref,
                )
            async with self._outbox_drain_lock:
                return await self._flush_outbox_unlocked(
                    kinds=kinds,
                    project_ref=project_ref,
                )

    # W456: the outbox lock is also held by the local-state maintenance thread
    # and by pb commands in other processes. Waiting for it on the event loop
    # stalled every channel (3.8 s, 2026-10-01 22:18:35Z), so the relay's
    # outbox calls never wait on it.
    OUTBOX_LOCK_RETRY_FIRST_SECONDS = 0.05
    OUTBOX_LOCK_RETRY_MAX_SECONDS = 0.5

    def _outbox_store(self, call, *, finish: bool = False):
        """An outbox store call that takes the outbox lock without blocking the loop.

        The call runs with ``wait=False``; while another holder has the lock it
        is retried after an awaited, capped backoff. Nothing here runs in a
        thread (W321): the store refuses a busy lock before it reads or moves a
        row, so a call cancelled while waiting leaves nothing changed. The
        claim itself runs in a thread through ``_claim_outbox`` (W456). A settle or
        retry of a row already sent (``finish=True``) runs as its own task on
        the loop, awaited through a shield, so a cancelled turn still records
        the delivery instead of leaving the row leased for a resend.
        """

        async def attempt(*args, **kwargs):
            delay = self.OUTBOX_LOCK_RETRY_FIRST_SECONDS
            while True:
                try:
                    return call(*args, wait=False, **kwargs)
                except FileLockBusy:
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, self.OUTBOX_LOCK_RETRY_MAX_SECONDS)
                except DomainError as exc:
                    # W943: a retry or settle of a row this relay no longer
                    # holds (its lease expired and another claim took it) is
                    # that row's business, never the channel's: skip it. On
                    # 2026-10-23 each such retry failed the whole channel and
                    # cost a 40-60 s reconnect.
                    if not finish or exc.code not in _OUTBOX_LOST_LEASE_CODES:
                        raise
                    logger.warning(
                        "Problem Board outbox row skipped: its lease is no longer this relay's "
                        "worker=%s outbox_id=%s code=%s",
                        self.config.worker_name, str(args[0] if args else ""), exc.code,
                    )
                    return None

        if not finish:
            return attempt

        async def finished(*args, **kwargs):
            task = asyncio.ensure_future(attempt(*args, **kwargs))
            self._outbox_finishes.add(task)
            task.add_done_callback(self._outbox_finishes.discard)
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # The turn ended; the settle goes on and reports only here.
                task.add_done_callback(self._outbox_finish_after_cancel)
                raise

        return finished

    async def _claim_outbox(self, **kwargs: Any) -> list[dict[str, Any]]:
        """Claim pending rows in a thread; a cancelled claim leaves nothing claimed.

        W456 criterion 4 (Infra's review of cf48: with a pending row the claim
        listed and moved rows on the loop, 1.6 s). The claim keeps the outbox
        lock's ``wait=False`` and the awaited backoff of ``_outbox_store``.
        W321: a claim cancelled while it waits for the lock has claimed
        nothing; one cancelled while its thread runs cannot be stopped there,
        so the rows it claimed return to pending as soon as it ends
        (``release_outbox_claims``), never left leased for a resend.
        """

        delay = self.OUTBOX_LOCK_RETRY_FIRST_SECONDS
        while True:
            claim = asyncio.ensure_future(
                asyncio.to_thread(self.field.pull_outbox, wait=False, **kwargs)
            )
            try:
                return await asyncio.shield(claim)
            except FileLockBusy:
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.OUTBOX_LOCK_RETRY_MAX_SECONDS)
            except asyncio.CancelledError:
                claim.add_done_callback(self._release_claim_after_cancel)
                raise

    def _release_claim_after_cancel(self, claim: asyncio.Future) -> None:
        if claim.cancelled() or claim.exception() is not None:
            return
        outbox_ids = [str(row.get("outbox_id") or "") for row in claim.result() or ()]
        outbox_ids = [outbox_id for outbox_id in outbox_ids if outbox_id]
        if not outbox_ids:
            return
        release = asyncio.ensure_future(
            asyncio.to_thread(
                self.field.release_outbox_claims, outbox_ids, relay_id=self.config.relay_id,
            )
        )
        self._outbox_finishes.add(release)
        release.add_done_callback(self._outbox_finishes.discard)
        release.add_done_callback(self._outbox_finish_after_cancel)

    @staticmethod
    def _outbox_finish_after_cancel(task: asyncio.Future) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning(
                "Problem Board relay outbox settle failed after its turn ended",
                exc_info=task.exception(),
            )

    def _outbox_client(self, row: Mapping[str, Any], action: str) -> ControlClient:
        """The client whose Card carries one outbox row: its project's own Card, else the agent's own (W1083).

        The row's ``project_ref`` decides, never the adapter that claimed it: the base adapter claims every
        project's rows. A further project whose Card is not connected now is not sent with another Card: the
        row is retried (503), as ``_request_client`` does for queued requests.
        """

        project = str(row.get("project_ref") or "").strip()
        if project and not project.startswith(PROJECT_REF_PREFIX):
            project = PROJECT_REF_PREFIX + project
        outbox_id = str(row.get("outbox_id") or "")
        project_clients = getattr(self, "project_clients", None) or {}
        project_profiles = getattr(self, "project_profiles", None) or {}
        config = getattr(self, "config", None)
        worker_name = str(getattr(config, "worker_name", "") or "")
        if project in project_clients:
            logger.info("Problem Board relay outbox send worker_name=%s outbox_id=%s action=%s project=%s profile=%s card=project",
                        worker_name, outbox_id, action, project, project_profiles.get(project, ""))
            return project_clients[project]
        if project in project_profiles:
            logger.warning("Problem Board relay outbox send refused worker_name=%s outbox_id=%s action=%s project=%s "
                           "profile=%s code=work_relay_project_card_unavailable step=outbox.send",
                           worker_name, outbox_id, action, project, project_profiles[project])
            raise DomainError(
                "work_relay_project_card_unavailable",
                "This project's own Card is not connected now; the message waits and is sent with it later.",
                status=503,
                details={"project_ref": project, "step": "outbox.send"},
            )
        logger.info("Problem Board relay outbox send worker_name=%s outbox_id=%s action=%s project=%s profile=%s card=own",
                    worker_name, outbox_id, action, project, getattr(self, "own_profile", ""))
        return getattr(self, "own_client", None) or self.client

    async def _outbox_action(self, row: Mapping[str, Any], **kwargs: Any) -> Any:
        """One outbox board send, timed apart from the flush's store calls (W943 F3)."""

        client = self._outbox_client(row, str(kwargs.get("action") or ""))
        started = time.monotonic()
        try:
            return await client.action(**kwargs)
        finally:
            record_outbox_send(time.monotonic() - started)

    async def _outbox_upload(self, row: Mapping[str, Any], files: Any) -> Any:
        """One outbox attachment upload, timed with the sends (W943 F3)."""

        started = time.monotonic()
        try:
            project = str(row.get("project_ref") or "").strip()
            if project and not project.startswith(PROJECT_REF_PREFIX):
                project = PROJECT_REF_PREFIX + project
            return await self._upload_attachments(files, self._outbox_client(row, "attachment.request_upload"),
                                                  project_ref=project)
        finally:
            record_outbox_send(time.monotonic() - started)

    async def _flush_outbox_unlocked(
        self,
        *,
        kinds: set[str] | None = None,
        project_ref: str | None = None,
    ) -> dict[str, int]:
        counts = {
            "outbox_sent": 0,
            "outbox_ignored": 0,
            "outbox_refused": 0,
            "outbox_retried": 0,
            "reconciliation_publications_refused": 0,
        }
        # W456 criterion 4 (dev-main, 2026-10-05: the claim's directory
        # listing held the event loop 3.5 s): ask from a thread whether a
        # claim would find anything, then claim in a thread too
        # (``_claim_outbox``: a cancelled claim leaves nothing claimed, W321).
        outbox = getattr(self.field, "_outbox", None)
        if outbox is not None and not await asyncio.to_thread(
            outbox.has_in_flight, worker_name=self.config.worker_name
        ):
            return counts
        for row in await self._claim_outbox(
            relay_id=self.config.relay_id,
            worker_name=self.config.worker_name,
            project_ref=(
                project_ref
                if project_ref is not None
                else (
                    f"work:project:{self.config.project_id}"
                    if self.config.project_id
                    else ""
                )
            ),
            limit=20,
            kinds=kinds,
        ):
            payload = dict(row.get("payload") or {})
            kind = str(row.get("kind") or "")
            try:
                if kind == "plan.nodes.publish":
                    response = await self._outbox_action(
                        row,
                        object_ref=str(row.get("project_ref") or ""),
                        action=kind,
                        payload={"batch": payload},
                    )
                elif kind == "project.plan.index":
                    response = await self._outbox_action(
                        row,
                        object_ref=str(row.get("project_ref") or ""),
                        action=kind,
                        payload=payload,
                    )
                elif kind == "event.publish":
                    project_ref = str(
                        payload.pop("project_ref", "")
                        or row.get("project_ref")
                        or ""
                    )
                    response = await self._outbox_action(
                        row,
                        object_ref=project_ref,
                        action=kind,
                        payload=payload,
                    )
                elif kind == "mail.route":
                    files = payload.pop("attachment_files", None) or []
                    if files:
                        payload["attachments"] = await self._outbox_upload(row, files)
                    response = await self._outbox_action(
                        row,
                        object_ref=str(row.get("project_ref") or ""),
                        action=kind,
                        payload=payload,
                    )
                elif kind == "mail.reconciliation.publish":
                    response = await self._outbox_action(
                        row,
                        object_ref=str(row.get("project_ref") or ""),
                        action=kind,
                        payload=payload,
                    )
                elif kind == "control.worker_settle":
                    command_ref = str(payload.pop("command_ref", "") or "")
                    response = await self._outbox_action(
                        row,
                        object_ref=command_ref,
                        action=kind,
                        payload={
                            "session_id": payload.get("session_id") or "",
                            "outcome": payload.get("outcome") or "",
                            "result_summary": payload.get("summary") or "",
                            "result_ref": payload.get("message_ref") or "",
                        },
                    )
                elif kind == "assignment.report":
                    assignment_ref = str(payload.pop("assignment_ref", "") or "")
                    response = await self._outbox_action(
                        row,
                        object_ref=assignment_ref,
                        action=kind,
                        payload=payload,
                    )
                elif kind == "project.report.publish":
                    files = payload.pop("attachment_files", None) or []
                    if files:
                        payload["staged_refs"] = await self._outbox_upload(row, files)
                    response = await self._outbox_action(
                        row,
                        object_ref=str(row.get("object_ref") or ""),
                        action=kind,
                        payload=payload,
                    )
                elif kind == "project.report.fail":
                    response = await self._outbox_action(
                        row,
                        object_ref=str(row.get("object_ref") or ""),
                        action=kind,
                        payload=payload,
                    )
                else:
                    await self._outbox_store(self.field.settle_outbox, finish=True)(
                        str(row.get("outbox_id") or ""),
                        relay_id=self.config.relay_id,
                        outcome="refused",
                        remote_disposition="unsupported_outbox_kind",
                    )
                    counts["outbox_refused"] += 1
                    continue
            except DomainError as exc:
                retirement_pending = (
                    kind == 'mail.reconciliation.publish'
                    and payload.get('purpose') == 'retired_worker_delivery'
                    and exc.code in {'work_retirement_generation_pending', 'work_retirement_evidence_pending'}
                )
                if exc.status >= 500 or retirement_pending:
                    pending_reason = str(exc.details.get('reason') or '') if retirement_pending else ''
                    await self._outbox_store(self.field.retry_outbox, finish=True)(
                        str(row.get("outbox_id") or ""),
                        relay_id=self.config.relay_id,
                        error_code=(pending_reason if pending_reason ==
                            'canonical_server_member_exists_unverifiable_author_copy' else exc.code),
                        error_summary=str(exc),
                    )
                    counts["outbox_retried"] += 1
                    continue
                failure_report: dict[str, Any] | None = None
                if kind == "mail.route":
                    original = (
                        dict(row.get("payload") or {})
                        if isinstance(row.get("payload"), Mapping)
                        else {}
                    )
                    failed_recipient = str(original.get("recipient") or "")
                    source_message_ref = str(
                        original.get("source_message_ref") or ""
                    )
                    try:
                        project_ref = str(row.get("project_ref") or "")
                        project_id = (
                            parse_ref(project_ref).object_id if project_ref else ""
                        )
                        failure_report = await run_off_loop(
                            self.field.report_mail_delivery_failure,
                            project_id,
                            receiver_worker_name=str(
                                row.get("worker_name") or self.config.worker_name
                            ),
                            failed_recipient=failed_recipient,
                            message={
                                # The outbox envelope owns the original kind;
                                # dropping it makes a refused failure notice
                                # look like ordinary mail and bounce again.
                                "kind": str(original.get("kind") or ""),
                                "body": str(original.get('body') or ''),
                                "payload": dict(original.get('payload') or {}),
                                "work_ref": str(original.get('work_ref') or ''),
                                "reply_to": str(original.get('reply_to') or ''),
                                "message_ref": source_message_ref,
                                "subject": str(original.get("subject") or ""),
                                "outbox_id": str(row.get("outbox_id") or ""),
                                "sender": str(
                                    row.get("worker_name")
                                    or self.config.worker_name
                                ),
                                "sender_identity": {
                                    "kind": "worker",
                                    "worker_name": str(
                                        row.get("worker_name")
                                        or self.config.worker_name
                                    ),
                                },
                                "correlation_id": str(
                                    original.get("correlation_id") or ""
                                ),
                            },
                            error_code=exc.code,
                            error_message=str(exc),
                            error_details=exc.details,
                            guidance=mail_delivery_failure_guidance(
                                exc.code,
                                exc.details,
                                outbox_id=str(row.get("outbox_id") or ""),
                            ),
                            executor=self._store_thread(),
                        )
                        if failure_report.get('schema') == 'problem-board.retirement-delivery.v1' and failure_report.get('delivery_status') == 'pending':
                            await self._outbox_store(self.field.retry_outbox, finish=True)(
                                str(row.get('outbox_id') or ''), relay_id=self.config.relay_id,
                                error_code='canonical_notice_coverage_pending',
                                error_summary='Retirement evidence/notice is pending; the original is retained.')
                            counts['outbox_retried'] += 1
                            continue
                    except DomainError as report_error:
                        logger.warning(
                            "Problem Board mail refused; the sender notice failed worker=%s outbox_id=%s "
                            "project=%s code=%s notice_code=%s step=outbox.refusal_notice",
                            str(row.get("worker_name") or self.config.worker_name),
                            str(row.get("outbox_id") or ""), str(row.get("project_ref") or ""),
                            exc.code, report_error.code,
                        )
                        if report_error.code in _PERMANENT_NOTICE_FAILURES:
                            # W1249: the sender has no mailbox in that project on this host, so a notice there
                            # can never be written, and retrying it looped the row in pending for weeks with the
                            # board's code kept nowhere. The row settles refused with that code and the notice's,
                            # where `pb worker deliveries --state refused` shows it and replay-delivery can resend it.
                            # The operator, 8 Dec 2026: "it simply should stop on the firts attempt".
                            await self._outbox_store(self.field.settle_outbox, finish=True)(
                                str(row.get("outbox_id") or ""),
                                relay_id=self.config.relay_id,
                                outcome="refused",
                                remote_disposition=exc.code,
                                remote_result={
                                    "error": exc.to_dict(),
                                    "delivery_failure_notice": report_error.to_dict(),
                                },
                            )
                            counts["outbox_refused"] += 1
                            continue
                        # Do not turn a sender-notification failure into silent
                        # terminal loss. The original payload stays leased only
                        # until this bounded retry returns it to pending.
                        await self._outbox_store(self.field.retry_outbox, finish=True)(
                            str(row.get("outbox_id") or ""),
                            relay_id=self.config.relay_id,
                            error_code="field_delivery_failure_notice_failed",
                            error_summary=(
                                f"{report_error.code}: {report_error}"
                            ),
                        )
                        counts["outbox_retried"] += 1
                        continue
                # The code alone sends the reader hunting. work_value_required
                # says a value was missing and not which one, and the author of
                # the refused payload is the only person who could fix it.
                details = exc.details if isinstance(exc.details, Mapping) else {}
                named = " ".join(
                    f"{key}={details[key]}"
                    for key in (
                        "field",
                        "recipient",
                        "operation",
                        "resource",
                        "required_roles",
                    )
                    if details.get(key)
                )
                # W1249: every refusal is logged with its code, so a refused row is never known only from the outbox
                logger.warning(
                    "Problem Board outbox row refused worker=%s outbox_id=%s action=%s project=%s code=%s %s "
                    "step=outbox.refused",
                    str(row.get("worker_name") or self.config.worker_name), str(row.get("outbox_id") or ""),
                    kind, str(row.get("project_ref") or ""), exc.code, named,
                )
                await self._outbox_store(self.field.settle_outbox, finish=True)(
                    str(row.get("outbox_id") or ""),
                    relay_id=self.config.relay_id,
                    outcome="refused",
                    remote_disposition=f"{exc.code} {named}".strip() if named else exc.code,
                    remote_result={
                        "error": exc.to_dict(),
                        **(
                            {"delivery_failure_report": failure_report}
                            if failure_report is not None
                            else {}
                        ),
                        # A Card whose operation list predates the operation
                        # is fixed by one command; the row names it (W287).
                        **actionable_card_refusal(
                            exc.code,
                            details,
                            profile=self.config.connection_hub_profile,
                        ),
                    },
                )
                counts["outbox_refused"] += 1
                if kind == "mail.reconciliation.publish":
                    counts["reconciliation_publications_refused"] += 1
                continue
            remote = _object_result(response)
            disposition = str(remote.get("disposition") or "accepted")
            outcome = "ignored" if disposition.startswith("ignored_") else "sent"
            remote_result = None
            if kind == 'mail.reconciliation.publish' and payload.get('purpose') == 'retired_worker_delivery':
                expected = {str(m.get('source_message_ref') or '') for m in payload.get('members') or []}
                covered = {str(m.get('source_message_ref') or '') for m in remote.get('coverage') or []
                    if isinstance(m, Mapping) and m.get('notice_state') in {'queued', 'unavailable'} and m.get('receipt_ref')}
                # A partial canonical response accounts for pending originals
                # without covering them. Persist it so valid peers can settle
                # locally and each pending original keeps its own reason.
                pending_refs = remote.get('pending_refs')
                pending = {ref for ref in pending_refs if isinstance(ref, str) and ref} if isinstance(pending_refs, list) else set()
                if remote.get('schema') != 'problem-board.retirement-delivery.v1' or not expected <= covered | pending:
                    await self._outbox_store(self.field.retry_outbox, finish=True)(
                        str(row.get('outbox_id') or ''), relay_id=self.config.relay_id,
                        error_code='canonical_notice_coverage_pending',
                        error_summary='The canonical response did not cover or explicitly retain every exact original; retry the same evidence.')
                    counts['outbox_retried'] += 1
                    continue
                remote_result = remote
            if kind == "project.plan.index":
                requested_ref = str(payload.get("item_ref") or "")
                requested = parse_plan_node_ref(requested_ref)
                resolved_items = [
                    dict(item)
                    for item in (remote.get("items") or [])
                    if isinstance(item, Mapping)
                ]
                current = None
                for item in resolved_items:
                    candidate_ref = str(
                        item.get("identity_ref") or item.get("item_ref") or ""
                    )
                    try:
                        candidate_identity = parse_plan_node_ref(
                            candidate_ref
                        ).identity_ref
                    except DomainError:
                        continue
                    if candidate_identity == requested.identity_ref:
                        current = item
                        break
                current_ref = str((current or {}).get("item_ref") or "")
                found = bool(
                    current
                    and (
                        requested.version is None
                        or current_ref == requested.ref
                    )
                )
                remote_result = {
                    "schema": PLAN_REF_RESOLUTION_SCHEMA,
                    "project_ref": str(remote.get("project_ref") or ""),
                    "item_ref": requested_ref,
                    "identity_ref": requested.identity_ref,
                    "current_work_ref": current_ref,
                    "found": found,
                    "error_code": (
                        "work_plan_item_version_stale"
                        if current and requested.version is not None and not found
                        else ""
                    ),
                    "generation_present": bool(remote.get("generation_present")),
                    "plan_revision": int(remote.get("plan_revision") or 0),
                    "content_hash": str(remote.get("content_hash") or ""),
                }
            await self._outbox_store(self.field.settle_outbox, finish=True)(
                str(row.get("outbox_id") or ""),
                relay_id=self.config.relay_id,
                outcome=outcome,
                remote_ref=str(
                    remote.get("ref")
                    or remote.get("command_ref")
                    or remote.get("event_ref")
                    or remote.get("receipt_ref")
                    or row.get("object_ref")
                    or ""
                ),
                remote_disposition=disposition,
                remote_result=remote_result,
            )
            counts["outbox_ignored" if outcome == "ignored" else "outbox_sent"] += 1
        return counts

    async def _limbo_result(self) -> dict[str, Any]:
        discards = await self._pull_controls(project_ref="")
        outbox = await self._flush_outbox(
            kinds={
                "assignment.report",
                "mail.route",
                "control.worker_settle",
                "event.publish",
            }
        )
        return {
            "worker_name": self.config.worker_name,
            "pool_status": "limbo",
            **discards,
            **outbox,
            "agent_sessions_reported": 0,
            "journal_workspace": {"state": "not_reconciled"},
            "next_poll_seconds": self.config.idle_reconcile_ceiling_seconds,
        }

    def _materialize_attended_project(self, heartbeat: Mapping[str, Any]) -> bool:
        """Write the local record of a project this worker attends, from the board's heartbeat (W304 finding 39).

        The board answers every heartbeat of an attended project with the
        project row. The relay wrote the local record from it only when the
        worker also held an assignment, so an agent linked to a project with
        no work yet (claude-ops on spark1, 2026-09-24) had no record, and every
        receive failed. Mail for the project waits on the board until this
        record exists, then arrives on the next pull.
        """

        project_id = self.config.project_id
        project = (
            dict(heartbeat.get("assignment_project"))
            if isinstance(heartbeat.get("assignment_project"), Mapping)
            else {}
        )
        if self.field._project_path(project_id).exists():
            self._sync_project_repositories(project)
            self._sync_project_card(project)
            self._sync_project_files(project, heartbeat)
            self._sync_project_knowledge(project)
            return False
        if not project:
            return False
        title = str(project.get("title") or project_id)
        try:
            self.field.create_project(
                project_id=project_id,
                title=title,
                goal=str(project.get("goal") or title),
                owner="control-plane",
            )
        except DomainError as exc:
            if exc.code != "field_project_exists":
                raise
            return False
        logger.info(
            "Problem Board project written on this host project=%s worker=%s",
            f"work:project:{project_id}",
            self.config.worker_name,
        )
        self._sync_project_repositories(project)
        self._sync_project_card(project)
        self._sync_project_files(project, heartbeat)
        self._sync_project_knowledge(project)
        return True

    def _sync_project_files(self, project: Mapping[str, Any], heartbeat: Mapping[str, Any]) -> None:
        """Keep the project's files list and this worker's edit permission on this host (W370).

        The files live in the project's repositories; the board sends only
        where they are. ``files_revision`` marks a board that sends the list.
        """

        if "files_revision" not in project:
            return
        allowed = heartbeat.get("files_edit_allowed", project.get("files_edit_allowed"))
        self.field.sync_project_files(
            self.config.project_id,
            files=project.get("files"),
            revision=int(project.get("files_revision") or 0),
            goal=project.get("goal"),
            edit_allowed=allowed if isinstance(allowed, bool) else None,
            worker_name=self.config.worker_name,
        )

    def _sync_project_knowledge(self, project: Mapping[str, Any]) -> None:
        """Keep the card's knowledge package section on this host (W1062, W1063).

        ``knowledge_revision`` marks a board that sends the section; an older
        board omits it and ``pb worker context`` reports no knowledge fields.
        """

        if "knowledge_revision" not in project:
            return
        self.field.sync_project_knowledge(
            self.config.project_id,
            knowledge=project.get("knowledge"),
            revision=int(project.get("knowledge_revision") or 0),
        )

    def _sync_project_card(self, project: Mapping[str, Any]) -> None:
        """Keep the card's goal and facts on this host (W370).

        ``facts_revision`` marks a board that sends the card: the project row
        carried a ``goal`` long before, so a goal alone says nothing.
        """

        if "facts_revision" not in project:
            return
        self.field.sync_project_card(
            self.config.project_id,
            goal=project.get("goal"),
            facts=project.get("facts"),
            revision=int(project.get("facts_revision") or 0),
        )

    def _sync_project_repositories(self, project: Mapping[str, Any]) -> None:
        """Keep the project's declared repositories on this host, by the board's revision."""

        repositories = project.get("repositories")
        if not isinstance(repositories, list):
            return
        email = project.get("commit_identity_email")
        self.field.sync_project_repositories(
            self.config.project_id,
            repositories,
            revision=int(project.get("repositories_revision") or 0),
            # W368: None when the board predates the field.
            commit_identity_email=email if isinstance(email, str) else None,
        )

    def _reconcile_assignments(
        self, heartbeat: Mapping[str, Any]
    ) -> tuple[int, list[dict[str, Any]]]:
        """Recover durable assignments whose notification never materialized."""

        assignments = heartbeat.get("assignments")
        if not isinstance(assignments, list):
            return 0, []
        project_id = self.config.project_id
        if not self.field._project_path(project_id).exists():
            if not assignments:
                return 0, []
            self._materialize_attended_project(heartbeat)
        created = 0
        active_refs: list[str] = []
        issues: list[dict[str, Any]] = []
        for raw in assignments:
            if not isinstance(raw, Mapping):
                continue
            assignment_ref = str(raw.get("assignment_ref") or "")
            try:
                parsed_assignment = parse_ref(assignment_ref)
            except DomainError:
                parsed_assignment = None
            if (
                parsed_assignment is not None
                and parsed_assignment.kind == "assignment"
                and assignment_ref not in active_refs
            ):
                active_refs.append(assignment_ref)

            source_hash = self.field.assignment_reconciliation_source_hash(raw)
            reconciliation = self.field.assignment_reconciliation_record(
                project_id, raw
            )
            same_source = bool(
                reconciliation
                and reconciliation.get("source_hash") == source_hash
            )
            refreshes_assignment_identity = bool(
                same_source
                and self.field.assignment_reconciliation_can_refresh_identity(
                    reconciliation, raw
                )
            )
            if same_source and reconciliation.get("state") == "notified":
                continue
            if (
                same_source
                and reconciliation.get("state") == "stopped"
                and reconciliation.get("notice_message_ref")
                and not refreshes_assignment_identity
            ):
                issues.append(reconciliation)
                continue
            if (
                same_source
                and not refreshes_assignment_identity
                and reconciliation.get("state") in {
                    "parked",
                    "report_pending",
                    "stopped",
                }
            ):
                try:
                    notice = self.field.send_assignment_reconciliation_failure_notice(
                        project_id,
                        raw,
                        recipient=self.config.worker_name,
                        error=dict(reconciliation.get("error") or {}),
                        sender_identity={
                            "kind": "control-plane",
                            "label": "Project Board",
                        },
                    )
                except Exception as report_exc:  # noqa: BLE001
                    report_error = (
                        report_exc.to_dict()
                        if isinstance(report_exc, DomainError)
                        else {
                            "code": type(report_exc).__name__,
                            "message": str(report_exc),
                        }
                    )
                    issue = self.field.park_assignment_reconciliation_issue(
                        project_id,
                        raw,
                        error=dict(reconciliation.get("error") or {}),
                        report_error=report_error,
                    )
                else:
                    issue = self.field.park_assignment_reconciliation_issue(
                        project_id,
                        raw,
                        error=dict(reconciliation.get("error") or {}),
                        notice=notice,
                    )
                issues.append(issue)
                continue
            try:
                materialized = self.field.materialize_assignment(project_id, raw)
                notice = self.field.send_assignment_notice(
                    project_id,
                    assignment=materialized,
                    recipient=self.config.worker_name,
                    sender_identity={
                        "kind": "control-plane",
                        "label": "Project Board",
                    },
                    # W406: the board's view of the item now, which decides
                    # whether the notice asks for work or only informs.
                    item_status=str(raw.get("item_status") or ""),
                )
            except DomainError as exc:
                if exc.status >= 500:
                    raise
                try:
                    failure_notice = (
                        self.field.send_assignment_reconciliation_failure_notice(
                            project_id,
                            raw,
                            recipient=self.config.worker_name,
                            error=exc.to_dict(),
                            sender_identity={
                                "kind": "control-plane",
                                "label": "Project Board",
                            },
                        )
                    )
                except Exception as report_exc:  # noqa: BLE001
                    report_error = (
                        report_exc.to_dict()
                        if isinstance(report_exc, DomainError)
                        else {
                            "code": type(report_exc).__name__,
                            "message": str(report_exc),
                        }
                    )
                    issue = self.field.park_assignment_reconciliation_issue(
                        project_id,
                        raw,
                        error=exc,
                        report_error=report_error,
                    )
                else:
                    issue = self.field.park_assignment_reconciliation_issue(
                        project_id,
                        raw,
                        error=exc,
                        notice=failure_notice,
                    )
                issues.append(issue)
                logger.warning(
                    "Problem Board stopped one assignment reconciliation "
                    "failure after its worker report assignment=%s "
                    "ownership_version=%s error_code=%s state=%s",
                    assignment_ref,
                    str(raw.get("ownership_version") or ""),
                    exc.code,
                    issue.get("state"),
                )
                continue
            self.field.record_assignment_reconciliation_success(
                project_id, raw, notice=notice
            )
            if not notice.get("replayed"):
                created += 1
        self.field.sync_active_assignments(
            project_id,
            worker_name=self.config.worker_name,
            assignment_refs=active_refs,
        )
        return created, issues

    def _store_thread(self) -> Executor:
        """This channel's store thread; adapters built without __init__ (tests) get the per-worker one."""

        executor = getattr(self, "_store_executor", None)
        return executor if executor is not None else _ADAPTER_EXECUTORS.for_channel(self.config.worker_name)

    def _prepare_project_heartbeat(
        self,
        *,
        project_ref: str,
        agent_sessions: Sequence[Mapping[str, Any]],
        force_heartbeat: bool,
    ) -> dict[str, Any]:
        """The heartbeat decision and payload: store reads and git, run off the loop (W461)."""

        session_delta, session_signature = self._session_report_delta(
            project_ref=project_ref,
            sessions=agent_sessions,
        )
        assignment_files_delta, files_signature = self._assignment_files_delta(
            project_ref=project_ref, fresh=force_heartbeat
        )
        store_reads_delta, store_reads_signature = self._store_reads_delta(
            project_ref=project_ref
        )
        # A change in files in flight is worth a heartbeat of its own. An empty
        # set that this process never published is not a change: without this,
        # every rebuilt adapter of a worker with no declared worktree forced one
        # extra heartbeat (30 in one push burst), a regression from W278 part B.
        # The empty set still rides on the next heartbeat that goes anyway.
        files_changed = assignment_files_delta is not None and (
            bool(assignment_files_delta)
            or project_ref in self._assignment_files_signatures
        )
        worker_info, info_pending = self._worker_info()
        alias_request, alias_pending = self._alias_request()
        workspace_report, report_pending = self._workspace_report(project_ref)
        # A session report whose only change is its times (SESSION_TIME_FIELDS: heartbeat_at, last_inbox_check_at)
        # rides the next due heartbeat instead of forcing one: an agent's watch or a Codex wake check refreshes
        # them every few seconds, and each forced heartbeat was a whole cycle (dev-main, 7 Dec 2026: Codex channels
        # every ~7 s against a 30 s interval). Any other change (state, presence, model, limit, wake) still goes now.
        session_forces = session_delta is not None and self._session_times(
            project_ref=project_ref, projected=session_delta) is None
        # W1233: an agent's read waiting for a fresh team makes this poll a heartbeat now
        team_refresh_id, team_wanted = self._team_wanted(project_ref)
        heartbeat_sent = force_heartbeat or session_forces or files_changed or info_pending or alias_pending or report_pending or bool(team_refresh_id) or (
            self._project_heartbeat_wait(
                project_ref=project_ref,
                sessions=agent_sessions,
            )
            <= 0
        )
        if heartbeat_sent and self._program_gone():
            heartbeat_sent = False             # W1177: the agent quit; the board shows it stopped and offers Resume
            # The skipped heartbeat's interval still passes, as a sent one's does. Without this the wait stayed 0 and
            # the channel cycled every second for an agent that quit (dev-main, 7 Dec 2026: about one core).
            self._record_project_heartbeat(project_ref)
        heartbeat_payload: dict[str, Any] = {}
        team_request = None
        reply_request = None
        session_form = store_reads_form = ""
        if heartbeat_sent:
            # The complete reply protocol supersedes TEAM v1 negotiation. The
            # legacy team materializer still receives a full reconstructed list.
            team_request = self._heartbeat_teams().begin(project_ref, None)
            reply_request = self._heartbeat_replies().begin(project_ref, self._team_context())
            heartbeat_payload = {
                "availability": "available",
                "project_ref": project_ref,
                **reply_request.payload(),
            }
            # W1233: the team only when this relay's is older than TEAM_REFRESH_SECONDS, or an agent asked afresh.
            if not team_wanted and "reply_protocol" in heartbeat_payload:
                heartbeat_payload["team_wanted"] = False
            # W827 S2b: when to send is decided above and unchanged (W875);
            # only the form shrinks, and only for a Board whose last reply for
            # this project accepted it. Otherwise the full forms as before.
            model_observation = self._model_session_report(
                project_ref, agent_sessions, lambda: self._active_poll_interval(agent_sessions),
            )
            compact_model = bool(model_observation and MODEL_SESSION_TIMES_FEATURE in reply_request.features)
            if session_delta is not None:
                times = (
                    self._session_times(project_ref=project_ref, projected=session_delta)
                    if SESSION_TIMES_FEATURE in reply_request.features else None
                )
                if times is not None:
                    heartbeat_payload["agent_session_times"] = (
                        _with_model_observation(times, model_observation) if compact_model else times
                    )
                    session_form = MODEL_SESSION_TIMES_FEATURE if compact_model else SESSION_TIMES_FEATURE
                else:
                    heartbeat_payload["agent_sessions"] = _with_model_observation(session_delta, model_observation)
                    # Until this full report is acknowledged, the Board may
                    # hold either projection: no times-only form against one.
                    self._compact_baseline_map().pop(("sessions", project_ref), None)
            elif compact_model:
                heartbeat_payload["agent_session_times"] = [model_observation]
                session_form = MODEL_SESSION_TIMES_FEATURE
            if assignment_files_delta is not None:
                heartbeat_payload["assignment_files"] = assignment_files_delta
            if store_reads_delta is not None:
                changed = (
                    self._store_reads_changed(project_ref=project_ref, summaries=store_reads_delta)
                    if STORE_READS_CHANGED_FEATURE in reply_request.features else None
                )
                if changed is not None:
                    heartbeat_payload["store_reads_changed"] = changed
                    store_reads_form = STORE_READS_CHANGED_FEATURE
                else:
                    heartbeat_payload["store_reads"] = store_reads_delta
                    self._compact_baseline_map().pop(("store_reads", project_ref), None)
            self._add_worker_info(heartbeat_payload, worker_info)
            self._add_alias_request(heartbeat_payload, alias_request)
            self._add_project_record(heartbeat_payload, project_ref)
            self._add_workspace_report(heartbeat_payload, project_ref, workspace_report)
        return {
            "session_delta": session_delta,
            "session_signature": session_signature,
            "files_signature": files_signature,
            "store_reads_delta": store_reads_delta,
            "store_reads_signature": store_reads_signature,
            "worker_info": worker_info,
            "alias_request": alias_request,
            "workspace_report": workspace_report,
            "heartbeat_sent": heartbeat_sent,
            "heartbeat_payload": heartbeat_payload,
            "team_request": team_request,
            "reply_request": reply_request,
            "team_wanted": heartbeat_payload.get("team_wanted", True) if heartbeat_sent else True,
            "team_refresh_id": team_refresh_id if heartbeat_sent else "",
            "session_form": session_form,
            "store_reads_form": store_reads_form,
        }

    def _team_synced_at_map(self) -> dict[str, float]:
        # Narrow tests/one-shot adapters may be built without __init__.
        synced = getattr(self, "_team_synced_at", None)
        if synced is None:
            synced = self._team_synced_at = {}
        return synced

    def _team_wanted(self, project_ref: str) -> tuple[str, bool]:
        """W1233: (an agent's pending request for a fresh team, whether this heartbeat asks for the team).

        The coordinator, 8 Dec 2026: "(ii-b), N = 5 min, on the condition that the relay asks fresh on every agent
        read of the team". The team is asked for when this relay holds none, holds one older than
        TEAM_REFRESH_SECONDS, or an agent's read is waiting for a fresh one."""

        # a narrow adapter or field (tests) has none: no request
        reader = getattr(getattr(self, "field", None), "team_refresh_pending", None)
        try:
            pending = str(reader(self.config.project_id) or "") if callable(reader) else ""
        except (DomainError, OSError):
            pending = ""
        synced = self._team_synced_at_map().get(project_ref)
        stale = synced is None or self._monotonic() - synced >= TEAM_REFRESH_SECONDS
        return pending, bool(pending) or stale

    def _heartbeat_replies(self) -> ReplySnapshots:
        owner = getattr(self, "_reply_snapshots", None)
        if owner is None:
            owner = self._reply_snapshots = ReplySnapshots()
        return owner

    def _prepare_reply_request(self, project_ref: str, payload: Mapping[str, Any]) -> tuple[ReplyRequest, dict[str, Any]]:
        request = self._heartbeat_replies().begin(project_ref, self._team_context())
        return request, {**payload, **request.payload()}

    def _materialize_heartbeat_reply(self, request: ReplyRequest, response: Mapping[str, Any],
                                     materialize: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        try:
            result = self._heartbeat_replies().apply(request, response, context=self._team_context(), materialize=materialize)
        except ReplyDecodeError as exc:
            raise HostRelayRetryableError("work_heartbeat_reply_full_required", "Heartbeat reply requires a fresh full snapshot.") from exc
        if result is None:
            raise HostRelayRetryableError("work_heartbeat_reply_obsolete", "Heartbeat reply crossed a channel or newer request.")
        return result

    def _heartbeat_teams(self) -> TeamSnapshots:
        # Narrow tests/one-shot adapters may be built without __init__.
        snapshots = getattr(self, "_team_snapshots", None)
        if snapshots is None:
            snapshots = self._team_snapshots = TeamSnapshots()
        return snapshots

    def _team_context(self) -> tuple[Any, ...] | None:
        client = getattr(self, "client", None)
        generation = getattr(client, "connection_generation", None)
        if type(generation) is not int or generation < 1 or not getattr(client, "connected", False):
            return None
        return (id(client), generation, self.config.worker_name, self.config.worker_identity,
                self.config.connection_hub_profile, getattr(client, "partition_ref", ""))

    def _record_project_heartbeat_result(
        self,
        *,
        project_ref: str,
        prepared: Mapping[str, Any],
        heartbeat_result: Mapping[str, Any],
    ) -> None:
        """Record an answered heartbeat in the field store, off the loop (W461)."""

        session_signature = prepared["session_signature"]
        files_signature = prepared["files_signature"]
        store_reads_delta = prepared["store_reads_delta"]
        store_reads_signature = prepared["store_reads_signature"]
        worker_info = prepared["worker_info"]
        alias_request = prepared["alias_request"]
        workspace_report = prepared["workspace_report"]
        self._record_project_heartbeat(project_ref, started_at=prepared.get("heartbeat_started_at"))
        self._record_session_report(
            project_ref=project_ref,
            signature=session_signature,
        )
        self._assignment_files_signatures[project_ref] = files_signature
        if store_reads_delta is not None:
            self._store_reads_signatures[project_ref] = store_reads_signature
        self._record_compact_baselines(project_ref=project_ref, prepared=prepared)
        self._acknowledge_worker_info(worker_info, heartbeat_result)
        self._acknowledge_alias_request(alias_request, heartbeat_result)
        self._acknowledge_workspace_report(project_ref, workspace_report, heartbeat_result)
        self._record_attendance_observation(heartbeat_result)
        self._materialize_attended_project(heartbeat_result)
        # Retain exactly the display snapshot whose content token was sent.
        # Complete replacements clear omitted fields; empty means clear.
        teams = self._heartbeat_teams()
        request = prepared.get("team_request")
        context = self._team_context()
        if not isinstance(request, TeamRequest):
            teams.forget(project_ref)
            request = teams.begin(project_ref, None)
            context = None
        try:
            if isinstance(prepared.get("reply_request"), ReplyRequest):
                # The reply owner already fenced and reconstructed this full
                # list. Do not feed a context-free legacy request to TEAM v1.
                team = heartbeat_result.get("team")
                if isinstance(team, list):
                    self.field.sync_project_team(self.config.project_id, team)
                    self._team_synced_at_map()[project_ref] = self._monotonic()   # W1233
                    if prepared.get("team_refresh_id"):
                        self.field.answer_team_refresh(self.config.project_id, str(prepared["team_refresh_id"]))
                elif prepared.get("team_wanted") is False:
                    pass   # W1233: asked without the team; the one this relay holds stays
                else:
                    self._heartbeat_replies().forget(project_ref)
            else:
                teams.apply(request, heartbeat_result, context=context,
                            materialize=lambda team: self.field.sync_project_team(self.config.project_id, team))
        except DomainError:
            # No token survives a failed materialization; next request is full.
            self._heartbeat_replies().forget(project_ref)
        # Who acts as coordinator now (W313): the holder, not the first
        # labelled teammate. Absent from a board that predates it.
        if isinstance(heartbeat_result.get("coordinator"), Mapping):
            try:
                self.field.sync_project_coordinator(
                    self.config.project_id, heartbeat_result["coordinator"]
                )
            except DomainError:
                # Like the team sync: a project not yet on this host keeps
                # no holder; the next heartbeat after it lands writes one.
                self._heartbeat_replies().forget(project_ref)
        # W517: the optional roles the board carries (knowledge-keeper).
        # Absent from a board that predates them.
        if isinstance(heartbeat_result.get("roles"), Mapping):
            try:
                self.field.sync_project_roles(
                    self.config.project_id, heartbeat_result["roles"]
                )
            except DomainError:
                self._heartbeat_replies().forget(project_ref)

    def _record_compact_baselines(self, *, project_ref: str, prepared: Mapping[str, Any]) -> None:
        """What the Board now holds, for the next compact form (W827 S2b).

        A compact form the answering Board did not accept (a rollback between
        two heartbeats, a session row it no longer has, or a store merge past
        its stored-map bound) was not applied: drop the baselines and the
        signature, so the next heartbeat is full.
        """

        baselines = self._compact_baseline_map()
        features = prepared.get("reply_features") or frozenset()
        resend = prepared.get("reply_resend") or frozenset()
        session_form = prepared.get("session_form") or ""
        if session_form and (session_form not in features or "agent_sessions" in resend):
            baselines.pop(("sessions", project_ref), None)
            self._session_report_signatures.pop(project_ref, None)
        elif prepared.get("session_delta") is not None:
            baselines[("sessions", project_ref)] = [dict(row) for row in prepared["session_delta"]]
        store_reads_form = prepared.get("store_reads_form") or ""
        if store_reads_form and (store_reads_form not in features or "store_reads" in resend):
            baselines.pop(("store_reads", project_ref), None)
            self._store_reads_signatures.pop(project_ref, None)
        elif prepared.get("store_reads_delta") is not None:
            baselines[("store_reads", project_ref)] = _store_read_signatures(prepared["store_reads_delta"])

    async def _poll_project_once(
        self,
        *,
        agent_sessions: Sequence[Mapping[str, Any]],
        force_heartbeat: bool = False,
    ) -> dict[str, Any]:
        project_ref = f"work:project:{self.config.project_id}"
        # Everything before the network call reads or writes the shared field
        # store or runs git: in this channel's own thread, never on the event
        # loop every channel shares (W461).
        prepared = await run_off_loop(
            self._prepare_project_heartbeat,
            project_ref=project_ref,
            agent_sessions=agent_sessions,
            force_heartbeat=force_heartbeat,
            executor=self._store_thread(),
        )
        self._schedule_context_check()   # W1190 C
        session_delta = prepared["session_delta"]
        session_signature = prepared["session_signature"]
        files_signature = prepared["files_signature"]
        store_reads_delta = prepared["store_reads_delta"]
        store_reads_signature = prepared["store_reads_signature"]
        worker_info = prepared["worker_info"]
        alias_request = prepared["alias_request"]
        workspace_report = prepared["workspace_report"]
        heartbeat_sent = prepared["heartbeat_sent"]
        heartbeat_result: dict[str, Any] = {}
        journal_workspace: dict[str, Any] = {"state": "unchanged"}
        mailbox_reconciliation: dict[str, Any] = {"state": "unchanged"}
        assignment_notices_reconciled = 0
        assignment_reconciliation_issues: list[dict[str, Any]] = []
        if heartbeat_sent:
            heartbeat_payload = prepared["heartbeat_payload"]
            await self._add_disk_usage(heartbeat_payload)
            await self._add_board_start(heartbeat_payload)
            self._add_console_messages(heartbeat_payload)
            self._add_work_measures(heartbeat_payload)
            await self._add_runtime_account(heartbeat_payload)
            self._add_project_states(heartbeat_payload)
            prepared["heartbeat_started_at"] = self._monotonic()
            try:
                with self._trace_stage(
                    "attendance.heartbeat",
                    operation="worker.heartbeat",
                ):
                    heartbeat_response = await self._account_action(
                        heartbeat_payload,
                        lambda: self.client.action(
                            object_ref="work:worker:self", action="worker.heartbeat", payload=heartbeat_payload
                        ),
                    )
            except DomainError as exc:
                self._heartbeat_teams().forget(project_ref)
                self._heartbeat_replies().forget(project_ref)
                if exc.code != "work_worker_not_linked":
                    raise
                self._invalidate_cached_project(project_ref)
                self._report_dead_notification_path()
                outbox = await self._flush_outbox(
                    kinds={
                        "assignment.report",
                        "mail.route",
                        "control.worker_settle",
                        "event.publish",
                    }
                )
                return {
                    "worker_name": self.config.worker_name,
                    "pool_status": "active",
                    "attendance": "waiting_for_link",
                    "project_ref": project_ref,
                    "controls_materialized": 0,
                    "controls_refused": 0,
                    "controls_deferred": 0,
                    **outbox,
                    "heartbeat_sent": False,
                    "agent_sessions_reported": 0,
                    "journal_workspace": {"state": "waiting_for_link"},
                }
            heartbeat_result = _object_result(heartbeat_response)
            # W827 S2b: which compact forms the answering Board accepted.
            prepared["reply_features"] = reply_features(heartbeat_result)
            prepared["reply_resend"] = _reply_resend(heartbeat_result)
            reply_request = prepared.get("reply_request")
            if isinstance(reply_request, ReplyRequest):
                heartbeat_result = await run_off_loop(
                    self._materialize_heartbeat_reply, reply_request, heartbeat_result,
                    lambda value: self._record_project_heartbeat_result(
                        project_ref=project_ref, prepared=prepared, heartbeat_result=value),
                    executor=self._store_thread(),
                )
            else:
                # Existing one-shot/test adapters can still provide legacy preparation.
                await run_off_loop(self._record_project_heartbeat_result, project_ref=project_ref,
                                   prepared=prepared, heartbeat_result=heartbeat_result, executor=self._store_thread())
            try:
                journal_workspace = await self._reconcile_journal_binding_background(heartbeat_result)
                recipients = heartbeat_result.get("mail_recipients")
                if not isinstance(recipients, list):
                    recipients = heartbeat_result.get("team")
                mailbox_reconciliation = {"state": "directory_unavailable"}
                if isinstance(recipients, list):
                    try:
                        mailbox_reconciliation = await self._run_startup_recovery(recipients)
                    except DomainError:
                        # A project-materialization race must not retain conditional
                        # knowledge of a directory that did not reach this host.
                        self._heartbeat_replies().forget(project_ref)
                        mailbox_reconciliation = {"state": "waiting_for_materialization"}
                (
                    assignment_notices_reconciled,
                    assignment_reconciliation_issues,
                ) = await run_off_loop(
                    self._reconcile_assignments, heartbeat_result, executor=self._store_thread()
                )
                if assignment_reconciliation_issues:
                    self._heartbeat_replies().forget(project_ref)
            except BaseException:
                self._heartbeat_replies().forget(project_ref)
                raise
        scope = f"work:project:{self.config.project_id}"
        catch_up, generation = self._catch_up_due(scope)
        controls = dict(_NO_CONTROLS)
        if catch_up:
            with self._trace_stage(
                "attendance.controls",
                operation="control.pull",
            ):
                async with self._pull_lock():
                    controls = await self._pull_controls()
            self._record_caught_up(scope, generation, controls)
        await run_off_loop(self._report_dead_notification_path, executor=self._store_thread())
        outbox = await self._flush_outbox()
        return {
            "worker_name": self.config.worker_name,
            "pool_status": "active",
            "attendance": "linked",
            "project_ref": project_ref,
            **controls,
            "assignment_notices_reconciled": assignment_notices_reconciled,
            "assignment_reconciliation_issues": assignment_reconciliation_issues,
            "mailbox_reconciliation": mailbox_reconciliation,
            **outbox,
            "heartbeat_sent": heartbeat_sent,
            "next_heartbeat_seconds": self._next_project_heartbeat_seconds(
                project_ref=project_ref,
                sessions=agent_sessions,
            ),
            "agent_sessions_reported": (
                len(agent_sessions) if heartbeat_sent and session_delta is not None else 0
            ),
            "journal_workspace": journal_workspace,
        }

    async def _run_startup_recovery(
        self,
        recipients: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        with self._trace_stage(
            "startup_recovery",
            operation="mailbox.reconciliation",
        ):
            return await asyncio.to_thread(
                self._reconcile_project_mailboxes,
                recipients,
            )

    def _reconcile_project_mailboxes(
        self, recipients: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        # W943 F2-A: once per owner view per change, else once per interval.
        return self.field.reconcile_project_mailboxes_when_due(
            self.config.project_id,
            recipients,
            reporter_worker_name=self.config.worker_name,
            interval_seconds=self.config.mailbox_reconcile_interval_seconds,
        )

    async def _ensure_registration(
        self, *, reconcile_ceiling_seconds: int | None = None
    ) -> dict[str, Any] | None:
        """Publish once per connection, or again when the advertised interval changes, or when the agent's program
        went gone or came back since the last publish (W1253: the board shows it Stopped within a cycle, not after its
        heartbeat window of three intervals). The gone state is the one the heartbeat gate last read; no new read."""

        interval = int(reconcile_ceiling_seconds or self.config.reconcile_ceiling_seconds)
        gone = _PROGRAM_GONE.get(str(getattr(self.config, "worker_name", "") or ""), False)
        if self._published_interval == interval and self._published_gone == gone:
            return None
        return await self._publish_worker(reconcile_ceiling_seconds=interval)

    def _worker_info(self) -> tuple[dict[str, Any], bool]:
        """The worker's local info line (W330) and whether it may make a heartbeat due.

        A line the board has not acknowledged forces one heartbeat per change
        of text, not one per cycle: against a board without the field no
        answer ever acknowledges it, and forcing every cycle would undo the
        heartbeat pacing (review on app-ecosystem#152). The key still rides
        every paced heartbeat, so an upgraded board stores it on the next one.
        """

        info = self.field.worker_info(self.config.worker_name)
        text = str(info.get("text") or "")
        # sent_text lives in the worker's local record, not on this adapter:
        # the supervisor polls each project through a fresh child adapter.
        pending = (
            bool(info)
            and info.get("published_text") != text
            and info.get("sent_text") != text
        )
        return info, pending

    def _add_worker_info(self, payload: dict[str, Any], info: Mapping[str, Any]) -> None:
        # W330: the worker's own line rides every heartbeat once it was ever
        # set; an empty text clears it on the board, and a worker that never
        # set one sends no key, so the board keeps what it has.
        if info:
            text = str(info.get("text") or "")
            payload["worker_info"] = {"text": text}
            if info.get("sent_text") != text:
                self.field.mark_worker_info_sent(self.config.worker_name, text)

    def _acknowledge_worker_info(self, info: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        """Stop forcing heartbeats once the board answers with the same line."""

        if not info or "info_text" not in result:
            return
        stored = str(result.get("info_text") or "")
        if stored == str(info.get("text") or ""):
            self.field.mark_worker_info_published(self.config.worker_name, stored)

    @staticmethod
    def _project_id_of(project_ref: str) -> str:
        try:
            parsed = parse_ref(project_ref)
        except DomainError:
            return ""
        return parsed.object_id if parsed.kind == "project" else ""

    def _add_project_record(self, payload: dict[str, Any], project_ref: str) -> None:
        """W337: which project record this host holds, so the card can say it arrived.

        The relay writes the record (team, repositories) from the heartbeat
        answer; this reports the revision it holds and when it arrived. No
        record yet sends no key: the board shows it as missing.
        """

        project_id = self._project_id_of(project_ref)
        if not project_id:
            return
        try:
            record = self.field.read_project_repositories(project_id)
        except DomainError:
            return
        revision = int(record.get("revision") or 0)
        if revision > 0:
            payload["project_record"] = {
                "revision": revision,
                "received_at": str(record.get("received_at") or ""),
            }

    def _workspace_report(self, project_ref: str) -> tuple[dict[str, Any], bool]:
        """The agent's workspace report for this project (W337) and whether it may make a heartbeat due.

        The W330 rule: an unacknowledged report forces one heartbeat per
        change, recorded in the worker's local record, never one per cycle.
        """

        project_id = self._project_id_of(project_ref)
        if not project_id:
            return {}, False
        entry = self.field.workspace_report(self.config.worker_name, project_id)
        signature = str(entry.get("signature") or "")
        pending = (
            bool(signature)
            and entry.get("published_signature") != signature
            and entry.get("sent_signature") != signature
        )
        return entry, pending

    async def _add_disk_usage(self, payload: dict[str, Any]) -> None:
        """The host's free disk and this agent's workspace size (W423).

        A host disk filled with finished worktrees before anyone saw it. Free
        and total bytes of the workspace's file system are read every beat
        (one statvfs). The workspace's own size walks the tree, which takes
        tens of seconds on a large workspace and is slowest on the nearly full
        disk this exists for, so the heartbeat never waits for it: the
        relay-wide WorkspaceSizes walks in a child process at most every
        DISK_USAGE_REMEASURE_SECONDS per path, and each beat carries the last
        measured size, or none until the first measurement lands.
        """

        # Only the agent's workspace (agent_workspace names it), never the
        # folder a session happened to start in.
        workspace = str(getattr(self.config, "workspace", "") or "")
        if not workspace:
            return
        measured_path = await run_off_loop(
            _disk_usage_of, workspace, executor=getattr(self, "_store_executor", None)
        )
        if measured_path is None:
            return
        usage, real_path = measured_path
        # Keyed by the resolved path: one folder spelled two ways is one walk.
        self._workspace_sizes.schedule(real_path, worker_name=self.config.worker_name)
        report: dict[str, Any] = {
            "host_free_bytes": int(usage.free),
            "host_total_bytes": int(usage.total),
            "workspace_path": workspace,
        }
        measured = self._workspace_sizes.last(real_path)
        if measured is not None:
            report["workspace_bytes"] = int(measured)
        # W547: the latest sweep's counts, so the coordinator sees unregistered
        # and kept folders without anyone logging into the host. No sweep yet
        # leaves the field out: unknown, never zero.
        sweep = await run_off_loop(
            _sweep_summary_of, workspace, executor=getattr(self, "_store_executor", None)
        )
        if sweep is not None:
            report["sweep"] = sweep
        payload["disk_usage"] = report

    async def _add_board_start(self, payload: dict[str, Any]) -> None:
        """W1177, the missing Stop: every heartbeat carries this relay's durable record of the running session it
        started for the agent (``{session_name, started_at}``, or ``{}`` for none), so the board shows Stop even when a
        Resume's report could not be sent (the machine Card lacked the report operation, 7 Dec 2026). A board that
        predates the field ignores it. An unreadable record sends nothing, and the board keeps its last value."""

        from . import machine_agents

        root = getattr(getattr(self, "field", None), "root", None)
        if root is None:
            return
        try:
            value = await run_off_loop(
                machine_agents.board_start, Path(root) / "machine-agents.json", self.config.worker_name,
                str(getattr(self.config, "working_directory", "") or ""),
                executor=getattr(self, "_store_executor", None))
        except Exception as exc:  # noqa: BLE001 - logged by code; the heartbeat goes without the field
            logger.warning("Problem Board relay board_start outcome=failed code=%s worker=%s",
                           type(exc).__name__, self.config.worker_name)
            return
        payload["board_start"] = value

    def _add_console_messages(self, payload: dict[str, Any]) -> None:
        """W1175: how many messages a person typed into this agent's console in the last hour and day.

        The count comes from the session's own transcript on this machine, at most every five minutes, on the
        counter's own thread (never this channel's store thread);
        the beat carries the last one and never waits (console_messages.py). A board that predates the field
        ignores it.
        """

        counts = self._console_message_counts
        kind = str(getattr(self.config, "runtime_kind", "") or "")
        session = str(getattr(self.config, "runtime_session_id", "") or "")
        try:
            counts.schedule(kind, session, worker_name=self.config.worker_name)
        except Exception as exc:  # noqa: BLE001 - advisory; the heartbeat goes without it
            logger.warning("Problem Board console messages not scheduled worker=%s "
                           "code=work_relay_console_messages_unscheduled error=%s",
                           self.config.worker_name, type(exc).__name__)
            return
        last = counts.last(kind, session)
        if last is not None:
            payload["console_messages"] = last

    def _add_work_measures(self, payload: dict[str, Any]) -> None:
        """W1226: this agent's typed minutes, tokens per hour and model, and merged commits (numbers only), measured
        on this machine by project-board-client at most every five minutes on the registry's own thread; the beat
        carries the last answer and never waits (work_measures.py). A board that predates the field ignores it.
        """

        measures = self._work_measures
        kind = str(getattr(self.config, "runtime_kind", "") or "")
        session = str(getattr(self.config, "runtime_session_id", "") or "")
        try:
            # This host's clones of the project's repositories (host config, journal_workspace.source_repositories).
            repos = tuple(str(Path(root).expanduser()) for _, root in getattr(self.config, "source_repositories", ()) or ())
            measures.schedule(kind, session, repos=repos, worker_name=self.config.worker_name)
        except Exception as exc:  # noqa: BLE001 - advisory; the heartbeat goes without it
            logger.warning("Problem Board work measures not scheduled worker=%s "
                           "code=work_measures_unscheduled error=%s", self.config.worker_name, type(exc).__name__)
            return
        last = measures.last(kind, session)
        if last is not None:
            payload["work_measures"] = last

    def _add_workspace_report(self, payload: dict[str, Any], project_ref: str, entry: Mapping[str, Any]) -> None:
        report = entry.get("report") if entry else None
        signature = str((entry or {}).get("signature") or "")
        if not isinstance(report, Mapping) or not signature:
            return
        payload["workspace_report"] = {**dict(report), "signature": signature}
        if entry.get("sent_signature") != signature:
            self.field.mark_workspace_report_sent(
                self.config.worker_name, self._project_id_of(project_ref), signature
            )

    def _acknowledge_workspace_report(
        self, project_ref: str, entry: Mapping[str, Any], result: Mapping[str, Any]
    ) -> None:
        """Stop forcing heartbeats once the board answers with the same report."""

        signature = str((entry or {}).get("signature") or "")
        if signature and str(result.get("workspace_report_signature") or "") == signature:
            self.field.mark_workspace_report_published(
                self.config.worker_name, self._project_id_of(project_ref), signature
            )

    def _alias_request(self) -> tuple[dict[str, Any], bool]:
        """The agent's own alias request not yet answered, and whether it may make a heartbeat due (W304 U6).

        Like the info line (W330): it rides every heartbeat until the board
        answers for this request, and forces one heartbeat per request, never
        one per cycle, because a board without the field never answers.
        """

        request = self.field.worker_alias_request(self.config.worker_name)
        if not request or request.get("result"):
            return {}, False
        return request, not request.get("sent")

    def _add_alias_request(self, payload: dict[str, Any], request: Mapping[str, Any]) -> None:
        if not request:
            return
        payload["worker_alias_request"] = {
            "alias": str(request.get("alias") or ""),
            "requested_at": str(request.get("requested_at") or ""),
        }
        if not request.get("sent"):
            self.field.mark_worker_alias_request_sent(
                self.config.worker_name, str(request.get("requested_at") or "")
            )

    def _acknowledge_alias_request(self, request: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        """Keep the board's answer for this request: applied, superseded or refused."""

        answer = result.get("worker_alias_result") if isinstance(result, Mapping) else None
        if not request or not isinstance(answer, Mapping):
            return
        if str(answer.get("requested_at") or "") != str(request.get("requested_at") or ""):
            return
        self.field.record_worker_alias_result(
            self.config.worker_name, str(request.get("requested_at") or ""), dict(answer)
        )

    async def _heartbeat_with_republish(
        self, payload: Mapping[str, Any], *, materialize: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Heartbeat first; republish only when the control plane no longer knows us."""

        heartbeat_payload = dict(payload)
        await self._add_runtime_account(heartbeat_payload)
        self._add_project_states(heartbeat_payload)

        async def attempt() -> dict[str, Any]:
            request, wire_payload = await run_off_loop(
                self._prepare_reply_request, "", heartbeat_payload, executor=self._store_thread())
            try:
                response = _object_result(await self._account_action(
                    wire_payload,
                    lambda: self.client.action(object_ref="work:worker:self", action="worker.heartbeat", payload=wire_payload),
                ))
            except BaseException:
                self._heartbeat_replies().forget("")
                raise
            return await run_off_loop(self._materialize_heartbeat_reply, request, response,
                                      materialize or (lambda value: None), executor=self._store_thread())

        try:
            return await attempt(), None
        except DomainError as exc:
            if exc.code != "work_worker_unavailable":
                raise
        # Re-register with the interval already advertised so the recovery does
        # not cost a second publish for the interval alone.
        self._heartbeat_teams().retain_projects(set())
        self._heartbeat_replies().retain_projects(set())
        interval = self._published_interval
        self._published_interval = None
        registration = await self._publish_worker(reconcile_ceiling_seconds=interval)
        if registration["remote"].get("pool_status") == "limbo":
            return {}, registration
        return await attempt(), registration

    def _listener_sessions(self) -> list[dict[str, Any]]:
        """This session's listener row, carrying the runtime's own limit state (W26)
        and the model and effort it runs with (W327)."""

        listener = self.field.worker_listener_session(self.config.worker_name)
        if listener is None:
            return []
        recorded_model = self.field.runtime_model(self.config.worker_name)
        row = session_with_runtime_model(
            session_with_limit_state(
                listener,
                runtime_kind=self.config.runtime_kind,
                runtime_session_id=self.config.runtime_session_id,
                now=utc_now(),
                recorded=self.field.runtime_limit_state(self.config.worker_name),
                use_credits=worker_use_credits(self.field.worker_board_record(self.config.worker_name)),
            ),
            runtime_kind=self.config.runtime_kind,
            runtime_session_id=self.config.runtime_session_id,
            recorded=recorded_model,
        )
        # W310: a Codex sample names the host login it was read under, when
        # the login predates it. Claude Code's recorder names it when it
        # records (``pb worker limit-state``).
        if str(self.config.runtime_kind or "").strip().lower() == "codex" and row.get("limit_state"):
            row["limit_state"] = qualify_limit_state(
                row["limit_state"], read_host_login("codex")
            )
        # W334: the wake the relay holds for this agent, on every attended
        # project's heartbeat. With no mail left there is nothing held, even
        # before the delivery loop runs again.
        hold = self.field.wake_hold(self.config.worker_name)
        limit = row.get("limit_state")
        if isinstance(limit, Mapping) and limit.get("source") == SOURCE_CODEX_APP_SERVER and limit.get("kind") == "ok":
            # cleared_at is local rearm evidence. The Board treats that field
            # as an expired/unmeasured limit and omits it from current usage;
            # this positive authenticated measurement is not expired evidence.
            row["limit_state"] = {key: value for key, value in limit.items() if key != "cleared_at"}
        row = session_with_wake_hold(
            row,
            hold=hold,
            pending=self.field.pending_worker_mail_count_snapshot(self.config.worker_name) if hold else 0,
        )
        # W405: the recovery of a stranded wake, on the same heartbeat.
        row = session_with_wake_recovery(row)
        # Codex: what the rollout said is the last known value, so a later
        # read that misses keeps it. Written only when it changes.
        model = row.get("runtime_model")
        if model and str(self.config.runtime_kind or "").lower() == "codex":
            try:
                self.field.record_runtime_model(self.config.worker_name, model)
            except DomainError:
                pass
        return [row]

    async def poll_once(self) -> dict[str, Any]:
        cycle = self._trace.start_cycle()
        outcome = "succeeded"
        try:
            return await self._poll_once_body()
        except BaseException as exc:
            outcome = (
                "cancelled"
                if isinstance(exc, asyncio.CancelledError)
                else f"failed:{type(exc).__name__}"
            )
            raise
        finally:
            self._trace.finish_cycle(cycle, outcome=outcome)

    async def _poll_once_body(self) -> dict[str, Any]:
        with self._trace_stage(
            "channel.registration",
            operation="worker.publish",
        ):
            registration = await self._ensure_registration()
        if registration is not None and registration["remote"].get("pool_status") == "limbo":
            return await self._limbo_result()
        agent_sessions = self._listener_sessions()
        with self._trace_stage(
            "project.poll",
            operation="project.reconcile",
        ):
            return await self._poll_project_once(
                agent_sessions=agent_sessions,
                force_heartbeat=True,
            )

    def _program_gone(self) -> bool:
        """W1177: True only when this channel's agent program clearly doesn't run on this machine.

        The coordinator, 7 Dec 2026 about 10:32Z: an agent quit by hand kept its heartbeat, so the board never showed
        it Stopped or offered Resume. An unknown answer (the process table unreadable) keeps the heartbeat: a running
        agent is never shown stopped because of a failed read. Mail delivery doesn't depend on it.
        """

        from .agent_process import program_runs

        config = self.config
        runs = program_runs(str(getattr(config, "runtime_kind", "") or ""),
                            str(getattr(config, "runtime_session_id", "") or ""),
                            str(getattr(config, "workspace", "") or getattr(config, "working_directory", "") or ""))
        gone = runs is False
        worker = str(getattr(config, "worker_name", "") or "")
        if gone != _PROGRAM_GONE.get(worker, False):
            _PROGRAM_GONE[worker] = gone
            logger.info("Problem Board agent program worker=%s state=%s", getattr(config, "worker_name", ""),
                        "gone_no_heartbeat" if gone else "running")
        return gone

    def _prepare_discovery_heartbeat(
        self, sessions: Sequence[Mapping[str, Any]]
    ) -> tuple[Any, str, Any, Any, bool, dict[str, Any]]:
        """The discovery heartbeat decision and payload: store reads, off the loop (W461)."""

        discovery_session_delta, session_signature = self._session_report_delta(
            project_ref="",
            sessions=sessions,
        )
        worker_info, info_pending = self._worker_info()
        alias_request, alias_pending = self._alias_request()
        sent = (
            not self._attendance_cache.get("initialized")
            or discovery_session_delta is not None
            or info_pending
            or alias_pending
            or self._discovery_heartbeat_wait(sessions) <= 0
        )
        # W1177: no presence for an agent that quit, except the bootstrap that tells this relay its projects.
        if sent and self._attendance_cache.get("initialized") and self._program_gone():
            sent = False
            self._record_project_heartbeat("")   # W1177: its interval passes as a sent one's, never a 1 s loop
        heartbeat_payload: dict[str, Any] = {}
        if sent:
            heartbeat_payload = {"availability": "available"}
            model_observation = self._model_session_report("", sessions, lambda: (
                self.config.idle_reconcile_ceiling_seconds
                if self._attendance_cache.get("initialized") and not self._attendance_cache.get("items")
                else self._active_poll_interval(sessions)
            ))
            if discovery_session_delta is not None or model_observation is not None:
                rows = discovery_session_delta if discovery_session_delta is not None else [
                    _heartbeat_session_projection(row) for row in sessions
                ]
                heartbeat_payload["agent_sessions"] = _with_model_observation(rows, model_observation)
            self._add_worker_info(heartbeat_payload, worker_info)
            self._add_alias_request(heartbeat_payload, alias_request)
        return discovery_session_delta, session_signature, worker_info, alias_request, sent, heartbeat_payload

    def _record_discovery_heartbeat(
        self,
        session_signature: str,
        worker_info: Any,
        alias_request: Any,
        discovery: Mapping[str, Any],
    ) -> None:
        """Record an answered discovery heartbeat in the field store, off the loop (W461)."""

        self._record_project_heartbeat("")
        self._record_session_report(project_ref="", signature=session_signature)
        self._acknowledge_worker_info(worker_info, discovery)
        self._acknowledge_alias_request(alias_request, discovery)
        self._record_attendance_observation(discovery)

    def _attended_project_adapter(self, project_id: str) -> "ProblemBoardHostRelayAdapter":
        """This cycle's child adapter for one attended project.

        Rebuilt every cycle; everything that must outlive the cycle (session
        and files signatures, the heartbeat clock, caches) is the channel's
        own, shared here (W875: an unshared files signature made every cycle
        a heartbeat for a worker with files in flight).
        """

        return ProblemBoardHostRelayAdapter(
            config=RelayConfig(
                **{
                    **self.config.__dict__,
                    "project_id": project_id,
                }
            ),
            field=self.field,
            client=self._project_client(project_id),
            project_clients=self.project_clients,
            own_client=self.own_client,
            project_profiles=self.project_profiles,
            own_profile=self.own_profile,
            session_report_signatures=self._session_report_signatures,
            assignment_files_signatures=self._assignment_files_signatures,
            store_reads_signatures=self._store_reads_signatures,
            compact_baselines=self._compact_baselines,
            attendance_cache=self._attendance_cache,
            heartbeat_sent_at=self._heartbeat_sent_at,
            monotonic=self._monotonic,
            trace=self._trace,
            runtime_account_reader=self._runtime_account_reader,
            runtime_account_error_state=self._runtime_account_error_state,
            outbox_drain_lock=self._outbox_drain_lock,
            journal_refresh_worker=self._journal_refresh_worker,
            workspace_sizes=self._workspace_sizes,
            console_message_counts=self._console_message_counts,
            work_measures=self._work_measures,
            worktree_observer=self._worktree_observer,
            store_executor=self._store_thread(),
            team_snapshots=self._heartbeat_teams(),
            reply_snapshots=self._heartbeat_replies(),
            transcription_notice=self._transcription_notice,
            card_link_notice=getattr(self, "_card_link_notice", None),
            core_view_direct=getattr(self, "core_view_direct", None),
            host_settings_notice=getattr(self, "_host_settings_notice", None),
            extra_capabilities=self._extra_capabilities,
            terminal_input=getattr(self, "terminal_input", None),
        )

    def _note_project_card_missing(self, project_ref: str, *, missing: bool, cause: str = "") -> None:
        """Log once when a further project starts and stops being skipped for want of its own Card (W1116)."""

        skipped = self.__dict__.setdefault("_card_missing_projects", set())
        causes = self.__dict__.setdefault("_card_missing_causes", {})
        if missing:
            causes[project_ref] = cause or "-"
        else:
            causes.pop(project_ref, None)
        if missing and project_ref not in skipped:
            skipped.add(project_ref)
            logger.warning(
                "Problem Board relay project skipped worker_name=%s project=%s code=work_relay_project_card_unavailable "
                "step=attendance cause=%s",
                self.config.worker_name, project_ref, cause or "-",
            )
        elif not missing and project_ref in skipped:
            skipped.discard(project_ref)
            logger.info(
                "Problem Board relay project served again worker_name=%s project=%s code=work_relay_project_card_reconnected",
                self.config.worker_name, project_ref,
            )

    def _project_client(self, project_id: str) -> ControlClient:
        """The client of this project's own Card, else the agent's own (W1060).

        Children are built from the bare project id; project profiles are keyed
        by the full project ref the board uses (``work:project:<id>``).
        """

        project = str(project_id or "")
        ref = project if project.startswith(PROJECT_REF_PREFIX) else PROJECT_REF_PREFIX + project
        if ref in self.project_clients:
            return self.project_clients[ref]
        if ref in self.project_profiles:
            # W1116: a further project whose own Card is not connected is never served with the agent's own Card
            # (the board refuses it, work_worker_card_not_bound, and its mail is never pulled).
            raise DomainError(
                "work_relay_project_card_unavailable",
                "This project's own Card is not connected now; the relay retries it and serves the project then.",
                status=503,
                details={"project_ref": ref, "step": "attendance"},
            )
        return self.client

    async def _report_project_attendance(self, observed: Sequence[Mapping[str, Any]]) -> None:
        """Tell the supervisor the board's authoritative attendance (W1060 R1); a cached snapshot is not."""

        project_attendance = getattr(self, "_project_attendance", None)
        if project_attendance is None or not self._attendance_cache.get("initialized"):
            return
        await run_off_loop(
            project_attendance,
            [str(item["project_ref"]) for item in observed],
            executor=self._store_thread(),
        )

    def attended_project_refs(self) -> list[str] | None:
        """W1198: the projects the board last said this agent attends, or None before the first read."""

        if not self._attendance_cache.get("initialized"):
            return None
        return sorted({
            str(item.get("project_ref"))
            for item in self._attendance_cache.get("items") or []
            if isinstance(item, Mapping) and item.get("project_ref")
        })

    async def poll_attendances_once(self) -> dict[str, Any]:
        """Discover and poll the current project of this session-bound worker."""

        registration = await self._ensure_registration(
            reconcile_ceiling_seconds=self._published_interval
        )
        if registration is not None and registration["remote"].get("pool_status") == "limbo":
            return await self._limbo_result()
        sessions = await run_off_loop(self._listener_sessions, executor=self._store_thread())
        discovery: dict[str, Any] = {}
        discovery_heartbeat_sent = False
        discovery_session_delta: list[dict[str, Any]] | None = None
        if (
            not self._attendance_cache.get("initialized")
            or not self._attendance_cache.get("items")
        ):
            # Discovery is the bootstrap and relink path. Once a project is
            # known, its heartbeat refreshes the same authoritative snapshot.
            # An unrelated Data Bus push still starts a control reconciliation,
            # but it does not make unchanged discovery presence due.
            (
                discovery_session_delta,
                session_signature,
                worker_info,
                alias_request,
                discovery_heartbeat_sent,
                heartbeat_payload,
            ) = await run_off_loop(
                self._prepare_discovery_heartbeat, sessions, executor=self._store_thread()
            )
            if discovery_heartbeat_sent:
                with self._trace_stage(
                    "attendance.heartbeat",
                    operation="worker.heartbeat.discovery",
                ):
                    discovery, republished = await self._heartbeat_with_republish(
                        heartbeat_payload,
                        materialize=lambda value: self._record_discovery_heartbeat(
                            session_signature, worker_info, alias_request, value),
                    )
                if (
                    republished is not None
                    and republished["remote"].get("pool_status") == "limbo"
                ):
                    return await self._limbo_result()
        catch_up, generation = self._catch_up_due("")
        direct_controls = dict(_NO_CONTROLS)
        if catch_up:
            with self._trace_stage(
                "attendance.controls",
                operation="control.pull.discovery",
            ):
                async with self._pull_lock():
                    direct_controls = await self._pull_controls(project_ref="")
            self._record_caught_up("", generation, direct_controls)
        attendances = [
            dict(item)
            for item in self._attendance_cache.get("items") or []
            if isinstance(item, Mapping) and item.get("project_ref")
        ]
        projects: list[dict[str, Any]] = []
        # A project no longer attended (unlinked) is no longer skipped either: its recorded cause goes with it, so
        # pb status never keeps naming it (review of #1101).
        attended_refs = {str(item.get("project_ref") or "") for item in attendances}
        for stale in [ref for ref in self.__dict__.get("_card_missing_causes", {}) if ref not in attended_refs]:
            self._note_project_card_missing(stale, missing=False)
        for attendance in attendances:
            parsed = parse_ref(str(attendance["project_ref"]))
            if parsed.kind != "project":
                continue
            project_ref = str(attendance["project_ref"])
            try:
                adapter = self._attended_project_adapter(parsed.object_id)
            except DomainError as exc:
                if exc.code != "work_relay_project_card_unavailable":
                    raise
                self._note_project_card_missing(project_ref, missing=True, cause="absent")
                continue
            further = adapter.client is not self.own_client
            state = project_card_state(adapter.client) if further else "up"
            if state != "up":
                # A further project's Card that dropped is never polled, so its failure cannot end the channel.
                self._note_project_card_missing(project_ref, missing=True, cause=state)
                continue
            try:
                project = await adapter._poll_project_once(agent_sessions=sessions)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - review of #1060: a further project's failure is that project's
                if not further and not _refuses_only_this_project(exc, project_ref):
                    raise
                if not further:
                    # W1140: a project the board binds to its own Card, reached on the agent's own Card (its mapping
                    # was lost on this machine). Only that project is refused; the others keep attending and the
                    # turn succeeds, so a parked channel resumes by itself.
                    logger.warning(
                        "Problem Board project refused worker=%s project=%s code=work_worker_card_not_bound "
                        "next=relink_project: the other projects keep working",
                        self.config.worker_name, project_ref,
                    )
                self._note_project_card_missing(project_ref, missing=True,
                                                cause=str(getattr(exc, "code", "") or type(exc).__name__))
                continue
            self._note_project_card_missing(project_ref, missing=False)
            if project.get("attendance") == "linked":
                projects.append(project)
        observed_attendances = [
            dict(item)
            for item in self._attendance_cache.get("items") or []
            if isinstance(item, Mapping) and item.get("project_ref")
        ]
        await run_off_loop(
            self.field.sync_worker_attendances,
            self.config.worker_name,
            [str(item["project_ref"]) for item in observed_attendances],
            executor=self._store_thread(),
        )
        await self._report_project_attendance(observed_attendances)
        worker_alias = str(
            self._attendance_cache.get("worker_alias")
            or discovery.get("worker_alias")
            or self.config.worker_alias
        )
        host_retirements = list(
            self._attendance_cache.get("host_retirements") or []
        )
        if not projects:
            outbox = await self._flush_outbox()
            # An authoritative empty snapshot is idle. A stale cached project
            # that was refused is rediscovered at the active cadence.
            advertised_interval = (
                self.config.idle_reconcile_ceiling_seconds
                if self._attendance_cache.get("initialized")
                else self._active_poll_interval(sessions)
            )
            next_poll_seconds = min(
                advertised_interval,
                max(1, math.ceil(self._discovery_heartbeat_wait(sessions))),
            )
            await self._ensure_registration(
                reconcile_ceiling_seconds=advertised_interval
            )
            return {
                "worker_name": self.config.worker_name,
                "worker_alias": worker_alias,
                "pool_status": "active",
                "host_retirements": host_retirements,
                "attendance": "waiting_for_link",
                "projects": [],
                "direct": direct_controls,
                **outbox,
                "agent_sessions_reported": (
                    len(sessions)
                    if discovery_heartbeat_sent
                    and discovery_session_delta is not None
                    else 0
                ),
                "next_poll_seconds": next_poll_seconds,
            }
        await self._ensure_registration(reconcile_ceiling_seconds=self.config.reconcile_ceiling_seconds)
        heartbeat_delays = [
            int(project["next_heartbeat_seconds"])
            for project in projects
            if isinstance(project.get("next_heartbeat_seconds"), (int, float))
            and not isinstance(project.get("next_heartbeat_seconds"), bool)
            and project["next_heartbeat_seconds"] > 0
        ]
        return {
            "worker_name": self.config.worker_name,
            "worker_alias": worker_alias,
            "pool_status": "active",
            "host_retirements": host_retirements,
            "attendance": "linked",
            "projects": projects,
            "direct": direct_controls,
            "agent_sessions_reported": sum(
                int(project.get("agent_sessions_reported") or 0)
                for project in projects
            ),
            "next_poll_seconds": (
                min(heartbeat_delays)
                if heartbeat_delays
                else self._active_poll_interval(sessions)
            ),
        }


# A wake whose outcome the relay does not yet know. Only while one of these
# stands can a second submission hand the session two turns.
WAKE_IN_DOUBT_STATES = frozenset({"attempting", "queued", "consumed"})


def wake_withheld_by_reconciliation(
    queue_reconciliation: Mapping[str, Any] | None,
    subscription: Mapping[str, Any],
) -> str:
    """Why a fresh wake waits on a failed queue listing, or '' when it does not.

    The listing exists to tell a new submission from a duplicate of an earlier
    one whose acceptance timed out. That risk is real only while an earlier
    wake is in doubt (attempting, queued, consumed, or any outstanding wake
    id). With no such wake a failed listing says nothing about duplicates, and
    waiting on it left Codex sessions without a wake for minutes on 2026-09-23
    while nothing was logged. The wake goes out, and the failed listing is
    logged beside it.
    """

    if queue_reconciliation is None or queue_reconciliation.get("reconciled"):
        return ""
    if str(subscription.get("outstanding_wake_id") or ""):
        return "queue_reconciliation_failed_with_outstanding_wake"
    if str(subscription.get("wake_delivery_state") or "") in WAKE_IN_DOUBT_STATES:
        return "queue_reconciliation_failed_with_wake_in_doubt"
    return ""


def _reconciliation_detail(queue_reconciliation: Mapping[str, Any] | None) -> str:
    if not queue_reconciliation:
        return ""
    return str(
        queue_reconciliation.get("reason")
        or queue_reconciliation.get("detail")
        or queue_reconciliation.get("state")
        or ""
    )[:200]


TRANSIENT_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})

# Refusals about the card itself, which no amount of retrying can fix. A card
# that has been revoked will not come back by being asked again, so treating
# these as transient keeps a dead channel looking healthy instead of surfacing
# it for re-consent.
#
# Scope matters here and it is easy to get wrong. These are failures of the
# credential, met when the relay proves its card and opens its stream. A
# refusal of one operation inside a working stream is a different thing: the
# card is fine, that single call is not permitted, and the channel must keep
# running. `work_worker_stream_grant_required` is exactly that per-operation
# case and deliberately does not appear below, because a worker missing the
# journal capability must not be treated as a worker with no card.
PERMANENT_ERROR_CODES = PERMANENT_CREDENTIAL_CODES
TRANSIENT_ERROR_CODES = frozenset(
    {
        "data_bus_outcome_unknown",
        "oauth_metadata_request_failed",
        "oauth_profile_lock_timeout",
        # The profile moved to another credential twice while one token
        # operation read it (W464, the per-credential lock): over in moments.
        "oauth_profile_credential_changed",
        "oauth_server_metadata_unavailable",
        "oauth_session_lock_timeout",
        "state_lock_timeout",
        "work_relay_stream_expired",
        "work_mcp_tool_failed",
        "work_relay_transport_unavailable",
        # W558 (host mint, 2026-10-05): the credential store is locked or has
        # no store yet, or a keychain call did not answer in time. Each ends
        # when the operator unlocks; the channel retries at its normal pace and
        # opens on the first attempt after the unlock, with no relay restart.
        "credential_store_locked",
        "credential_store_missing",
        # The same two conditions read through the OAuth stores (W558, mint
        # 2026-10-08: the relay parked its channel on the generic code and
        # never picked the unlock up).
        "oauth_profile_store_locked",
        "oauth_profile_store_missing",
        "oauth_session_store_locked",
        "oauth_session_store_missing",
        "oauth_credential_custody_timeout",
    }
)


def transient_failure(error: BaseException) -> bool:
    """Default classification of a channel failure the next cycle may recover from.

    Rate limiting, gateway pressure, and dropped connections are the failures a
    relay meets between two perfectly healthy cycles. Treating them as fatal
    made the whole machine relay exit on one 429 and left every enrolled worker
    without a heartbeat until a supervisor restarted the process.
    """

    # A refusal may arrive as either a local DomainError or a Connection Hub
    # management error. Classify its structured fields before its Python class:
    # the metadata outage that motivated this guard carried the right code but
    # did not inherit any of the relay's previously recognized error classes.
    if isinstance(error, RelayStageError):
        return error.retryable
    code_text = str(getattr(error, "code", "") or "")
    detail_text = str(getattr(error, "details", "") or "")
    if any(name in code_text for name in PERMANENT_ERROR_CODES):
        return False
    if any(name in detail_text for name in PERMANENT_ERROR_CODES):
        return False
    if (
        "'retryable': False" in code_text
        or '"retryable": false' in code_text.lower()
    ):
        return False
    if (
        "'retryable': False" in detail_text
        or '"retryable": false' in detail_text.lower()
    ):
        return False
    if code_text in TRANSIENT_ERROR_CODES:
        return True
    # A runtime that is not there ends when it comes back. Connection Hub's
    # discovery codes for it carry no status, so without this a cycle in which
    # every channel met the outage ended the relay process (W461).
    if is_runtime_unavailable(error):
        return True
    try:
        status = int(getattr(error, "status", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    if status in TRANSIENT_STATUSES:
        return True
    if isinstance(error, (ConnectionError, TimeoutError, OSError, asyncio.TimeoutError)):
        return True
    # python-socketio raises its own ConnectionError/TimeoutError classes that
    # do not subclass the builtins; a dropped Data Bus socket is as transient
    # as a dropped TCP connection and must not end the relay process.
    if str(type(error).__module__ or "").startswith("socketio"):
        return True
    return False


PROJECT_REF_PREFIX = "work:project:"
# W1060: the one call that proves the agent's own Card is held; it never uses a project's Card.
CARD_CONFIRM_ACTION = "project.worker.card_confirm"


def _request_client(session: Any, request: Mapping[str, Any]) -> Any:
    """The client whose Card a queued worker request must carry.

    A request for a further project goes out with that project's own Card, so the
    board can check the Card is bound to the project the call names. Everything
    else, and ``card_confirm`` always, uses the agent's own Card.
    """

    own = session.adapter.client
    if str(request.get("action") or "") == CARD_CONFIRM_ACTION:
        return own
    project = _request_project(request)
    project_clients = getattr(session, "project_clients", None) or {}
    if project in project_clients:
        return project_clients[project]
    if project and project in (getattr(session, "project_profiles", None) or {}):
        # W1060 R2: this project's Card could not be opened; never send its call with another Card.
        raise DomainError(
            "work_relay_project_card_unavailable",
            "This project's own Card is not connected now; the call was not sent. Run it again later, "
            "or authorize the project again if its Card ended.",
            status=503,
            details={"project_ref": project},
        )
    return own


def _request_project(request: Mapping[str, Any]) -> str:
    """The project a queued request names: its object when that is a project, else the payload's project_ref.

    Both may name it; when they name different projects the request is refused,
    since no one Card can carry it. A record's own ref (a control, an item, a
    report) names no project here: such calls for a further project go through
    that project's child adapter and outbox, which carry its Card, or name the
    project beside the request (``card_project_ref``, ``pb coordinate --project-ref``).
    """

    object_ref = str(request.get("object_ref") or "")
    from_object = object_ref if object_ref.startswith(PROJECT_REF_PREFIX) else ""
    payload = request.get("payload")
    from_payload = str(payload.get("project_ref") or "").strip() if isinstance(payload, Mapping) else ""
    # A call on a record names its project beside the request (pb coordinate --project-ref).
    from_request = str(request.get("card_project_ref") or "").strip()
    named = {value for value in (from_object, from_payload, from_request) if value}
    if len(named) > 1:
        raise DomainError(
            "work_relay_request_project_mismatch",
            "The request names two different projects; no one Card can carry it.",
            status=400,
            details={"object_ref": from_object, "project_ref": from_payload, "card_project_ref": from_request},
        )
    return next(iter(named), "")


@dataclass
class _ChannelSession:
    """One worker's Data Bus connection kept open across relay cycles."""

    profile: str
    worker_name: str
    channel_identity: str
    replacement_epoch: int
    stack: AsyncExitStack
    adapter: ProblemBoardHostRelayAdapter
    card_fingerprint: str = ""
    closing: bool = False
    close_failure: Exception | None = None
    # W1060: this session's own Card per further project, each on its own connection, so a
    # call or heartbeat for project B carries B's bearer and never the agent's own Card.
    project_profiles: Mapping[str, str] = field(default_factory=dict)
    project_clients: Mapping[str, Any] = field(default_factory=dict)
    # W1116: each further project's own exit stack, so a replaced Card is closed at once (the parent's callback
    # for it is then a no-op).
    project_stacks: dict[str, AsyncExitStack] = field(default_factory=dict)
    # W1116 (review of #1060): closes of replaced project Cards, owned by the session so that cancelling the
    # repair never interrupts one; the session joins them before its own stack closes.
    project_closes: set[asyncio.Task[Any]] = field(default_factory=set)

    async def aclose(self) -> None:
        try:
            await self.adapter.aclose()
        finally:
            await self.stack.aclose()


def project_card_state(client: Any) -> str:
    """W1116: a further project's Card client is "up", "recovering" (its transport repairs itself) or "down".

    A client that reports no connection state (a test double) is up.
    """

    connected = getattr(client, "connected", None)
    if connected is None or connected:
        return "up"
    return "recovering" if getattr(client, "transport_recovering", False) else "down"


# W1116: every scope is pulled again at least this often, besides once per connection (W875 B3).
SCOPE_REPULL_SECONDS = 180.0
# W1116: the longest one further-project Card open may take inside the background repair.
PROJECT_CARD_OPEN_SECONDS = 30.0
# W1082: the key of the machine's resident links among the per-worker card links (no worker can hold this name).
RESIDENT_LINKS_KEY = "@resident"
# W1116: how long a further project's Card waits between retries inside a live session.
PROJECT_CARD_RETRY_SECONDS = (30.0, 60.0, 120.0, 300.0, 600.0)
# W1140: how long a further project's Card must stay failed before its heartbeat reports it (two retries).
PROJECT_STATE_GRACE_SECONDS = 120.0


def _transport_retained(session: Any) -> bool:
    """The session's socket is up, or its client is repairing a plain transport drop.

    A request whose outcome is unknown leaves the session in place in either
    case: receipts fan out to the re-authenticated session, and the client
    reconnects on its own within seconds. Replacing the session instead costs
    a fresh credential and the channel backoff, 30 to 60 s (a remote host,
    2026-10-02 21:03Z). The client says False for a refused handshake, an
    expired credential or a drop past its recovery window; a closing session
    is never retained.
    """

    if session is None or getattr(session, "closing", False):
        return False
    client = session.adapter.client
    return bool(
        getattr(client, "connected", False)
        or getattr(client, "transport_recovering", False)
    )


class ProblemBoardRelaySupervisor:
    """One machine process multiplexing independently authorized workers."""

    adapter_id = "problem-board-host"
    def __init__(
        self,
        *,
        config_path: str | Path,
        connector: ChannelConnector,
        retryable: Callable[[BaseException], bool] | None = None,
        session_notifier: Callable[..., Mapping[str, Any]] | None = None,
        session_queue_reconciler: Callable[..., Mapping[str, Any]] | None = None,
        pacing: RelayPacing | None = None,
        trace: RelayActivityTrace | None = None,
    ) -> None:
        self.config_path = Path(config_path).expanduser().resolve()
        self.connector = connector
        # How often the gateway may be called, per host and per channel
        # (local/relay_pacing.py). Kept beside the host config.
        # One workspace-size registry for every channel on this host: at most
        # two walks at once, once per interval per path, in a child process
        # (W461, W469).
        self._workspace_sizes = WorkspaceSizes(
            observer=lambda *args, **kwargs: self._trace.record_job(*args, **kwargs)
        )
        # W1175: one console message counter for every channel on this host.
        self._console_message_counts = ConsoleMessageCounts()
        # W1226: one work-measures registry for every channel on this host.
        self._work_measures = WorkMeasures()
        self._pacing = pacing or RelayPacing(
            self.config_path.parent / PACING_FILENAME, forget_permanent=True
        )
        self.retryable = retryable or transient_failure
        self.session_notifier = session_notifier or notify_agent_session
        self.session_queue_reconciler = (
            session_queue_reconciler or reconcile_agent_session_queue
        )
        # W461: turn accounting lines go to the relay log through its single
        # owner thread, with a receipt each, and only when relay logging made
        # that owner (a test or a stderr-only run writes nothing).
        log_owner = relay_log_owner()
        self._trace = trace or RelayActivityTrace(
            log=logger,
            wake_submit=log_owner.submit_line if log_owner is not None else None,
            writer=(
                DiagnosticWriter(submit=log_owner.submit_line)
                if log_owner is not None
                else None
            ),
        )
        # Keyed by worker name. A session carries one live, Card-scoped Data
        # Bus connection and the adapter's registration state. The Card itself
        # opens the connection; terminal authority failure drops the session
        # and moves that exact worker back to pending authorization.
        self._sessions: dict[str, _ChannelSession] = {}
        # Data Bus generations belong to one client object. This monotonic
        # channel epoch preserves replacement order across those object-local
        # generation resets for the lifetime of the relay process.
        self._replacement_epochs: dict[str, int] = {}
        self._queue_reconciled_workers: set[str] = set()
        # W26: per worker, the reset time a deferred wake was last logged for,
        # so a limit is said once per reset and not once per cycle.
        self._limit_wake_deferrals: dict[str, str] = {}
        self._codex_quota_reader = read_codex_quota
        self._codex_quota_refresh_at: dict[str, float] = {}
        self._codex_quota_errors: dict[str, str] = {}
        self._listener_signature_cache: dict[
            str, tuple[tuple[int, int, int] | None, tuple]
        ] = {}
        # A ready outbox signature wakes the ordinary cycle once. If pacing or
        # authorization leaves the same row pending, the next wait observes it
        # as the baseline instead of spinning until the channel is due.
        self._local_outbox_ready_signatures: dict[str, tuple] = {}
        # The local-work scans of every wait run in one thread, one at a
        # time; a wait joins a scan already running instead of starting
        # another beside it (W459).
        self._local_work_scanner = LocalWorkScanner()
        # Per field root: the local-work wait's queue, outbox and resolved key,
        # built once off the loop (W456 criterion 4).
        self._local_work_handle_cache: dict[str, tuple[Any, Any, str]] = {}
        self._expected_open_failure_signatures: dict[
            str, tuple[str, str, str]
        ] = {}
        # Coordinate requests are served beside the channel cycle, so a slow
        # channel or a reload cannot hold every worker's pb coordinate.
        self._coordinate_task: asyncio.Task | None = None
        self._coordinate_draining: dict[str, asyncio.Task] = {}
        # A channel's coordinate check (queue, then Card) running in its own thread.
        self._coordinate_checking: dict[str, asyncio.Task] = {}
        # Local-state housekeeping (legacy cleanup, retention) costs time in
        # proportion to history, so it runs in a thread beside the cycle, never
        # inside it (W287, rule LS5 in storage-and-retention.md).
        self._maintenance_task: asyncio.Task | None = None
        self._loop_lag_task: asyncio.Task | None = None
        # W1051: one transcriber per machine, serving every channel. Its queue
        # runs beside the cycle; a channel's new connection is noticed after
        # its attendance poll (keyed by client identity and its reconnect
        # generation), and a readiness change re-publishes every channel.
        self._transcriber = relay_transcriber.TranscriberRunner(
            on_capabilities_changed=self._transcriber_capabilities_changed,
            enabled=self._transcribe_enabled,  # W1086: the machine's switch, on by default
        )
        self._transcribe_setting: tuple[float, bool] | None = None
        self._transcriber_connections: dict[str, tuple[int, int]] = {}
        # W1082 v3: the machine's residents (one per served project), each on its own resident Card, independent of
        # every worker channel and turn (relay_resident).
        # W1174: the machine's own Card keeps it On in the board's Resources pool (machine.attachments.list).
        self._machine_presence = machine_card.Presence(on_answer=self._machine_agent_requests)
        # W1177 decision B: each Card's unreported outcomes ride its presence read while it lacks an operation
        self._machine_presence.kept = lambda profile: (self._machine_agents.kept(profile)
                                                       if self._machine_agents is not None else [])
        # W1199: the machine's pb (version, build, newest release, update line) rides every machine read.
        self._machine_presence.pb_report = self._pb_report
        # W1219: PM Center's built-ins, as the board hands them out, kept beside the host config for every Card here.
        self._builtins_root = self.config_path.parent / "pm-center-builtins"
        relay_core_view.BUILTINS_ROOT = self._builtins_root   # W1219 step 2: the viewer's built-in fallback
        self._machine_presence.builtins_digest = lambda: builtins_cache.held_digest(self._builtins_root)
        self._access_updates: dict[str, Any] = {}   # one running access update per machine Card
        self._access_done: dict[str, str] = {}      # request id -> the new Card's profile, once swapped
        # W1177: Run, Resume and Stop of the person's agents on this machine, asked from the board.
        self._machine_agents: Any = None
        # W1183: the agents' terminals open in the board (one TerminalHost per machine) and each agent's Card route.
        self._terminals: Any = None
        self._terminal_routes: dict[str, Any] = {}
        self._terminal_streams: dict[str, Any] = {}   # W1183: each agent's stream send (its Data Bus socket)
        # W1177 pushed control: each machine Card's live connection, kept for as long as the relay runs. It carries the
        # board's wake (a Run, Resume, Stop or access update was just stored: read at once) and, on the first person's
        # Card, a held sign-in's input while one is held. A connection that fails reopens after a growing wait.
        self._machine_streams: dict[str, asyncio.Task[None]] = {}
        self._machine_stream_retry: dict[str, tuple[int, float]] = {}   # profile -> (failures, retry at, monotonic)
        self._sign_in_poke: asyncio.Event | None = None
        self._machine_wake_host: HostRelayConfig | None = None
        self._residents = relay_resident.ResidentRunner(connector=self.connector, direct=self._resident_direct_call,
                                                       direct_session=self._resident_direct_session,
                                                       on_card_ended=self._resident_card_ended)
        # W1083: each channel's card links (one task per link) and the channels already swept after a start.
        self._card_links: dict[str, card_link.CardLinks] = {}
        self._card_links_swept: set[str] = set()
        # W1091: machine settings requests being applied and reported (kept so they are not collected mid-run),
        # one at a time, and resumed once after a start.
        self._host_settings_tasks: set[asyncio.Task] = set()
        self._host_settings_running: set[str] = set()
        self._host_settings_lock = asyncio.Lock()
        self._host_settings_resumed = False
        self._card_link_sweeps: set[asyncio.Task] = set()
        # Each channel's turn (open or reopen, reconnect grace, drain,
        # attendance, then its own finishing) runs as its own task, keyed by
        # worker name. The cycle starts turns and waits only a short grace for
        # them, so one slow or hung channel never holds another channel's next
        # turn (W456). A turn that ends after its cycle returned sets the event,
        # which wakes the next cycle at once.
        self._channel_turns: dict[str, asyncio.Task] = {}
        self._profile_requests: Any = None   # W1177: the built-in sampling profiler, only when asked
        # W1177, the relay's idle cost (7 Dec 2026: about 47% of a core at idle on dev-main, every channel turning every
        # ~8 s): each channel turns when its own next poll is due (the next_poll_seconds its turn returned), or at once
        # when a push reached its own session. A push to one channel, or another channel's heartbeat, no longer turns
        # every channel. Monotonic times; a channel not in it is due.
        self._channel_next_at: dict[str, float] = {}
        self._late_turn_finished: asyncio.Event | None = None
        # W456 criterion 6: each channel's last attendance poll and last
        # success, written for `pb worker inspect` from a thread, at most
        # every relay_channel_status.WRITE_INTERVAL_SECONDS.
        self._channel_status = ChannelStatusBook()
        # W1198: what the relay last knew of each channel's projects survives a restart while the board is down
        try:
            self._channel_status.seed_projects(self.config_path)
        except Exception:  # noqa: BLE001 - a status record never stops the relay
            logger.warning("Problem Board channel status seed failed", exc_info=True)
        self._channel_status_write: asyncio.Future | None = None
        # A running turn's own wake and the cycle's wake for that channel take
        # turns; the cycle skips a wake the turn is giving right now.
        self._notify_locks: dict[str, asyncio.Lock] = {}
        # The cycle's own session wake for a channel without a finished turn
        # runs as a task too, so a hung wake never holds the cycle.
        self._beside_notifies: dict[str, asyncio.Task] = {}
        # W563: per worker, whether each pending message is a quiet notice.
        self._quiet_classified: dict[str, dict[str, bool]] = {}
        self._quiet_mark: dict[str, str] = {}
        # Authority reads and writes stay serialized per channel. Read-only
        # inbox discovery/classification has its own thread: a queued wake's
        # large quiet/backlog scan must not hold the same channel's coordinate
        # claim, fresh Card/session fence or completion behind it (W456).
        self._store_executors = ChannelExecutors()
        self._mail_scan_executors = ChannelExecutors(thread_name_prefix="problem-board-mail-scan")
        # One drain per worker at a time, whichever path starts it. The
        # queue's claim is exclusive per request and released before the
        # request runs, so without this a side drain executing an earlier
        # request and a cycle drain claiming a later one overlap, and the
        # later operation can run first.
        self._coordinate_drain_locks: dict[str, asyncio.Lock] = {}
        # The cycle and the outbox side server share one lock per worker. The
        # filesystem claim is also exclusive, but this keeps one Card channel
        # from carrying concurrent sends in either restart order.
        self._outbox_drain_locks: dict[str, asyncio.Lock] = {}
        self._outbox_server = RelayOutboxDrainServer(
            config_path=self.config_path,
            pacing=self._pacing,
            session_for=lambda worker_name: self._sessions.get(worker_name),
            session_matches=lambda host, channel, session, card=None: self._session_matches(
                host,
                channel,
                session,
                require_card=True,
                card=card,
            ),
            card_fingerprint=lambda host, channel: self._card_fingerprint(host, channel),
            drain_lock=self._outbox_drain_lock,
            log=logger,
        )
        # Kept as one shared view for channel shutdown and focused relay tests.
        self._outbox_draining = self._outbox_server.draining

    def _is_retryable(self, error: BaseException) -> bool:
        if (
            isinstance(error, DomainError)
            and error.code == "work_relay_channel_stop_failed"
        ):
            # The context-manager exit has already been consumed, so this
            # process cannot prove the superseded client's tasks are gone.
            # Exit and let the service supervisor replace the whole process.
            return False
        return (
            error.retryable
            if isinstance(error, RelayStageError)
            else self.retryable(error)
        )

    async def _load_host_config(self) -> HostRelayConfig:
        """The host config, read fresh in the host-config thread, never on the loop."""

        return await run_off_loop(
            HostRelayConfig.load, self.config_path,
            executor=self._store_executors.for_channel("host-config"),
        )

    async def _channel_off_loop(
        self, channel: WorkerChannelConfig, call: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> Any:
        """A synchronous store call of ``channel``'s wake, in that channel's own thread."""

        return await run_off_loop(
            call, *args, executor=self._store_executors.for_channel(channel.worker_name), **kwargs
        )

    async def _mail_scan_off_loop(
        self, channel: WorkerChannelConfig, call: Callable[..., Any], /, *args: Any
    ) -> Any:
        """Read-only inbox discovery/classification, never authority or writes.

        Reads remain uncached. The notify lock still spans this call, and
        run_off_loop joins the thread on cancellation before releasing it.
        """

        return await run_off_loop(
            call, *args, executor=self._mail_scan_executors.for_channel(channel.worker_name)
        )

    async def _notify_session(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        event_kind: str,
        message_refs: Sequence[str] = (),
        wake_id: str = "",
        retried: bool = False,
    ) -> dict[str, Any]:
        if event_kind not in WAKE_EVENT_KINDS:
            return {
                "adapter": "none",
                "state": "status_only",
                "event_kind": event_kind,
                "delivered": False,
                "reason": "status_event_does_not_wake_model",
            }
        field = await self._channel_off_loop(channel, SharedFieldStore, host.field_root)
        try:
            listener = await self._channel_off_loop(
                channel, field.worker_listener_session, channel.worker_name
            )
        except DomainError as exc:
            if exc.code != "field_record_not_found":
                raise
            listener = None
        if not listener or listener.get("state") == "detached":
            return {
                "adapter": "none",
                "state": "session_not_listening",
                "event_kind": event_kind,
                "delivered": False,
                "reason": "field_worker_not_listening",
            }
        delivery_wake_id = wake_id or new_id("wake")
        try:
            prepared_session = await self._channel_off_loop(channel,
                field.prepare_worker_session_wake,
                channel.worker_name,
                message_refs=message_refs,
                wake_id=delivery_wake_id,
                retry=retried,
                wake_origin={
                    "host_id": host.host_id,
                    "relay_id": host.relay_id,
                    "process_id": str(os.getpid()),
                },
            )
        except DomainError as exc:
            if exc.code == "field_worker_not_listening":
                return {
                    "adapter": "none",
                    "state": "session_not_listening",
                    "event_kind": event_kind,
                    "delivered": False,
                    "reason": exc.code,
                    "wake_id": delivery_wake_id,
                }
            if exc.code in {
                "field_worker_wake_already_acknowledged",
                "field_worker_wake_conflict",
            }:
                listener_subscription = (
                    dict(listener.get("subscription") or {})
                    if isinstance(listener.get("subscription"), Mapping)
                    else {}
                )
                return {
                    "adapter": str(listener_subscription.get("adapter") or "unknown"),
                    "state": "wake_not_queued",
                    "event_kind": event_kind,
                    "delivered": False,
                    "deduplicated": True,
                    "reason": exc.code,
                    "wake_id": delivery_wake_id,
                }
            raise
        prepared_subscription = dict(prepared_session.get("subscription") or {})
        wake_provenance = dict(
            prepared_subscription.get("wake_provenance") or {}
        )
        from .return_reconciliation import ReturnReconciliation
        return_signals = await self._channel_off_loop(
            channel, ReturnReconciliation(field, channel.worker_name).prepare,
        )
        if return_signals:
            wake_provenance["return_reconciliation"] = return_signals
        queue_started = time.monotonic()
        record_wake(self._trace, "queue_started", channel.worker_name,
                    wake_id=delivery_wake_id, message_refs=message_refs,
                    message_count=len(message_refs), retried=retried)
        result = dict(
            await asyncio.to_thread(
                self.session_notifier,
                channel,
                event_kind=event_kind,
                wake_id=delivery_wake_id,
                wake_provenance=wake_provenance,
            )
        )
        result.setdefault("event_kind", "queue.reconcile")
        result.setdefault("delivered", False)
        record_wake(self._trace, "queue_finished", channel.worker_name,
                    reason="queued" if result.get("delivered") else "unconfirmed",
                    wake_id=delivery_wake_id, submission_id=result.get("queued_submission_id"),
                    admission_seen=bool(result.get("admission_seen")), error_code=result.get("reason"),
                    retried=retried, seconds=time.monotonic() - queue_started)
        # A pushed wake leaves a line. A Claude Code channel records an attempt
        # every cycle by design (its session-owned watch is the path), so that
        # case stays at debug and a Codex push or any delivery is information.
        pushed_log = (
            logger.info
            if str(result.get("adapter") or "") == "codex-queue" or bool(result.get("delivered"))
            else logger.debug
        )
        pushed_log(
            "Problem Board wake pushed worker=%s wake_id=%s adapter=%s state=%s "
            "delivered=%s reason=%s submission=%s retried=%s pending=%d",
            channel.worker_name,
            delivery_wake_id,
            str(result.get("adapter") or "unknown"),
            str(result.get("state") or "unknown"),
            bool(result.get("delivered")),
            str(result.get("reason") or ""),
            str(result.get("queued_submission_id") or ""),
            retried,
            len(message_refs),
        )
        try:
            await self._channel_off_loop(channel,
                field.record_worker_session_delivery,
                channel.worker_name,
                adapter=str(result.get("adapter") or "unknown"),
                state=str(result.get("state") or "unknown"),
                event_kind=event_kind,
                delivered=bool(result.get("delivered")),
                reason=str(result.get("reason") or ""),
                message_refs=message_refs,
                wake_id=delivery_wake_id,
                prepared=True,
                queued_submission_id=str(
                    result.get("queued_submission_id") or ""
                ),
            )
        except DomainError as exc:
            if exc.code != "field_worker_not_listening":
                raise
            result["state"] = "session_not_listening"
            result["delivered"] = False
            result["reason"] = exc.code
        result["wake_id"] = delivery_wake_id
        result["wake_provenance"] = wake_provenance
        if retried:
            result["retried"] = True
        return result

    async def _reconcile_session_queue(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        listener: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        subscription = (
            dict(listener.get("subscription") or {})
            if isinstance(listener.get("subscription"), Mapping)
            else {}
        )
        if str(subscription.get("adapter") or "") != "codex-queue":
            return None
        required = bool(subscription.get("queue_reconciliation_required"))
        state = str(subscription.get("wake_delivery_state") or "")
        # A queued or consumed wake is re-read once its deadline has passed,
        # not every cycle: the listing is a subprocess against the native
        # queue, and the deadline is the bounded cadence the store renews.
        # Without this a queued wake could never change state by itself.
        uncertain = state in {"attempting", "failed"} or (
            state in {"queued", "consumed"}
            and _deadline_passed(subscription.get("wake_ack_deadline_at"))
        )
        if state == "queued" and not uncertain:
            # A queued report falls due a fixed time after the first expired
            # deadline, and the backoff may have left the last listing well
            # before that. The notice claims the queue still holds the wake,
            # so it is derived only from a listing taken after it fell due:
            # force that listing here when the last one predates the due
            # point.
            overdue_since = str(subscription.get("wake_queued_overdue_since") or "")
            confirmed_at = str(subscription.get("wake_queued_confirmed_at") or "")
            if overdue_since and _seconds_since(overdue_since) >= WAKE_OVERDUE_GRACE_SECONDS:
                due_age = _seconds_since(overdue_since) - WAKE_OVERDUE_GRACE_SECONDS
                if not confirmed_at or _seconds_since(confirmed_at) > due_age:
                    uncertain = True
        if (
            channel.worker_name in self._queue_reconciled_workers
            and not required
            and not uncertain
        ):
            return None
        expected_wake_id = str(subscription.get("outstanding_wake_id") or "")
        result = dict(
            await asyncio.to_thread(
                self.session_queue_reconciler,
                channel,
                expected_wake_id=expected_wake_id,
                expected_submission_ids=list(
                    subscription.get("wake_queued_submission_ids") or []
                ),
            )
        )
        try:
            field = await self._channel_off_loop(channel, SharedFieldStore, host.field_root)
            listener = await self._channel_off_loop(channel,
                field.record_worker_session_queue_reconciliation,
                channel.worker_name,
                expected_wake_id=expected_wake_id,
                result=result,
            )
        except DomainError as exc:
            if exc.code != "field_worker_not_listening":
                raise
            return result
        current_wake_id = str(
            (listener.get("subscription") or {}).get("outstanding_wake_id") or ""
        )
        if result.get("reconciled") and current_wake_id == expected_wake_id:
            self._queue_reconciled_workers.add(channel.worker_name)
        else:
            self._queue_reconciled_workers.discard(channel.worker_name)
        return result

    async def _reconcile_queues_before_channels(
        self, host: HostRelayConfig, channels: Sequence[WorkerChannelConfig]
    ) -> None:
        field = SharedFieldStore(host.field_root)

        async def reconcile(channel: WorkerChannelConfig) -> None:
            try:
                listener = field.worker_listener_session(channel.worker_name)
                if not listener or listener.get("state") == "detached":
                    return
                result = await self._reconcile_session_queue(host, channel, listener)
                if result is not None and not result.get("reconciled"):
                    logger.warning(
                        "Problem Board native queue preflight incomplete worker=%s "
                        "state=%s reason=%s",
                        channel.worker_name,
                        result.get("state"),
                        result.get("reason"),
                    )
            except DomainError as exc:
                if exc.code != "field_record_not_found":
                    logger.warning(
                        "Problem Board native queue preflight failed worker=%s "
                        "error_code=%s message=%s",
                        channel.worker_name,
                        exc.code,
                        failure_message(exc),
                    )
            except Exception as exc:  # noqa: BLE001 - retry after channel work
                logger.warning(
                    "Problem Board native queue preflight failed worker=%s "
                    "error_type=%s message=%s",
                    channel.worker_name,
                    type(exc).__name__,
                    failure_message(exc),
                )

        await asyncio.gather(*(reconcile(channel) for channel in channels))

    async def _refresh_codex_quota(
        self, field: SharedFieldStore, channel: WorkerChannelConfig,
        state: Mapping[str, Any] | None, *, now: str,
    ) -> tuple[dict[str, Any] | None, str]:
        """Refresh a quota-held session at most once a minute, without a turn."""
        if channel.runtime_kind != "codex":
            return state, ""
        recorded = field.runtime_limit_state(channel.worker_name)
        if not state or (state.get("kind") not in {"rate_limited", "out_of_tokens"}
                         and recorded.get("source") != SOURCE_CODEX_APP_SERVER):
            return state, ""
        if (state.get("source") == "codex-rollout" and state.get("kind") == "ok"
            and str(state.get("observed_at") or "") >= str(recorded.get("observed_at") or "")):
            # A served turn measured capacity again. Do not keep launching
            # quota helpers for an already healthy session's ordinary mail.
            self._codex_quota_errors.pop(channel.worker_name, None)
            return state, ""
        # Merge against the actual newest turn/buckets, not an already merged
        # capacity projection whose age may have elapsed while a queue was held.
        base_state = codex_limit_state(channel.runtime_session_id, now=now) or state
        worker = field.read_worker(channel.worker_name)
        if worker.get("runtime_session_id") != channel.runtime_session_id:
            return state, "work_codex_quota_session_mismatch"
        if (_limit_ended_after_refusal(base_state)
            and not (state.get("source") == SOURCE_CODEX_APP_SERVER
                     and state.get("kind") in {"rate_limited", "out_of_tokens"})):
            # The recorded reset already ended this refusal. An optional
            # early-redemption reader (including its cached failure) cannot
            # disable the ordinary, durable one-wake reset recovery. A newer
            # native exhausted measurement still keeps its own hold.
            self._codex_quota_errors.pop(channel.worker_name, None)
            return base_state, ""
        account = field.worker_board_record(channel.worker_name).get("runtime_account") or {}
        email = str(account.get("email") or "")
        if not email:
            # Legacy registrations have no binding for this optional native
            # reader. They retain their existing limit/time-reset behavior;
            # an unbound read can never authorize an early release.
            return state, ""
        fingerprint = account_fingerprint(email)
        if (recorded.get("source") == SOURCE_CODEX_APP_SERVER
            and recorded.get("account_email_sha256") != fingerprint):
            self._codex_quota_refresh_at.pop(channel.worker_name, None)
        if time.monotonic() < self._codex_quota_refresh_at.get(channel.worker_name, 0):
            cached = merge_codex_quota(base_state, recorded, runtime_session_id=channel.runtime_session_id,
                                      now=now, use_credits=worker_use_credits(field.worker_board_record(channel.worker_name)))
            error = self._codex_quota_errors.get(channel.worker_name, "")
            record_wake(self._trace, "quota_cache", channel.worker_name, repeat=True,
                        reason="cache_error" if error else "cache_ok", error_code=error,
                        kind=(cached or {}).get("kind"), source=(cached or {}).get("source"),
                        quota_observed_at=recorded.get("observed_at"))
            return cached, error
        self._codex_quota_refresh_at[channel.worker_name] = time.monotonic() + QUOTA_REFRESH_SECONDS
        read_started = time.monotonic()
        record_wake(self._trace, "quota_read_started", channel.worker_name)
        try:
            observation = await self._codex_quota_reader(
                expected_email=email, runtime_session_id=channel.runtime_session_id,
            )
            if (observation.get("source") != SOURCE_CODEX_APP_SERVER
                or not observation.get("account_bound")
                or observation.get("account_email_sha256") != fingerprint
                or observation.get("runtime_session_id") != channel.runtime_session_id):
                raise DomainError("work_codex_quota_account_mismatch", "Native quota account binding changed.")
            if field.read_worker(channel.worker_name).get("runtime_session_id") != channel.runtime_session_id:
                raise DomainError("work_codex_quota_session_mismatch", "The registered native session changed during the read.")
            current_account = field.worker_board_record(channel.worker_name).get("runtime_account") or {}
            if account_fingerprint(current_account.get("email")) != fingerprint:
                raise DomainError("work_codex_quota_account_mismatch", "The registered native account changed during the read.")
            field.record_runtime_limit_state(channel.worker_name, observation)
            self._codex_quota_errors.pop(channel.worker_name, None)
        except DomainError as exc:
            self._codex_quota_errors[channel.worker_name] = exc.code
            record_wake(self._trace, "quota_read_finished", channel.worker_name,
                        reason="read_error", error_code=exc.code, seconds=time.monotonic() - read_started)
            return state, exc.code
        except Exception:  # a failed reader is unavailable, never permission to spend a turn
            self._codex_quota_errors[channel.worker_name] = "work_codex_quota_unavailable"
            record_wake(self._trace, "quota_read_finished", channel.worker_name,
                        reason="read_error", error_code="work_codex_quota_unavailable",
                        seconds=time.monotonic() - read_started)
            return state, "work_codex_quota_unavailable"
        merged = merge_codex_quota(base_state, observation, runtime_session_id=channel.runtime_session_id,
                                   now=utc_now(), use_credits=worker_use_credits(field.worker_board_record(channel.worker_name)))
        if (observation.get("kind") not in {"ok", "rate_limited", "out_of_tokens"}
            or not merged or (merged.get("source") == SOURCE_CODEX_APP_SERVER and merged.get("kind") == "unknown")
            or (observation.get("kind") == "ok" and merged.get("source") != SOURCE_CODEX_APP_SERVER)):
            self._codex_quota_errors[channel.worker_name] = "work_codex_quota_unmeasured"
            record_wake(self._trace, "quota_read_finished", channel.worker_name,
                        reason="read_unmeasured", error_code="work_codex_quota_unmeasured",
                        seconds=time.monotonic() - read_started)
            return merged, "work_codex_quota_unmeasured"
        record_wake(self._trace, "quota_read_finished", channel.worker_name,
                    reason="read_ok", seconds=time.monotonic() - read_started,
                    kind=(merged or {}).get("kind"), source=(merged or {}).get("source"),
                    quota_observed_at=observation.get("observed_at"))
        return merged, ""

    async def _pending_for_wake(
        self, field: SharedFieldStore, channel: WorkerChannelConfig
    ) -> tuple[list[str], dict[str, Any] | None, bool]:
        """Pending refs for a wake decision, the listener, and whether the mailbox was read.

        A wake still waiting in the native queue before its deadline answers
        with its own refs plus any inbox mail it does not name yet, read from
        those new files only, instead of a full mailbox read (W448 fix 3 and
        3b, :func:`_queued_wake_refs`).
        """

        listener = await self._channel_off_loop(
            channel, field.worker_listener_session, channel.worker_name
        )
        queued = _queued_wake_refs(listener)
        if queued is not None:
            # Fix 3b: mail delivered during the wait still joins the wake;
            # only the inbox files the wake does not name yet are read.
            added = await self._mail_scan_off_loop(
                channel, field.inbox_refs_not_in, channel.worker_name, queued
            )
            return [*queued, *added], listener, False
        pending_refs = await self._channel_off_loop(
            channel, field.pending_worker_mail_refs, channel.worker_name, wait=False
        )
        listener = await self._channel_off_loop(
            channel, field.worker_listener_session, channel.worker_name
        )
        return pending_refs, listener, True

    async def _notify_available_input(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        lock_wait: tuple[str, float] | None = None,
    ) -> dict[str, Any] | None:
        observer = getattr(self._trace, "wakes", None)
        check = observer.check(channel.worker_name) if isinstance(observer, WakeTrace) else nullcontext()
        with check:
            started = time.monotonic()
            if lock_wait is not None:
                reason, seconds = lock_wait
                record_wake(self._trace, "notify_lock", channel.worker_name, repeat=True,
                            reason=reason, seconds=seconds)
            outcome = "succeeded"
            try:
                return await self._notify_available_input_body(host, channel)
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except Exception:
                outcome = "error"
                raise
            finally:
                record_wake(self._trace, "check_finished", channel.worker_name, repeat=True,
                            reason=outcome, seconds=time.monotonic() - started)

    async def _notify_available_input_body(
        self, host: HostRelayConfig, channel: WorkerChannelConfig
    ) -> dict[str, Any] | None:
        def decision(reason: str, **fields: Any) -> None:
            record_wake(self._trace, "decision", channel.worker_name, repeat=True,
                        reason=reason, **fields)

        field = await self._channel_off_loop(channel, SharedFieldStore, host.field_root)
        try:
            listener = await self._channel_off_loop(
                channel, field.worker_listener_session, channel.worker_name
            )
        except DomainError as exc:
            if exc.code != "field_record_not_found":
                raise
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            decision("no_listener")
            return None
        if not listener or listener.get("state") == "detached":
            # Nobody to wake: no hold, so a later attach starts a fresh one (W334 review).
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            decision("detached")
            return None
        observed_subscription = listener.get("subscription")
        receipt = observed_subscription.get("last_wake_receipt") if isinstance(observed_subscription, Mapping) else None
        if isinstance(receipt, Mapping) and receipt.get("wake_id"):
            record_wake(self._trace, "ack_observed", channel.worker_name, repeat=True,
                        reason=receipt.get("state"), wake_id=receipt.get("wake_id"),
                        recorded_at=receipt.get("recorded_at"))
        queue_reconciliation = await self._reconcile_session_queue(
            host, channel, listener
        )
        try:
            pending_refs, listener, mailbox_read = await self._pending_for_wake(field, channel)
        except DomainError as exc:
            if exc.code != "field_record_not_found":
                raise
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            decision("no_listener")
            return queue_reconciliation
        if not pending_refs or not listener or listener.get("state") == "detached":
            # Nothing to wake for, or nobody to wake: no hold (W334).
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            decision("empty" if not pending_refs else "detached", pending=len(pending_refs or ()))
            return queue_reconciliation
        # W563 (Q2): only notices that need no action are pending: they wake
        # no turn and are received with the next wake or receive. Each message
        # is classified once (review of PR 535), and the hold is cleared as on
        # every other branch with nothing to wake for (W334).
        # A backlog mark or a wake deferral changes which pending mail is
        # quiet: classify again.
        mark = await self._channel_off_loop(channel, field.quiet_token, channel.worker_name)
        if self._quiet_mark.get(channel.worker_name, "") != mark:
            self._quiet_classified.pop(channel.worker_name, None)
            self._quiet_mark[channel.worker_name] = mark
        known = self._quiet_classified.setdefault(channel.worker_name, {})
        new = [ref for ref in pending_refs if ref not in known]
        if new:
            found = await self._mail_scan_off_loop(channel, field.quiet_mail_refs, channel.worker_name, new)
            known.update({ref: ref in found for ref in new})
        current = set(pending_refs)
        for ref in [ref for ref in known if ref not in current]:
            del known[ref]
        if all(known.get(ref) for ref in pending_refs):
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            decision("quiet", pending=len(pending_refs))
            return queue_reconciliation

        def wake_refs() -> list[str]:
            # W563 (Root, 6 October 08:44 UTC): a wake names only the mail
            # that is not quiet, the mail it wakes the session for. It used
            # to name the last MAX_WAKE_MESSAGE_REFS of every pending ref,
            # backlog included, in inbox-file order, so with 300 marked
            # messages the one current question was usually not named; a
            # wake-ack defers only named mail, and that question woke the
            # held session again after every acknowledgement. Mail read
            # after classification is not known yet and counts as not quiet.
            return [ref for ref in pending_refs if not known.get(ref, False)]

        async def push_wake(**kwargs: Any) -> dict[str, Any] | None:
            # A wake that would name nothing is not pushed (Ops' review of
            # #573): the only mail that was not quiet can be consumed between
            # the classification and the authoritative pending read.
            refs = wake_refs()
            if not refs:
                await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
                decision("empty", pending=0)
                return queue_reconciliation
            decision("eligible", pending=len(refs), message_refs=refs,
                     wake_id=kwargs.get("wake_id"), retried=bool(kwargs.get("retried")))
            return await self._notify_session(
                host, channel, event_kind="input.available", message_refs=refs, **kwargs,
            )

        async def mailbox_empty() -> bool:
            # W448 fix 3: a queued wake's refs stand in for the mailbox only on
            # the way to the deduplicated return. Every branch that records or
            # clears a hold, re-arms, or pushes decides on the mailbox itself,
            # and an empty one ends the cycle as it always did (review of #518).
            nonlocal pending_refs, mailbox_read
            if not mailbox_read:
                try:
                    pending_refs = await self._channel_off_loop(
                        channel, field.pending_worker_mail_refs, channel.worker_name, wait=False
                    )
                except DomainError as exc:
                    if exc.code != "field_record_not_found":
                        raise
                    pending_refs = []
                mailbox_read = True
            if not pending_refs:
                decision("empty", pending=0)
            return not pending_refs
        # W26: a wake to an agent the runtime says is out of tokens or rate
        # limited only piles up turns it cannot take. It waits for the reset
        # the runtime named, said once per reset in the log, and the mail
        # stays pending for the wake that follows the reset.
        now = utc_now()
        credit_policy = worker_use_credits(await self._channel_off_loop(
            channel, field.worker_board_record, channel.worker_name
        ))
        limit_state = session_with_limit_state(
            listener,
            runtime_kind=channel.runtime_kind,
            runtime_session_id=channel.runtime_session_id,
            now=now,
            use_credits=credit_policy,
            recorded=await self._channel_off_loop(
                channel, field.runtime_limit_state, channel.worker_name
            ),
        ).get("limit_state")
        limit_state, quota_error = await self._refresh_codex_quota(
            field, channel, limit_state, now=now,
        )
        # The bounded account read can yield. Do not wake a detached session or
        # stale captured work that ceased to be pending while it was running.
        # This second read is the authoritative one and runs in the channel's
        # store thread like the first: on the loop it held every channel for
        # about 3.4 s on a slow mailbox (W476, 2026-10-03).
        try:
            pending_refs, listener, mailbox_read = await self._pending_for_wake(field, channel)
        except DomainError as exc:
            if exc.code != "field_record_not_found":
                raise
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            decision("no_listener")
            return queue_reconciliation
        if not pending_refs or not listener or listener.get("state") == "detached":
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            decision("after_quota_empty" if not pending_refs else "detached", pending=len(pending_refs or ()))
            return queue_reconciliation
        if quota_error or (limit_state and limit_state.get("source") == SOURCE_CODEX_APP_SERVER
                           and limit_state.get("kind") in {"rate_limited", "out_of_tokens"}
                           and not limit_state.get("resets_at")):
            # A failed/unmeasured read or continued exhaustion never spends a
            # model turn. The next bounded read, not a tight native retry loop,
            # can establish capacity. Pending mail remains untouched.
            if await mailbox_empty():
                await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
                return queue_reconciliation
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=QUOTA_REFRESH_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
            hold = await self._channel_off_loop(
                channel, field.record_wake_hold, channel.worker_name,
                until=retry_at, pending=len(pending_refs),
            )
            if not quota_error:
                from .return_reconciliation import ReturnReconciliation
                await self._channel_off_loop(
                    channel, ReturnReconciliation(field, channel.worker_name).record_cause,
                    "quota_hold", {"hold_id": hold["hold_id"], "since": hold["since"],
                                   "kind": str((limit_state or {}).get("kind") or ""),
                                   "source": str((limit_state or {}).get("source") or "unknown")},
                )
            decision("quota_error" if quota_error else "quota_hold", pending=len(pending_refs),
                     message_refs=pending_refs, mailbox_read=mailbox_read,
                     error_code=quota_error, retry_at=retry_at, kind=(limit_state or {}).get("kind"),
                     source=(limit_state or {}).get("source"),
                     quota_observed_at=(limit_state or {}).get("observed_at"))
            return {"wake_deferred": True, "wake_deferred_until": retry_at,
                    "reason": quota_error or "agent_rate_limited"}
        deferred_until = wake_deferred_until(limit_state, now=now)
        if deferred_until:
            if await mailbox_empty():
                await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
                return queue_reconciliation
            # W334: the card shows the hold from this same decision.
            hold = await self._channel_off_loop(channel,
                field.record_wake_hold,
                channel.worker_name,
                until=deferred_until,
                pending=len(pending_refs),
            )
            from .return_reconciliation import ReturnReconciliation
            await self._channel_off_loop(
                channel, ReturnReconciliation(field, channel.worker_name).record_cause,
                "quota_hold", {"hold_id": hold["hold_id"], "since": hold["since"],
                               "until": deferred_until, "source": str((limit_state or {}).get("source") or "unknown")},
            )
            if self._limit_wake_deferrals.get(channel.worker_name) != deferred_until:
                self._limit_wake_deferrals[channel.worker_name] = deferred_until
                logger.warning(
                    "Problem Board wake deferred worker=%s reason=agent_rate_limited "
                    "until=%s pending=%d",
                    channel.worker_name,
                    deferred_until,
                    len(pending_refs),
                )
            decision("quota_hold", pending=len(pending_refs), retry_at=deferred_until,
                     message_refs=pending_refs, mailbox_read=mailbox_read,
                     kind=(limit_state or {}).get("kind"), source=(limit_state or {}).get("source"),
                     quota_observed_at=(limit_state or {}).get("observed_at"))
            return {
                **(queue_reconciliation or {}),
                "wake_deferred": True,
                "wake_deferred_until": deferred_until,
                "reason": "agent_rate_limited",
            }
        self._limit_wake_deferrals.pop(channel.worker_name, None)
        subscription = (
            dict(listener.get("subscription") or {})
            if isinstance(listener.get("subscription"), Mapping)
            else {}
        )
        if str(subscription.get("adapter") or "") == "session-owned-watch":
            # A Claude Code session is told by its own `pb worker watch`; there
            # is no native wake to attempt, so none is recorded, and inspect
            # no longer reads "wake delivery failed" (rehearsal, 2026-09-26).
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            decision("session_watch", pending=len(pending_refs))
            return None
        withheld = wake_withheld_by_reconciliation(queue_reconciliation, subscription)
        if withheld and await mailbox_empty():
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            return queue_reconciliation
        if not withheld:
            # W334: the wake is eligible again, so a hold ends here and only
            # here. A wake still withheld by reconciliation keeps its hold.
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
        elif await self._channel_off_loop(channel, field.wake_hold, channel.worker_name):
            await self._channel_off_loop(channel,
                field.record_wake_hold, channel.worker_name, until="", pending=len(pending_refs)
            )
        if withheld:
            # Every withheld wake is said out loud. On 2026-09-23 Codex
            # sessions sat without a wake for minutes and the log had no line
            # about it, so the cause could only be read from the queue database.
            decision("queue_withheld", pending=len(pending_refs),
                     message_refs=pending_refs, mailbox_read=mailbox_read,
                     wake_id=subscription.get("outstanding_wake_id"))
            logger.warning(
                "Problem Board wake withheld worker=%s reason=%s detail=%s "
                "prior_wake=%s prior_state=%s pending=%d",
                channel.worker_name,
                withheld,
                _reconciliation_detail(queue_reconciliation),
                str(subscription.get("outstanding_wake_id") or ""),
                str(subscription.get("wake_delivery_state") or ""),
                len(pending_refs),
            )
            return queue_reconciliation
        if queue_reconciliation is not None and not queue_reconciliation.get("reconciled"):
            logger.warning(
                "Problem Board wake proceeds although the queue listing failed "
                "worker=%s detail=%s: no earlier wake is in doubt, so a duplicate "
                "is not possible",
                channel.worker_name,
                _reconciliation_detail(queue_reconciliation),
            )
        outstanding_wake_id = str(
            subscription.get("outstanding_wake_id") or ""
        )
        if outstanding_wake_id and _limit_ended_after_refusal(limit_state):
            if await mailbox_empty():
                await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
                return queue_reconciliation
            # W390: the wake was refused for usage, not ignored, and that
            # limit has ended: one more push, once per ended limit.
            if await self._channel_off_loop(channel,
                field.rearm_limit_consumed_wake,
                channel.worker_name,
                wake_id=outstanding_wake_id,
                refused_at=str(limit_state.get("refused_at") or limit_state.get("observed_at") or ""),
                cleared_at=str(limit_state.get("cleared_at") or ""),
                quota_observed_at=(str(limit_state.get("observed_at") or "")
                                   if limit_state.get("source") == SOURCE_CODEX_APP_SERVER else ""),
                runtime_session_id=channel.runtime_session_id,
            ):
                logger.warning(
                    "Problem Board wake re-armed worker=%s wake_id=%s reason=limit_ended "
                    "refusal=%s cleared_at=%s pending=%d",
                    channel.worker_name,
                    outstanding_wake_id,
                    limit_state.get("refusal"),
                    limit_state.get("cleared_at"),
                    len(pending_refs),
                )
                listener = (
                    await self._channel_off_loop(
                        channel, field.worker_listener_session, channel.worker_name
                    )
                ) or {}
                subscription = (
                    dict(listener.get("subscription") or {})
                    if isinstance(listener.get("subscription"), Mapping)
                    else {}
                )
        if outstanding_wake_id:
            coalesced = await self._channel_off_loop(channel,
                field.coalesce_worker_session_wake,
                channel.worker_name,
                message_refs=wake_refs(),
                wake_id=outstanding_wake_id,
            )
            if coalesced is None:
                listener = (
                    await self._channel_off_loop(
                        channel, field.worker_listener_session, channel.worker_name
                    )
                ) or {}
                subscription = (
                    dict(listener.get("subscription") or {})
                    if isinstance(listener.get("subscription"), Mapping)
                    else {}
                )
                outstanding_wake_id = str(
                    subscription.get("outstanding_wake_id") or ""
                )
                if not outstanding_wake_id:
                    if await mailbox_empty():
                        await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
                        return queue_reconciliation
                    return await push_wake()
                coalesced = await self._channel_off_loop(channel,
                    field.coalesce_worker_session_wake,
                    channel.worker_name,
                    message_refs=wake_refs(),
                    wake_id=outstanding_wake_id,
                )
            if coalesced is not None:
                subscription = dict(coalesced.get("subscription") or {})
            # An outstanding wake in any state waits for its deadline. Past it,
            # the relay asks the store to prepare a retry, and the store decides
            # by state: a failed submission is retried, a consumed one once, a
            # queued one never, since the native queue still holds the first
            # and a second would hand the session two turns. A refusal
            # comes back as wake_not_queued with reconciliation requested, so
            # the queue is re-read instead. Until 2026-09-19 a "delivered"
            # state returned here for every later message and the record
            # never moved again.
            deadline = str(subscription.get("wake_ack_deadline_at") or "")
            if _deadline_passed(deadline):
                if await mailbox_empty():
                    await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
                    return queue_reconciliation
                return await push_wake(
                    wake_id=outstanding_wake_id,
                    retried=True,
                )
            wake_state = str(subscription.get("wake_delivery_state") or "")
            decision("coalesced", pending=len(pending_refs), wake_id=outstanding_wake_id,
                     message_refs=pending_refs, retry_at=deadline, mailbox_read=mailbox_read)
            logger.info(
                "Problem Board wake deduplicated worker=%s wake_id=%s state=%s "
                "retry_at=%s pending=%d mailbox=%s",
                channel.worker_name,
                outstanding_wake_id,
                wake_state,
                deadline,
                len(pending_refs),
                "read" if mailbox_read else "unread_queued_wake",
            )
            return {
                "adapter": str(subscription.get("adapter") or "unknown"),
                "state": str(subscription.get("state") or "unknown"),
                "event_kind": "input.available",
                "delivered": wake_state == "queued",
                "wake_state": wake_state,
                "deduplicated": True,
                "wake_id": outstanding_wake_id,
                "retry_at": deadline,
            }
        if await mailbox_empty():
            await self._channel_off_loop(channel, field.clear_wake_hold, channel.worker_name)
            return queue_reconciliation
        return await push_wake()

    @staticmethod
    def _record_authorization(
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        observation: Mapping[str, Any],
    ) -> None:
        try:
            SharedFieldStore(host.field_root).record_worker_authorization(
                channel.worker_name,
                state=str(observation.get("state") or "connection_unavailable"),
                reason=str(observation.get("error_code") or ""),
                action=str(observation.get("action") or "retry"),
                control_plane_state="pending_authorization",
            )
        except DomainError as exc:
            if exc.code != "field_record_not_found":
                raise

    @staticmethod
    def _profile_entry(
        host: HostRelayConfig, channel: WorkerChannelConfig
    ) -> Mapping[str, Any] | None:
        """The channel's local profile record, read without any credential."""

        root = host.connection_hub_state_root
        if root is None:
            return None
        try:
            data = json.loads((root / "profiles.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        profiles = data.get("profiles") if isinstance(data, Mapping) else None
        entries = profiles.values() if isinstance(profiles, Mapping) else (profiles or [])
        for entry in entries:
            if isinstance(entry, Mapping) and str(entry.get("name") or "") == channel.profile:
                return entry
        return None

    @classmethod
    def _profile_fingerprint(
        cls, host: HostRelayConfig, channel: WorkerChannelConfig
    ) -> str:
        """Non-secret identity of the channel's local profile record.

        ``pb worker authorize`` rewrites the record (a new ``updated_at``, or a
        new profile), so a change here is the signal that a pending channel is
        worth one more gateway call.
        """

        entry = cls._profile_entry(host, channel)
        if entry is None:
            return ""
        return "|".join(
            str(entry.get(key) or "")
            for key in ("access_id", "credential_ref", "updated_at", "record_version")
        )

    @classmethod
    def _card_fingerprint(
        cls, host: HostRelayConfig, channel: WorkerChannelConfig
    ) -> str:
        """Non-secret identity of the Card the channel's profile is bound to.

        A token refresh rewrites ``updated_at`` for the same Card, so this
        leaves it out: only a different Card, credential slot, endpoint or
        authentication kind means an open session belongs to another Card.
        """

        entry = cls._profile_entry(host, channel)
        if entry is None:
            return ""
        return "|".join(
            str(entry.get(key) or "")
            for key in ("access_id", "credential_ref", "endpoint", "auth_type")
        )

    def _still_bound(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        session: _ChannelSession,
    ) -> bool:
        """``_session_matches`` for a session about to be kept; unreadable means no."""

        try:
            return self._session_matches(host, channel, session, require_card=False)
        except Exception:  # noqa: BLE001 - a kept session must prove its binding
            logger.warning(
                "Problem Board relay channel lifecycle event=binding_unreadable "
                "worker_name=%s: the session is not kept",
                channel.worker_name,
                exc_info=True,
            )
            return False

    async def _open_project_clients(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        stack: AsyncExitStack,
        *,
        replacement_epoch: int,
        stacks: dict[str, AsyncExitStack] | None = None,
    ) -> dict[str, Any]:
        """One connection per further project's Card; one that fails is left out (W1060 R2).

        A revoked, expired or unreachable project Card must not take down the
        agent's own channel and inbox. Each opens in its own stack, entered into
        the session's only once it is open; a failure is logged and that project's
        calls are then refused locally, never sent with another Card.
        """

        clients: dict[str, Any] = {}
        for project_ref, project_profile in sorted(channel.project_profiles.items()):
            opened = await self._open_project_card(host, channel, project_ref, project_profile,
                                                   replacement_epoch=replacement_epoch)
            if opened is None:
                continue
            clients[project_ref], own_stack = opened
            stack.push_async_callback(own_stack.aclose)
            if stacks is not None:
                stacks[project_ref] = own_stack
        return clients

    async def _open_project_card(
        self, host: HostRelayConfig, channel: WorkerChannelConfig, project_ref: str, project_profile: str, *,
        replacement_epoch: int,
    ) -> tuple[Any, AsyncExitStack] | None:
        """One further project's Card connection on its own stack, not yet registered anywhere (W1060 R2, W1116).

        A failure, or a cancellation, closes whatever the open had entered; the caller registers the stack.
        """

        own_stack = AsyncExitStack()
        try:
            client = await own_stack.enter_async_context(
                self.connector(host, replace(channel, profile=project_profile), replacement_epoch=replacement_epoch)
            )
        except asyncio.CancelledError:
            await own_stack.aclose()
            raise
        except Exception as exc:  # noqa: BLE001 - one project's Card never fails the channel
            await own_stack.aclose()
            code = self._failure_code(exc)
            logger.warning(
                "Problem Board project Card unavailable worker=%s project=%s code=work_relay_project_card_unavailable "
                "cause=%s",
                channel.worker_name,
                project_ref,
                code,
            )
            self._note_project_card(channel.worker_name, project_ref, code)
            return None
        self._note_project_card(channel.worker_name, project_ref, "")
        return client, own_stack

    def _spawn_project_close(
        self, session: Any, channel: WorkerChannelConfig, project_ref: str, stack: AsyncExitStack,
    ) -> asyncio.Task[Any]:
        """Close one project Card's stack in a task the session owns (review of #1060).

        AsyncExitStack consumes a callback before awaiting it, and the Data Bus client marks itself closed
        before its own awaits, so an interrupted close could never be retried: the close must outlive a
        cancelled repair. The session joins these tasks before its own stack closes.
        """

        closes = getattr(session, "project_closes", None)
        if closes is None:
            closes = set()
            try:
                session.project_closes = closes
            except AttributeError:
                pass
        task = asyncio.get_running_loop().create_task(self._close_project_stack(channel, project_ref, stack))
        closes.add(task)
        task.add_done_callback(closes.discard)
        return task

    async def _close_project_stack(self, channel: WorkerChannelConfig, project_ref: str, stack: AsyncExitStack) -> None:
        try:
            await asyncio.wait_for(stack.aclose(), timeout=PROJECT_CARD_OPEN_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a stale connection that will not close is logged, never fatal
            logger.warning(
                "Problem Board project Card close failed worker=%s project=%s code=work_relay_project_card_close_failed "
                "error=%s", channel.worker_name, project_ref, type(exc).__name__)

    def _schedule_project_card_repair(
        self, host: HostRelayConfig, channel: WorkerChannelConfig, session: "_ChannelSession",
    ) -> asyncio.Task[Any] | None:
        """Start the repair for this worker unless one is running; never awaited by the channel poll (W1116)."""

        if not getattr(channel, "project_profiles", None):
            return None
        tasks = self.__dict__.setdefault("_project_card_repairs", {})
        running = tasks.get(channel.worker_name)
        if running is not None and not running.done():
            return running
        task = asyncio.get_running_loop().create_task(self._repair_project_clients(host, channel, session))
        tasks[channel.worker_name] = task

        def finished(done: asyncio.Task[Any]) -> None:
            if not done.cancelled() and done.exception() is not None:
                logger.warning(
                    "Problem Board project Card repair failed worker=%s code=work_relay_project_card_repair_failed "
                    "error=%s", channel.worker_name, type(done.exception()).__name__)

        task.add_done_callback(finished)
        return task

    async def _repair_project_clients(
        self, host: HostRelayConfig, channel: WorkerChannelConfig, session: "_ChannelSession",
    ) -> None:
        """Open, inside the live session, each further project Card that failed when the session opened (W1116).

        Before this a Card that failed once (01:35Z, oauth_challenge_not_advertised during a platform restart)
        stayed missing until the relay restarted. Each missing Card is retried on a backoff, never touching the
        agent's own channel; an opened one joins the session's and the adapter's project clients, and every
        attempt is logged with its code.
        """

        profiles = dict(getattr(channel, "project_profiles", None) or {})
        clients = getattr(session, "project_clients", None)
        status_book = getattr(self, "_channel_status", None)
        if status_book is not None:
            # W1140: projects the board refuses this agent's Card for (work_worker_card_not_bound), each by name, so
            # pb status says which project needs its owner's re-link while the others keep working.
            causes = dict(getattr(getattr(session, "adapter", None), "_card_missing_causes", None) or {})
            status_book.note_projects_refused(
                channel.worker_name, sorted(ref for ref, code in causes.items() if code == "work_worker_card_not_bound"))
        if clients is None:
            return
        if not profiles:
            book = getattr(self, "_channel_status", None)
            if book is not None:
                book.note_project_cards_unavailable(channel.worker_name, [])
            return
        adapter_clients = getattr(session.adapter, "project_clients", {})
        for ref in sorted(profiles):
            if ref in clients and project_card_state(clients[ref]) == "down":
                # Review of #1060: a Card that opened and then dropped past its own recovery is replaced, and its
                # connection is closed now, not when the whole session closes.
                clients.pop(ref, None)  # type: ignore[attr-defined]
                adapter_clients.pop(ref, None)
                stale = getattr(session, "project_stacks", {}).pop(ref, None)
                if stale is not None:
                    await asyncio.shield(self._spawn_project_close(session, channel, ref, stale))
                logger.warning(
                    "Problem Board project Card dropped worker=%s project=%s code=work_relay_project_card_unavailable "
                    "cause=down",
                    channel.worker_name, ref,
                )
                self._note_project_card(channel.worker_name, ref, "project_card_down")
        missing = sorted(ref for ref in profiles if ref not in clients)
        retries = self.__dict__.setdefault("_project_card_retries", {}).setdefault(channel.worker_name, {})
        for ref in list(retries):
            if ref not in missing:
                retries.pop(ref, None)
        now = time.monotonic()
        for ref in missing:
            due, attempt = retries.get(ref, (now + PROJECT_CARD_RETRY_SECONDS[0], 0))
            if ref not in retries:
                retries[ref] = (due, attempt)  # the failure at open is the first attempt
            if now < due:
                continue
            try:
                result = await asyncio.wait_for(
                    self._open_project_card(host, channel, ref, profiles[ref],
                                            replacement_epoch=session.replacement_epoch),
                    timeout=PROJECT_CARD_OPEN_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Problem Board project Card unavailable worker=%s project=%s code=work_relay_project_card_unavailable "
                    "cause=open_timeout",
                    channel.worker_name, ref,
                )
                result = None
            if result is not None and (getattr(session, "closing", False)
                                       or getattr(self, "_sessions", {}).get(channel.worker_name, session) is not session):
                # Review of #1060: the session was replaced or is closing while the Card opened; never register on it.
                await asyncio.shield(self._spawn_project_close(session, channel, ref, result[1]))
                return
            if result is not None:
                client, own_stack = result
                session.stack.push_async_callback(own_stack.aclose)
                getattr(session, "project_stacks", {})[ref] = own_stack
                clients[ref] = client  # type: ignore[index]
                adapter_clients[ref] = client
                retries.pop(ref, None)
                logger.info(
                    "Problem Board project Card reconnected worker=%s project=%s code=work_relay_project_card_reconnected "
                    "attempt=%d",
                    channel.worker_name, ref, attempt + 1,
                )
            else:
                # Review of #1060: the delay starts when the attempt ends, so a slow failure keeps its backoff.
                delay = PROJECT_CARD_RETRY_SECONDS[min(attempt + 1, len(PROJECT_CARD_RETRY_SECONDS) - 1)]
                retries[ref] = (time.monotonic() + delay, attempt + 1)
        book = getattr(self, "_channel_status", None)
        if book is not None:
            book.note_project_cards_unavailable(
                channel.worker_name,
                [ref for ref in profiles if ref not in clients or project_card_state(clients[ref]) != "up"])
        failures = self.__dict__.setdefault("_project_card_failures", {}).setdefault(channel.worker_name, {})
        for ref in list(failures):
            if ref not in profiles:
                failures.pop(ref, None)

    def _note_project_card(self, worker_name: str, project_ref: str, code: str) -> None:
        """W1140: a further project's Card opened (``code`` empty) or failed with ``code``; the first failure's time
        is kept until it opens again."""

        failures = self.__dict__.setdefault("_project_card_failures", {}).setdefault(worker_name, {})
        if not code:
            failures.pop(project_ref, None)
            return
        _old, first, since = failures.get(project_ref, ("", time.monotonic(), utc_now()))
        failures[project_ref] = (code, first, since)

    def project_states_for(self, channel: WorkerChannelConfig) -> dict[str, dict[str, str]]:
        """W1140: this agent's further projects' Card states for its heartbeat, ``{ref: {state, code, since}}``.

        ``up`` unless the project's Card has failed for longer than ``PROJECT_STATE_GRACE_SECONDS``: a Card that
        recovers by itself (a platform restart, a token refresh) never shows a person anything. An expiry is
        ``card_expired``, any other lasting failure ``card_refused``. Every state concerns that project only: the
        heartbeat itself travels on the agent's own Card.
        """

        profiles = dict(getattr(channel, "project_profiles", None) or {})
        failures = self.__dict__.get("_project_card_failures", {}).get(channel.worker_name, {})
        now = time.monotonic()
        states: dict[str, dict[str, str]] = {}
        for ref in sorted(profiles):
            failure = failures.get(ref)
            if failure is None or now - failure[1] < PROJECT_STATE_GRACE_SECONDS:
                states[ref] = {"state": "up", "code": "", "since": ""}
                continue
            code, _first, since = failure
            state = "card_expired" if "expired" in code else "card_refused"
            states[ref] = {"state": state, "code": code[:120], "since": since}
        return states

    def _observe_project_attendance(self, channel: WorkerChannelConfig, attending: Sequence[str]) -> list[str]:
        """Follow the board's attendance for this agent's further projects; the session then reopens.

        W1140: first re-record any attended further project whose mapping this host lost while Connection Hub
        still holds its Card (no person, no consent); then forget a project the agent left (W1060 R1).
        """

        identity = WorkerSessionIdentity.create(channel.runtime_kind, channel.runtime_session_id)
        try:
            from .authorization import recover_project_profiles

            recovered = recover_project_profiles(self.config_path, identity=identity, attending=attending)
        except Exception as exc:  # noqa: BLE001 - a repair that cannot run now is tried at the next read
            logger.warning("Problem Board project profile repair failed worker=%s error=%s", channel.worker_name,
                           type(exc).__name__)
            recovered = []
        if not channel.project_profiles and not recovered:
            return []
        left = observe_worker_project_attendance(self.config_path, identity=identity, attending=attending)
        for project_ref in left:
            logger.info(
                "Problem Board project left worker=%s project=%s: its profile was forgotten",
                channel.worker_name,
                project_ref,
            )
        return left

    def _session_matches(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        session: _ChannelSession,
        *,
        require_card: bool,
        card: str | None = None,
    ) -> bool:
        """Whether ``session`` is the one opened for this channel and Card.

        Both paths that drain coordinate requests ask this: the
        cycle before it reuses a cached session, the side server before it
        starts a drain. A different profile, native channel identity or bound
        Card means the session belongs to what was replaced.

        ``require_card`` fails closed on an unknown Card: the side server
        carries nothing unless both the Card at open and the Card now were
        read and agree, so an unreadable profile leaves the request to the
        cycle. The cycle reopens on any change, including a Card that became
        unreadable, and keeps a session only when neither read found a Card,
        which is a host without a local profile store, where the open had
        nothing to bind to either.
        """

        if (
            session.closing
            or session.profile != channel.profile
            or dict(getattr(session, "project_profiles", None) or {}) != dict(channel.project_profiles)
            or session.channel_identity != channel.worker_identity
        ):
            return False
        # ``card`` is the fingerprint a caller already read off the loop.
        current = self._card_fingerprint(host, channel) if card is None else card
        if require_card:
            return bool(session.card_fingerprint) and session.card_fingerprint == current
        return session.card_fingerprint == current

    def _record_channel_failure(
        self, pacing: RelayPacing, worker_name: str, error: BaseException
    ) -> float:
        """Back a failed channel off: quickly when only the handshake timed out
        or the runtime is not there, with the doubling otherwise."""

        handshake = is_namespace_handshake_timeout(error)
        session = getattr(self, "_sessions", {}).get(worker_name)
        retained_connected = bool(
            self._failure_code(error) == "data_bus_outcome_unknown"
            and session is not None
            and _transport_retained(session)
        )
        return pacing.record_failure(
            worker_name,
            HANDSHAKE_TIMEOUT_REASON if handshake else self._failure_code(error),
            handshake_timeout=handshake,
            runtime_unavailable=not handshake and is_runtime_unavailable(error),
            credential=credential_refused(error),
            retained_connected=retained_connected,
        )

    @staticmethod
    def _cycle_next_poll(
        next_poll_seconds: Sequence[int],
        failures: Sequence[BaseException],
        pacing: RelayPacing,
    ) -> int | None:
        """The seconds until the next cycle, or None for the base interval.

        The fastest attending channel sets the machine cycle. A failed channel
        keeps the base interval so its reconnect is not delayed. A channel
        waiting on the runtime pulls the cycle to its retry, whatever else
        failed, so a runtime that came back is seen within seconds.
        """

        candidates: list[int] = []
        if next_poll_seconds and not failures:
            candidates.append(min(next_poll_seconds))
        soonest = pacing.soonest_runtime_retry_seconds()
        if soonest is not None:
            candidates.append(max(1, math.ceil(soonest)))
        return min(candidates) if candidates else None

    @staticmethod
    def _failure_code(error: BaseException) -> str:
        code = str(getattr(error, "code", "") or "")
        if code:
            return code
        if is_descriptor_exhaustion(error):
            # A raw Errno 24 from a field-file read reaches this line
            # without passing through staged_failure.
            return "work_relay_descriptor_exhausted"
        return type(error).__name__

    @staticmethod
    def _failure_evidence(error: BaseException) -> dict[str, Any]:
        raw = getattr(error, "details", None)
        details = dict(raw) if isinstance(raw, Mapping) else {}
        evidence: dict[str, Any] = {}
        for key in (
            "method", "url", "server_reason", "failure_kind", "operation", "target",
            "transport_message_id", "transport_phase", "request_scope", "socket_id",
            "socket_id_at_failure",
        ):
            value = str(details.get(key) or "").strip()
            if value:
                evidence[key] = value
        for key in (
            "ingress_accepted", "transport_replayed", "connection_active",
            "ingress_ack_received", "connection_active_at_failure",
            "disconnected_during_request",
        ):
            if isinstance(details.get(key), bool):
                evidence[key] = details[key]
        for key in ("connection_generation", "connection_generation_at_failure"):
            try:
                if details.get(key) is not None:
                    evidence[key] = max(0, int(details[key]))
            except (TypeError, ValueError):
                pass
        status = details.get("status") if isinstance(error, RelayStageError) else details.get(
            "status", getattr(error, "status", None)
        )
        try:
            if status is not None and str(status).strip():
                evidence["status"] = int(status)
        except (TypeError, ValueError):
            pass
        for key in ("elapsed_seconds", "timeout_seconds", "timer_overrun_seconds"):
            try:
                if details.get(key) is not None:
                    evidence[key] = round(max(0.0, float(details[key])), 3)
            except (TypeError, ValueError):
                pass
        return evidence

    @classmethod
    def _authorization_failure_observation(cls, error: BaseException) -> dict[str, Any]:
        observation = authorization_observation(error)
        observation["error_type"] = failure_type(error)
        observation["message"] = failure_message(error)
        request = cls._failure_evidence(error)
        if request:
            observation["request"] = request
        return observation

    @classmethod
    def _record_relay_channel_degraded(
        cls,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        error: BaseException,
    ) -> None:
        try:
            SharedFieldStore(host.field_root).record_relay_channel_degraded(
                channel.worker_name,
                code=cls._failure_code(error),
                message=failure_message(error),
                request=cls._failure_evidence(error),
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "Could not persist the degraded relay channel worker=%s error_code=%s",
                channel.worker_name,
                cls._failure_code(error),
                exc_info=True,
            )

    async def _record_relay_channel_recovered(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
    ) -> None:
        field = SharedFieldStore(host.field_root)
        try:
            field.record_relay_channel_recovered(channel.worker_name)
            pending = field.pending_relay_degraded_intervals(channel.worker_name)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Could not close the degraded relay channel worker=%s",
                channel.worker_name,
                exc_info=True,
            )
            return
        if not pending:
            return
        session = self._sessions.get(channel.worker_name)
        if session is None:
            return
        try:
            published = await session.adapter.publish_relay_degraded_intervals(pending)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Recovered relay channel could not publish its prior degraded interval "
                "worker=%s error_code=%s",
                channel.worker_name,
                self._failure_code(exc),
            )
            return
        accepted = published.get("remote", {}).get("relay_degraded_intervals")
        if not isinstance(accepted, list):
            logger.info(
                "Recovered relay channel offered prior degraded intervals, but the "
                "control plane has not acknowledged that field worker=%s",
                channel.worker_name,
            )
            return
        field.mark_relay_degraded_intervals_published(
            channel.worker_name,
            [item for item in accepted if isinstance(item, Mapping)],
        )

    async def _open_session(
        self, host: HostRelayConfig, channel: WorkerChannelConfig
    ) -> _ChannelSession:
        replacement_epoch = self._replacement_epochs.get(channel.worker_name, 0) + 1
        self._replacement_epochs[channel.worker_name] = replacement_epoch
        logger.info(
            "Problem Board relay channel lifecycle event=opening worker_name=%s "
            "channel_identity=%s replacement_epoch=%d",
            channel.worker_name,
            channel.worker_identity,
            replacement_epoch,
        )
        # Read before connecting: a Card replaced while the connection opens
        # leaves this session with the old identity, so it is refused beside
        # the cycle rather than trusted.
        # In a thread (W456 criterion 4, Infra's review of cf48: a slow profile
        # read here held the shared loop 0.8 s). Still read fresh, before the
        # connection opens, so the identity fence is unchanged.
        card_fingerprint = await self._channel_off_loop(channel, self._card_fingerprint, host, channel)
        # Readers of a failed channel see this attempt running rather than a
        # retry time already past (W461). Success clears the whole record
        # below; failure and cancellation clear the mark in the handler.
        self._pacing.record_attempt_started(channel.worker_name)
        stack = AsyncExitStack()
        try:
            client = await stack.enter_async_context(
                self.connector(
                    host,
                    channel,
                    replacement_epoch=replacement_epoch,
                )
            )
            project_stacks: dict[str, AsyncExitStack] = {}
            project_clients = await self._open_project_clients(
                host, channel, stack, replacement_epoch=replacement_epoch, stacks=project_stacks)
            adapter = ProblemBoardHostRelayAdapter(
                config=RelayConfig.from_host_channel(
                    host, channel, project_id="attendance"
                ),
                field=SharedFieldStore(host.field_root),
                client=client,
                trace=self._trace,
                # W763: a Claude session's own profile, never the global
                # login, once the session is bound to one.
                runtime_account_reader=(
                    (lambda: read_session_account(channel.claude_profile))
                    if channel.runtime_kind == "claude-code"
                    else (lambda: read_runtime_account(channel.runtime_kind))
                ),
                outbox_drain_lock=self._outbox_drain_lock(
                    channel.worker_name
                ),
                workspace_sizes=self._workspace_sizes,
                console_message_counts=self._console_message_counts,
                work_measures=self._work_measures,
                store_executor=self._store_executors.for_channel(channel.worker_name),
                project_clients=project_clients,
                project_profiles=dict(channel.project_profiles),
                own_profile=channel.profile,
                # W1140: always observed, so a lost further-project mapping is re-recorded from Connection Hub.
                project_attendance=(
                    lambda attending, channel=channel: self._observe_project_attendance(channel, attending)
                ),
                transcription_notice=self._transcriber.notice,
                card_link_notice=self._card_link_notice,
                host_settings_notice=self._host_settings_notice,
                extra_capabilities=self._transcriber.capabilities,
                core_view_direct=self._core_view_direct_call(host, channel),
                project_states=(lambda channel=channel: self.project_states_for(channel)),
                terminal_input=self._terminal_input_for(host, channel),
            )
        except BaseException as exc:
            self._pacing.record_attempt_ended(channel.worker_name)
            await stack.aclose()
            if isinstance(exc, Exception):
                error_type = failure_type(exc)
                error_code = self._failure_code(exc)
                message = failure_message(exc)
                expected_profile_absence = (
                    self._authorization_failure_observation(exc).get("state")
                    == PROFILE_METADATA_ABSENT
                )
                signature = (error_type, error_code, message)
                if (
                    not expected_profile_absence
                    or self._expected_open_failure_signatures.get(
                        channel.worker_name
                    )
                    != signature
                ):
                    logger.warning(
                        "Problem Board relay channel lifecycle event=open_failed "
                        "worker_name=%s channel_identity=%s replacement_epoch=%d "
                        "error_type=%s error_code=%s message=%s",
                        channel.worker_name,
                        channel.worker_identity,
                        replacement_epoch,
                        error_type,
                        error_code,
                        message,
                        exc_info=not expected_profile_absence,
                    )
                if expected_profile_absence:
                    self._expected_open_failure_signatures[
                        channel.worker_name
                    ] = signature
            else:
                logger.warning(
                    "Problem Board relay channel lifecycle event=open_failed "
                    "worker_name=%s channel_identity=%s replacement_epoch=%d",
                    channel.worker_name,
                    channel.worker_identity,
                    replacement_epoch,
                    exc_info=True,
                )
            raise
        self._expected_open_failure_signatures.pop(channel.worker_name, None)
        session = _ChannelSession(
            profile=channel.profile,
            worker_name=channel.worker_name,
            channel_identity=channel.worker_identity,
            replacement_epoch=replacement_epoch,
            stack=stack,
            adapter=adapter,
            card_fingerprint=card_fingerprint,
            project_profiles=dict(channel.project_profiles),
            project_clients=project_clients,
            project_stacks=project_stacks,
        )
        logger.info(
            "Problem Board relay channel lifecycle event=opened worker_name=%s "
            "channel_identity=%s replacement_epoch=%d",
            session.worker_name,
            session.channel_identity,
            session.replacement_epoch,
        )
        # An open channel has no failure on record. The pacing record is
        # otherwise removed only by the cycle's record_success after a
        # completed poll, and until then pb status and the pb coordinate
        # admission read it as "not open now" and refuse a channel that is
        # open (W274: three minutes seven seconds after a relay restart on
        # 2026-09-22, while the first cycle came round).
        self._pacing.record_success(channel.worker_name)
        self._sweep_card_links_once(host, channel)
        self._resume_host_settings_once(host)
        return session

    def _card_links_for(self, host: HostRelayConfig, worker_name: str) -> card_link.CardLinks:
        links = self._card_links.get(worker_name)
        if links is None:
            links = card_link.CardLinks(Path(host.field_root) / "card-links" / f"{worker_name}.json")
            self._card_links[worker_name] = links
        return links

    def _own_card_call(self, host: HostRelayConfig, channel: WorkerChannelConfig):
        """A call with the agent's own Card over its live Data Bus channel (W1083 live, 2 Dec).

        Connection Hub's MCP guard, which ``_coordinate_direct`` goes through, checks the Card's own operation list;
        an agent whose Card predates the card link operations is refused there (``operation_not_consented``) before
        the board sees the call. The Data Bus admits any active Card for the board and leaves the decision to the
        board, as for every other relay call (transcription included), and keeps one transport identity across a
        resend. Without a live channel the call falls back to the direct path.
        """

        async def call(*, action: str, object_ref: str, payload: Mapping[str, Any],
                       transport_request_id: str = "") -> Any:
            session = self._sessions.get(channel.worker_name)
            client = None if session is None or session.closing else session.adapter.client
            if client is not None and getattr(client, "connected", True):
                with_identity = getattr(client, "action_with_transport_identity", None)
                if transport_request_id and callable(with_identity):
                    return await with_identity(object_ref=object_ref, action=action, payload=dict(payload),
                                               transport_request_id=transport_request_id)
                return await client.action(object_ref=object_ref, action=action, payload=dict(payload))
            from .cli import _coordinate_direct  # lazy: cli imports this module

            return await _coordinate_direct(config=host, channel=channel, action=action, object_ref=object_ref,
                                            payload=dict(payload), transport_request_id=transport_request_id)

        return call

    def _new_card_call(self, host: HostRelayConfig, channel: WorkerChannelConfig):
        """A call with a further project's **new** Card over a Data Bus connection opened with it, for this call only
        (W1083 live, 2 Dec, try 4: Connection Hub's MCP guard refused card_ready because the new Card's own operation
        list, taken from that project's preset, does not name it; the Data Bus admits the active Card)."""

        async def call(*, project_profile: str, action: str, object_ref: str, payload: Mapping[str, Any]) -> Any:
            epoch = self._replacement_epochs.get(channel.worker_name, 0)
            logger.info("Problem Board card link new-Card call worker=%s action=%s transport=data_bus",
                        channel.worker_name, action)
            async with self.connector(host, replace(channel, profile=project_profile),
                                      replacement_epoch=epoch) as client:
                return await client.action(object_ref=object_ref, action=action, payload=dict(payload))

        return call

    def _card_link_report(self, host: HostRelayConfig, channel: WorkerChannelConfig, project_ref: str):
        """The report callable for one link: the agent's own Card, object the project being linked."""

        call = self._own_card_call(host, channel)

        async def report(payload: Mapping[str, Any]) -> Any:
            # One transport identity per link and state: a resend after a lost outcome replays the stored answer.
            identity = f"card-link-{payload.get('link_id')}-{payload.get('state')}"
            return await call(action=card_link.REPORT_ACTION, object_ref=project_ref, payload=dict(payload),
                              transport_request_id=identity)

        return report

    def _card_link_discard(self, channel: WorkerChannelConfig):
        """End the pending project Card a link took (review P1): its channel record and its Connection Hub profile."""

        async def discard(project_ref: str, access_id: str = "", since: str = "") -> Any:
            from .authorization import discard_project_card

            return await discard_project_card(self.config_path, profile_name=channel.profile, project_ref=project_ref,
                                              access_id=access_id, since=since)

        return discard

    def _card_link_notice(self, worker_name: str, link: Any) -> tuple[bool, str, str]:
        """W1083: run (or cancel) a card link the owner started from the board, on this machine."""

        host = HostRelayConfig.load(self.config_path)
        channel = next((item for item in host.workers if item.worker_name == worker_name), None)
        if channel is None:
            return False, "card link refused: no channel for this worker here", "work_relay_worker_not_enrolled"
        if getattr(link, "kind", "agent") == "resident":
            return self._resident_link_notice(host, channel, link)
        async def authorize(*, project_ref: str, device_presenter: Any, card_link_id: str = "",
                            before_card_ready: Any = None) -> Any:
            from .authorization import authorize_worker_profile

            return await authorize_worker_profile(
                self.config_path, profile_name=channel.profile, device=True, project_ref=project_ref,
                device_presenter=device_presenter, card_link_id=card_link_id, before_card_ready=before_card_ready,
                own_card_call=self._own_card_call(host, channel), new_card_call=self._new_card_call(host, channel))

        state = self._card_links_for(host, worker_name).start(
            link, authorize=authorize, report=self._card_link_report(host, channel, link.project_ref),
            discard=self._card_link_discard(channel))
        logger.info("Problem Board card link worker=%s link=%s action=%s state=%s",
                    worker_name, link.link_id, link.action, state)
        return True, f"card link {link.action}: {state}", ""

    # --- W1082: the PM Center resident, started, renewed, switched and released from the board ----------------
    def _resident_links_for(self, host: HostRelayConfig) -> card_link.CardLinks:
        """The machine's resident links, kept apart from every agent's links (a resident names no worker)."""

        links = self._card_links.get(RESIDENT_LINKS_KEY)
        if links is None:
            links = card_link.CardLinks(Path(host.field_root) / "card-links" / "resident.json")
            self._card_links[RESIDENT_LINKS_KEY] = links
        return links

    def _resident_link_discard(self, host: HostRelayConfig):
        """End a resident Card a link took and then lost (cancelled after the approval, or a restart), fenced on that
        link's own access id: a resident Card this machine already held is never disconnected by a link."""

        async def discard(project_ref: str, access_id: str = "", since: str = "") -> Any:
            if not access_id:
                logger.warning("Problem Board resident Card kept project=%s reason=no_access_id_of_this_link",
                               project_ref)
                return {"project_ref": project_ref, "disconnected": False}
            from connection_hub.caller.paths import StatePaths
            from connection_hub.caller.services import build_caller_services

            from . import relay_resident

            paths = (StatePaths(host.connection_hub_state_root) if host.connection_hub_state_root is not None
                     else StatePaths.default())
            services = build_caller_services(paths=paths)
            profile = relay_resident.resident_profile_name(host.host_id, host.profile_scope, project_ref)
            existing = services.profiles.get(profile)
            if existing is None or str(existing.access_id or "") != access_id:
                logger.warning("Problem Board resident Card kept project=%s profile=%s reason=access_id_differs",
                               project_ref, profile)
                return {"project_ref": project_ref, "disconnected": False}
            relay_resident.remove_resident(self.config_path, project_ref=project_ref)
            await services.profile_service.disconnect(profile)
            logger.warning("Problem Board resident Card discarded project=%s profile=%s reason=card_link_ended",
                           project_ref, profile)
            return {"project_ref": project_ref, "disconnected": True}

        return discard

    def _resident_link_notice(self, host: HostRelayConfig, channel: WorkerChannelConfig,
                              link: Any) -> tuple[bool, str, str]:
        """W1082: the board asks this machine to serve a project's PM Center (authorize), stop asking (cancel), or
        stop serving it (release); W1146: register now as a stand-in (stand_in). The link's reports go out on the
        receiving worker's own Card."""

        if link.host_id != host.host_id:
            logger.warning("Problem Board resident link refused link=%s code=work_relay_card_link_other_host",
                           link.link_id)
            return False, "resident link refused: another machine's", "work_relay_card_link_other_host"
        if link.action == "stand_in":
            # W1146: the chosen machine is off and the person allowed another to take over. A stand-by resident
            # registers now instead of after its stand-by interval; the board decides whether it may serve.
            woken = self._residents.wake(link.project_ref)
            code = "" if woken else "work_relay_resident_not_running"
            (logger.info if woken else logger.warning)(
                "Problem Board resident stand-in outcome=%s code=%s link=%s project=%s",
                "woken" if woken else "not_running", code or "-", link.link_id, link.project_ref)
            if not woken:
                return True, "resident stand-in: no resident here", code
            return True, "resident stand-in: woken", ""
        report = self._card_link_report(host, channel, link.project_ref)
        if link.action == "release":
            task = asyncio.get_running_loop().create_task(self._release_resident(host, link, report))
            self._card_link_sweeps.add(task)
            task.add_done_callback(self._card_link_sweeps.discard)
            return True, "resident release: taken", ""

        async def authorize(*, project_ref: str, device_presenter: Any, card_link_id: str = "",
                            before_card_ready: Any = None) -> Any:
            from .authorization import authorize_resident_profile

            result = await authorize_resident_profile(self.config_path, project_ref=project_ref, device=True,
                                                      device_presenter=device_presenter)
            if before_card_ready is not None:
                await before_card_ready()   # every prompt report landed before the end state
            access_id = str(result.get("access_id") or "")
            await report({"link_id": card_link_id, "state": "confirmed", "access_id": access_id})
            # A Card this machine already held is not this link's: a later cancel never disconnects it.
            fresh = str(result.get("action") or "") != "already_authorized"
            # The admin's approval changes the board's answer: a resident backing off after "serving host
            # mismatch" registers now, not after up to ten minutes (MISMATCH_BACKOFF_SECONDS).
            woken = self._residents.wake(project_ref)
            logger.info("Problem Board resident link confirmed link=%s project=%s fresh=%s woken=%s", card_link_id,
                        project_ref, fresh, woken)
            return {"project_card": {"access_id": access_id if fresh else ""}}

        state = self._resident_links_for(host).start(link, authorize=authorize, report=report,
                                                     discard=self._resident_link_discard(host))
        logger.info("Problem Board resident link link=%s project=%s action=%s state=%s", link.link_id,
                    link.project_ref, link.action, state)
        return True, f"resident link {link.action}: {state}", ""

    async def _resident_card_ended(self, host: HostRelayConfig, resident: Any) -> None:
        """W1165: a resident whose Card Connection Hub revoked (its project was deleted, or its person revoked it):
        leave residents.json and drop the local Card profile, so nothing here retries it."""

        from connection_hub.caller.paths import StatePaths
        from connection_hub.caller.services import build_caller_services

        from . import relay_resident

        loop = asyncio.get_running_loop()
        removed = await loop.run_in_executor(
            None, lambda: relay_resident.remove_resident(self.config_path, project_ref=resident.project_ref))
        paths = (StatePaths(host.connection_hub_state_root) if host.connection_hub_state_root is not None
                 else StatePaths.default())
        services = build_caller_services(paths=paths)
        profile = relay_resident.resident_profile_name(host.host_id, host.profile_scope, resident.project_ref)
        disconnected = False
        if services.profiles.get(profile) is not None:
            await services.profile_service.disconnect(profile)
            disconnected = True
        logger.warning("Problem Board resident forgotten project=%s served=%s card_disconnected=%s "
                       "code=work_resident_card_revoked", resident.project_ref, removed, disconnected)

    async def _release_resident(self, host: HostRelayConfig, link: Any, report: Any) -> None:
        """Stop serving ``link.project_ref`` here: leave residents.json (the relay stops serving it on its next
        cycle) and disconnect this machine's resident Card for it. ``released`` also when nothing served."""

        from . import relay_resident

        loop = asyncio.get_running_loop()
        try:
            removed = await loop.run_in_executor(
                None, lambda: relay_resident.remove_resident(self.config_path, project_ref=link.project_ref))
            disconnected = False
            from connection_hub.caller.paths import StatePaths
            from connection_hub.caller.services import build_caller_services

            paths = (StatePaths(host.connection_hub_state_root) if host.connection_hub_state_root is not None
                     else StatePaths.default())
            services = build_caller_services(paths=paths)
            profile = relay_resident.resident_profile_name(host.host_id, host.profile_scope, link.project_ref)
            if services.profiles.get(profile) is not None:
                await services.profile_service.disconnect(profile)
                disconnected = True
            logger.warning("Problem Board resident released link=%s project=%s served=%s card_disconnected=%s",
                           link.link_id, link.project_ref, removed, disconnected)
            end = {"link_id": link.link_id, "state": "released"}
        except Exception as exc:  # noqa: BLE001 - the board hears the code; it may ask again
            code = card_link._safe_code(str(getattr(exc, "code", "") or "work_relay_resident_release_failed"))
            logger.warning("Problem Board resident release failed link=%s project=%s code=%s", link.link_id,
                           link.project_ref, code)
            end = {"link_id": link.link_id, "state": "refused", "code": code}
        try:
            await report(end)
        except Exception as exc:  # noqa: BLE001 - a lost end report leaves the link for the board's expiry
            logger.warning("Problem Board resident release not reported link=%s code=%s", link.link_id,
                           getattr(exc, "code", "") or type(exc).__name__)

    def _host_settings_ledger(self, host: HostRelayConfig) -> host_settings.HostSettingsLedger:
        return host_settings.HostSettingsLedger(Path(host.field_root) / "host-settings.json")

    def _host_settings_notice(self, worker_name: str, request: Any) -> tuple[bool, str, str]:
        """W1091: take a machine settings request from the board: recorded durably first, then acknowledged.

        Applying and reporting run in the background; a stop or a lost report leaves the record for the next start
        (or the next delivery of the same request), never a lost request (review P1).
        """

        try:
            host = HostRelayConfig.load(self.config_path)
        except Exception as exc:  # noqa: BLE001 - refused at the control, with its code
            code = host_settings._safe_code(getattr(exc, "code", "") or "work_relay_host_config_unreadable")
            return False, "machine settings refused: this machine's config is unreadable", code
        channel = next((item for item in host.workers if item.worker_name == worker_name), None)
        if channel is None:
            return False, "machine settings refused: no channel for this worker here", "work_relay_worker_not_enrolled"
        ledger = self._host_settings_ledger(host)
        row = ledger.get(request.request_id)
        if row is not None and row.get("state") == "reported":
            return True, "machine settings request already reported", ""
        if row is None:
            ledger.admit(request, worker_name)   # durable before the control is acknowledged
        self._start_host_settings(host, request)
        return True, "machine settings request taken", ""

    def _start_host_settings(self, host: HostRelayConfig, request: Any) -> None:
        if request.request_id in self._host_settings_running:
            return
        self._host_settings_running.add(request.request_id)
        task = asyncio.get_running_loop().create_task(self._run_host_settings(host, request))
        self._host_settings_tasks.add(task)

        def done(finished: asyncio.Task, request_id: str = request.request_id) -> None:
            self._host_settings_tasks.discard(finished)
            self._host_settings_running.discard(request_id)

        task.add_done_callback(done)

    async def _run_host_settings(self, host: HostRelayConfig, request: Any) -> None:
        ledger = self._host_settings_ledger(host)
        async with self._host_settings_lock:   # one request at a time: revisions apply in order
            row = ledger.get(request.request_id) or {}
            if row.get("state") == "reported":
                return
            if row.get("state") != "applied":
                loop = asyncio.get_running_loop()
                answer = None
                before = dict(row.get("before") or {}) if row.get("state") == "applying" else None
                own_id = await loop.run_in_executor(None, host_settings.host_id, self.config_path)
                # Fences first, on every path (review): another machine's request, or one older than a revision
                # already applied here, is refused before anything is recorded, reconciled or written.
                if own_id is None:
                    answer = host_settings.refused(request, "work_relay_host_config_unreadable")
                elif own_id != request.host_id:
                    answer = host_settings.refused(request, "work_relay_host_settings_other_host")
                elif request.revision <= ledger.last_revision:
                    answer = host_settings.refused(request, "work_relay_host_settings_stale")
                elif before is not None:
                    # A stop may have come between the write and its record: reconcile with the config (review P2).
                    answer = await loop.run_in_executor(None, host_settings.reconcile, self.config_path, request,
                                                        before)
                if answer is None:
                    if before is None:
                        before = await loop.run_in_executor(None, host_settings.held, self.config_path)
                    if before is None:
                        answer = host_settings.refused(request, "work_relay_host_config_unreadable")
                    else:
                        ledger.applying(request, before)   # durable before the write, with what it replaces
                        # The write itself checks the host and these values under the config lock (review P2).
                        answer = await loop.run_in_executor(None, host_settings.apply, self.config_path, request,
                                                            before)
                ledger.applied(request, answer)   # durable before the report: never applied twice
                logger.info("Problem Board machine settings request=%s revision=%s state=%s code=%s",
                            request.request_id, request.revision, answer.get("state"), answer.get("code", ""))
                if answer.get("state") == "applied":
                    await self._host_settings_changed(str(answer.get("host_label") or ""),
                                                      enabled=bool(answer.get("transcribe")))
            else:
                answer = dict(row.get("answer") or {})
        worker_name = str(row.get("worker_name") or "")
        channel = next((item for item in host.workers if item.worker_name == worker_name), None) or (
            host.workers[0] if host.workers else None)
        if channel is None:
            return
        for delay in host_settings_report_retry_seconds():
            if delay:
                await asyncio.sleep(delay)
            if await self._report_host_settings(host, channel, request, answer):
                ledger.reported(request.request_id)
                return
        logger.warning("Problem Board machine settings report still pending request=%s; it resumes on the next "
                       "start", request.request_id)

    async def _resident_direct_call(self, host: HostRelayConfig, channel: Any, action: str, project_ref: str,
                                    payload: Mapping[str, Any]) -> Any:
        """W1082 v3: a resident's governed call (register, publish, fail) on the direct HTTPS route, its own Card."""

        from .cli import _coordinate_direct  # lazy: cli imports this module

        return await _coordinate_direct(config=host, channel=channel, action=action, object_ref=project_ref,
                                        payload=dict(payload))

    def _machine_agent_requests(self, host: HostRelayConfig, profile: str, answer: Mapping[str, Any]) -> None:
        """W1177: run each agent request the board listed for this machine, once, and report it with the machine
        Card (machine.agent.report)."""

        from types import SimpleNamespace

        from . import machine_agents

        # W1217: a tmux server inside this relay's own service cgroup dies with the relay; move it out once.
        if not getattr(self, "_tmux_rescued", False):
            try:
                self._tmux_rescued = bool(machine_agents.Tmux().rescue_server())
            except Exception:  # noqa: BLE001 - never stops the requests' handling
                logger.warning("Problem Board machine agent tmux rescue failed", exc_info=True)
                self._tmux_rescued = True
        # W1177 sign-in: a login still open after its 15 minutes is ended on every read, requests or not.
        try:
            machine_agents.AgentRunner(host).lapse_sign_ins()
        except Exception:  # noqa: BLE001 - the lapse never stops the requests' handling
            logger.warning("Problem Board machine agent sign-in lapse failed", exc_info=True)
        self._poke_sign_in()
        requests = [item for item in answer.get("agent_requests") or [] if isinstance(item, Mapping)]
        # W1177 decision B: "Update this machine's access" is the machine's own, never an agent's request
        for item in [r for r in requests if r.get("action") == "update_access"]:
            self._start_access_update(host, profile, str(item.get("request_id") or ""))
        # W1200: "Update" pb on this machine, pressed by its owner; only the owner's (first person's) Card takes it
        for item in [r for r in requests if r.get("action") == pb_update.ACTION]:
            if profile == str(machine_card.read_record(self.config_path).get("profile") or ""):
                pb_update.start(item, config_dir=self.config_path.parent, report=self._pb_report(),
                                config_path=self.config_path)
            else:
                logger.warning("Problem Board pb update outcome=refused code=pb_update_not_owner request=%s",
                               str(item.get("request_id") or "")[-12:])
        requests = [r for r in requests if r.get("action") not in ("update_access", pb_update.ACTION)]
        if not requests:
            return
        if self._machine_agents is None:
            self._machine_agents = machine_agents.Dispatcher(Path(host.field_root) / "machine-agent-requests.json")
        # W1177: another person's Card on this machine (not the first person's) never signs in here.
        base = str(machine_card.read_record(self.config_path).get("profile") or "")

        async def report(payload: Mapping[str, Any]) -> Any:
            try:
                return await self._machine_direct_call(host, SimpleNamespace(profile=profile),
                                                       machine_agents.REPORT_ACTION, machine_card.MACHINE_OBJECT,
                                                       payload)
            except DomainError as exc:
                if exc.code == "delegated_capability_not_granted":
                    # decision B: this Card predates the report; the board offers "Update this machine's access"
                    self._machine_presence.mark_missing(profile, machine_agents.REPORT_ACTION)
                raise

        self._machine_agents.take(host, requests, report, extra_person=profile != base, profile=profile)

    def _start_access_update(self, host: HostRelayConfig, profile: str, request_id: str) -> None:
        """W1177 decision B: one access update per machine Card at a time; a repeated listing of it is a no-op."""

        import asyncio

        running = self._access_updates.get(profile)
        if not request_id or (running is not None and not running.done()):
            return
        if request_id in self._access_done:
            # swapped already, its "updated" report was lost: said again, never a second approval on her device
            task = asyncio.get_running_loop().create_task(
                self._report_access_updated(host, self._access_done[request_id], request_id))
        else:
            task = asyncio.get_running_loop().create_task(self._access_update(host, profile, request_id))
        self._access_updates[profile] = task

    async def _access_update(self, host: HostRelayConfig, profile: str, request_id: str) -> None:
        """Approve a new Card on the person's device (the link and code reach the board in the presence read, kept in
        memory only), prove it with machine.register, then make it the machine's Card and withdraw the old one, and
        report "updated" from the new Card. A refusal is said once in the presence read: the old Card can't report
        it, it lacks the very operation (claude-e-main's point 1: the old Card stays until the new one has read)."""

        from types import SimpleNamespace

        from . import machine_agents

        presence = self._machine_presence
        base = str(machine_card.read_record(self.config_path).get("profile") or "")
        slot = "" if profile == base else next(
            (row["host_id"] for row in machine_card.cards(self.config_path)[1:] if row.get("profile") == profile), "")

        def presenter(prompt: Any) -> None:
            presence.access_update[profile] = {
                "request_id": request_id, "state": "waiting", "verification_uri": str(prompt.verification_uri),
                "user_code": str(prompt.user_code), "expires_in": int(prompt.expires_in)}
            presence.read_soon()

        def refused(code: str) -> None:
            presence.access_update[profile] = {"request_id": request_id, "state": "refused", "code": code}
            presence.read_soon()
            logger.info("Problem Board machine access update outcome=refused code=%s request=%s", code, request_id)

        logger.info("Problem Board machine access update outcome=queued request=%s", request_id)
        try:
            approved = await machine_card.approve_access_update(self.config_path, profile=profile, presenter=presenter)
        except DomainError as exc:
            refused(exc.code if exc.code.startswith("work_machine_access_update_")
                    else machine_card.ACCESS_UPDATE_FAILED)
            return
        except Exception:  # noqa: BLE001 - named by code; never a credential
            refused(machine_card.ACCESS_UPDATE_FAILED)
            return
        new_profile = approved["profile"]
        try:
            await machine_card.register(self.config_path, profile=new_profile, slot_host=slot)
        except Exception as exc:  # noqa: BLE001 - the new Card didn't read: it goes, the old one stays
            logger.info("Problem Board machine access update outcome=refused code=%s step=register request=%s",
                        str(getattr(exc, "code", "") or type(exc).__name__), request_id)
            await machine_card.discard_access_update(self.config_path, new_profile=new_profile)
            refused(machine_card.ACCESS_UPDATE_FAILED)
            return
        await machine_card.finish_access_update(self.config_path, old_profile=profile, new_profile=new_profile,
                                                slot_host=slot)
        self._access_done[request_id] = new_profile
        presence.access_missing.pop(profile, None)
        presence.access_update.pop(profile, None)
        presence.read_soon()
        await self._report_access_updated(host, new_profile, request_id)

    async def _report_access_updated(self, host: HostRelayConfig, new_profile: str, request_id: str) -> None:
        from types import SimpleNamespace

        from . import machine_agents

        try:
            await self._machine_direct_call(host, SimpleNamespace(profile=new_profile), machine_agents.REPORT_ACTION,
                                            machine_card.MACHINE_OBJECT, {"request_id": request_id, "state": "updated"})
            logger.info("Problem Board machine access update outcome=updated request=%s", request_id)
        except Exception as exc:  # noqa: BLE001 - the board lists it again; it is said again then
            logger.info("Problem Board machine access update outcome=report_failed code=%s request=%s",
                        str(getattr(exc, "code", "") or type(exc).__name__), request_id)

    async def _machine_direct_call(self, host: HostRelayConfig, channel: Any, action: str, object_ref: str,
                                   payload: Mapping[str, Any]) -> Any:
        """W1174: a machine Card's governed call on the direct HTTPS route (work:machine:self)."""

        from .cli import _coordinate_direct  # lazy: cli imports this module

        return await _coordinate_direct(config=host, channel=channel, action=action, object_ref=object_ref,
                                        payload=dict(payload))

    def _resident_direct_session(self, host: HostRelayConfig, channel: Any) -> Any:
        """A resident's kept governed session on the direct HTTPS route, its own Card (p1, 5 Dec 2026: a session
        per answer cost about a second)."""

        from .cli import _direct_client  # lazy: cli imports this module
        from .kept_session import KeptGovernedSession

        return KeptGovernedSession(lambda: _direct_client(config=host, channel=channel),
                                   label=str(getattr(channel, "profile", "") or ""))

    def _poke_sign_in(self) -> None:
        """W1177 sign-in: after each machine read the first person's machine stream looks again for a held sign-in
        (and every few seconds while one is held); idle, it looks at nothing."""

        poke = getattr(self, "_sign_in_poke", None)
        if poke is not None:
            poke.set()

    def _keep_machine_streams(self, host: HostRelayConfig) -> None:
        """W1177 pushed control: one live connection per machine Card on this machine, kept while the relay runs, so
        the board's wake reaches it at once. A Card taken off the machine has its connection closed; one whose
        connection failed reopens after 2, 4, ... up to 60 s."""

        try:
            profiles = [str(row["profile"]) for row in machine_card.cards(self.config_path)]
        except DomainError:
            profiles = []
        now = time.monotonic()
        loop = asyncio.get_running_loop()
        if self._sign_in_poke is None:
            self._sign_in_poke = asyncio.Event()
        for profile in profiles:
            task = self._machine_streams.get(profile)
            if task is not None and not task.done():
                continue
            failures, retry_at = self._machine_stream_retry.get(profile, (0, 0.0))
            if now < retry_at:
                continue
            first = profile == (profiles[0] if profiles else "")
            self._machine_streams[profile] = loop.create_task(self._run_machine_stream(host, profile, first=first))
        for profile in [p for p in self._machine_streams if p not in profiles]:
            self._machine_streams.pop(profile).cancel()
            self._machine_stream_retry.pop(profile, None)

    MACHINE_STREAM_HEALTH_SECONDS = 20.0

    @staticmethod
    def _machine_stream_lost(client: Any) -> bool:
        """Whether a machine stream's connection is gone for good: a terminal refusal, or disconnected and not
        repairing itself (claude-app-eg's review of #1299: such a client never reconnects; its owner must reopen)."""

        inner = getattr(client, "client", client)
        if getattr(inner, "terminal_refusal", None):
            return True
        connected = getattr(client, "connected", None)
        recovering = getattr(client, "transport_recovering", None)
        if connected is None or recovering is None or callable(connected) or callable(recovering):
            return False   # an unknown client shape: never closed on a guess
        return not bool(connected) and not bool(recovering)

    def _pb_report(self) -> dict[str, str]:
        """W1199: this machine's pb, from its source selection and the running package's version."""

        from project_board import __version__

        from . import pb_report
        from .relay_source import client_source_root, read_selection

        try:
            selection = read_selection(client_source_root(self.config_path))
        except DomainError:
            selection = {}
        report = pb_report.report(selection, running_version=__version__,
                                  cache_path=self.config_path.parent / "pb-latest.json")
        # W1200: the last update the owner asked for, and the version Roll back goes to for a day
        return {**report, **pb_update.report_fields(self.config_path.parent)}

    def _on_machine_wake(self, event: Any) -> bool:
        """The board's wake for this machine (W1177 pushed control): read the machine's attachments now. The wake
        carries no command: the read picks the request up with every check it has. Other pushes are not ours."""

        data = event.get("data") if isinstance(event, Mapping) and isinstance(event.get("data"), Mapping) else event
        if not isinstance(data, Mapping) or str(data.get("kind") or "") != machine_card.WAKE_KIND:
            return False
        payload = data.get("payload") if isinstance(data.get("payload"), Mapping) else {}
        logger.info("Problem Board machine wake outcome=received code= reason=%s request=%s",
                    str(payload.get("reason") or "")[:32], str(payload.get("request_id") or "")[-8:])
        self._machine_presence.wake()
        host = getattr(self, "_machine_wake_host", None)
        if host is not None:
            with contextlib.suppress(RuntimeError):   # no running loop: the next cycle's tick reads at once anyway
                asyncio.get_running_loop().call_soon(
                    self._machine_presence.tick, host, self.config_path, self._machine_direct_call)
        return True

    def _on_builtins(self, event: Any) -> bool:
        """W1219: the board's push of PM Center's built-ins to this machine's Card; checked and kept off the loop."""

        if not builtins_cache.is_builtins_event(event):
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            builtins_cache.accept(self._builtins_root, event)
            return True
        loop.run_in_executor(None, builtins_cache.accept, self._builtins_root, event)
        return True

    async def _run_machine_stream(self, host: HostRelayConfig, profile: str, *, first: bool) -> None:
        from types import SimpleNamespace

        from . import machine_agents

        digest = hashlib.sha256(f"{host.host_id}\0machine\0{profile}".encode("utf-8")).hexdigest()[:12]
        channel = SimpleNamespace(profile=profile, worker_name=f"machine-stream-{digest}",
                                  worker_identity="machine:stream")
        wake_key = f"machine:wake:{digest}"

        async def screen(project_ref: str, action: str, payload: Mapping[str, Any]) -> Any:
            # the sign-in's screen leaves with the machine's own Card, for the Run's project
            return await self._machine_direct_call(host, SimpleNamespace(profile=profile), action, project_ref, payload)

        terminals = self._terminal_host(host) if first else None
        signing = False
        reason = "closed"
        poke = self._sign_in_poke
        try:
            async with self.connector(host, channel, replacement_epoch=1) as client:
                self._machine_stream_retry.pop(profile, None)
                client.set_event_hook(wake_key, self._on_machine_wake)
                client.set_event_hook(f"machine:builtins:{digest}", self._on_builtins)
                logger.info("Problem Board machine stream outcome=opened code= step=stream relay=%s first=%s",
                            channel.worker_name, first)
                try:
                    while True:
                        if terminals is not None:
                            held = await asyncio.to_thread(lambda: bool(machine_agents.AgentRunner(host).held_sign_ins()))
                            if held and not signing:
                                self._terminal_routes[machine_terminal.SIGN_IN_KEY] = screen
                                client.set_event_hook(machine_terminal.SIGN_IN_KEY, terminals.on_sign_in_input)
                                signing = True
                                logger.info("Problem Board machine sign-in outcome=opened code= step=stream relay=%s",
                                            channel.worker_name)
                            elif signing and not held:
                                client.set_event_hook(machine_terminal.SIGN_IN_KEY, None)
                                self._terminal_routes.pop(machine_terminal.SIGN_IN_KEY, None)
                                signing = False
                                with contextlib.suppress(Exception):
                                    await terminals.end_sign_ins()
                                logger.info("Problem Board machine sign-in outcome=closed code=none_held step=stream "
                                            "relay=%s", channel.worker_name)
                        if terminals is None or (not signing and poke is None):
                            # another person's Card (the wake only), or no poke: look at the connection now and then
                            await asyncio.sleep(self.MACHINE_STREAM_HEALTH_SECONDS)
                        elif signing:
                            await asyncio.sleep(machine_terminal.HELD_CHECK_SECONDS)
                        else:
                            try:
                                await asyncio.wait_for(poke.wait(), timeout=self.MACHINE_STREAM_HEALTH_SECONDS)
                                poke.clear()
                            except asyncio.TimeoutError:
                                pass
                        if self._machine_stream_lost(client):
                            # a refused or revoked Card's client never reconnects: end here, and the keeper reopens it
                            raise DomainError("machine_stream_lost",
                                              "The machine's live connection ended and won't come back by itself.")
                finally:
                    with contextlib.suppress(Exception):
                        client.set_event_hook(wake_key, None)
                        client.set_event_hook(f"machine:builtins:{digest}", None)
                    if signing:
                        with contextlib.suppress(Exception):
                            client.set_event_hook(machine_terminal.SIGN_IN_KEY, None)
        except asyncio.CancelledError:
            reason = "relay_stopped"
            raise
        except Exception as exc:  # noqa: BLE001 - reopened after a growing wait; the regular read still runs
            reason = getattr(exc, "code", "") or type(exc).__name__
            failures = self._machine_stream_retry.get(profile, (0, 0.0))[0] + 1
            self._machine_stream_retry[profile] = (failures, time.monotonic() + min(60.0, 2.0 ** failures))
            logger.warning("Problem Board machine stream outcome=failed code=%s step=stream relay=%s retry_in=%s",
                           reason, channel.worker_name, int(min(60.0, 2.0 ** failures)))
        finally:
            if signing:
                self._terminal_routes.pop(machine_terminal.SIGN_IN_KEY, None)
                with contextlib.suppress(Exception):
                    await terminals.end_sign_ins()
            logger.info("Problem Board machine stream outcome=closed code=%s step=stream relay=%s", reason,
                        channel.worker_name)

    def _terminal_host(self, host: HostRelayConfig) -> Any:
        if self._terminals is not None:
            # End-to-end rerun 2: an agent enrolled since the host was made must be known to it.
            self._terminals.use(host)
        if self._terminals is None:
            self._terminals = machine_terminal.TerminalHost(host, self._terminal_routes.get,
                                                            stream_for=self._terminal_streams.get)
            try:
                self._terminals.sweep()
            except Exception as exc:  # noqa: BLE001 - a failed sweep never stops the relay; logged by code
                machine_terminal.logger.warning("Problem Board agent terminal outcome=failed code=%s step=sweep",
                                                getattr(exc, "code", "") or type(exc).__name__)
        return self._terminals

    def _terminal_input_for(self, host: HostRelayConfig, channel: WorkerChannelConfig) -> Any:
        """W1183: this channel's hook into the machine's TerminalHost; the screen leaves with this agent's own Card
        for the project it was opened in (the direct HTTPS route, as console answers)."""

        self._terminal_routes[channel.worker_name] = self._core_view_direct_call(host, channel)
        self._terminal_streams[channel.worker_name] = self._terminal_stream_call(host, channel)
        return self._terminal_host(host).on_input

    def _terminal_stream_call(self, host: HostRelayConfig, channel: WorkerChannelConfig) -> Any:
        """W1183 stream: an output message goes on the agent's open Data Bus socket with the Card of the terminal's
        project (a further project's own client, else the agent's own), as the board command it already sends;
        without a connected client it refuses (work_agent_terminal_stream_no_socket): the panel is told once, and the
        stream tries again."""

        async def call(project_ref: str, action: str, payload: Mapping[str, Any]) -> Any:
            session = self._sessions.get(channel.worker_name)
            adapter = getattr(session, "adapter", None)
            client = None
            if session is not None:
                clients = getattr(session, "project_clients", None) or {}
                # As the outbox chooses (W1183 fix, the keeper's terminal on 7 Dec): a project with its own Card uses
                # that Card's client, and refuses while it isn't connected; any other project the agent attends is
                # served by its base Card. The base session's project id is "attendance", never the terminal's
                # project, so comparing with it left an agent without a per-project Card with no live connection.
                # The session's own profiles, as the outbox reads them: its clients and profiles are one snapshot,
                # whenever the stream was bound (claude-app-eg's review of #1306).
                profiles = getattr(session, "project_profiles", None) or {}
                if project_ref in clients:
                    client = clients[project_ref]
                elif project_ref not in profiles:
                    client = getattr(adapter, "own_client", None) or getattr(adapter, "client", None)
            if client is None or not getattr(client, "connected", False) or not callable(getattr(client, "action", None)):
                # Review of #1283: never a web call per chunk (the flow the operator rejected); the terminal goes back
                # to screen copies.
                raise DomainError("work_agent_terminal_stream_no_socket",
                                  "The agent's live connection isn't up; the terminal shows screen copies.", status=503)
            return await client.action(object_ref=project_ref, action=action, payload=dict(payload))

        return call

    def _core_view_direct_call(self, host: HostRelayConfig, channel: WorkerChannelConfig) -> Any:
        """W1068: a console answer's direct HTTPS MCP call, with the Card of the project it answers for."""

        async def call(project_ref: str, action: str, payload: Mapping[str, Any]) -> Any:
            from .cli import _coordinate_direct  # lazy: cli imports this module

            card = replace(channel, profile=channel.profile_for(project_ref))
            return await _coordinate_direct(config=host, channel=card, action=action, object_ref=project_ref,
                                            payload=dict(payload))

        return call

    async def _report_host_settings(self, host: HostRelayConfig, channel: WorkerChannelConfig, request: Any,
                                    answer: Mapping[str, Any]) -> bool:
        from .cli import _coordinate_direct  # lazy: cli imports this module

        try:
            await _coordinate_direct(config=host, channel=channel, action=host_settings.REPORT_ACTION,
                                     object_ref=request.project_ref, payload=dict(answer))
        except DomainError as exc:
            logger.warning("Problem Board machine settings report refused request=%s code=%s",
                           request.request_id, exc.code)
            # Only the board's answer that the request is closed on its side ends it (review P1); an admission
            # refusal (403), a transport loss or anything else keeps it for a resend.
            return exc.code in host_settings.REPORT_TERMINAL_CODES
        except Exception:  # noqa: BLE001 - lost: resent with the same answer
            logger.warning("Problem Board machine settings report failed request=%s", request.request_id,
                           exc_info=True)
            return False
        logger.info("Problem Board machine settings reported request=%s", request.request_id)
        return True

    def _resume_host_settings_once(self, host: HostRelayConfig) -> None:
        """After the first channel opens: resume the requests a previous relay left unfinished."""

        if self._host_settings_resumed:
            return
        self._host_settings_resumed = True
        for request, _row in self._host_settings_ledger(host).resumable():
            self._start_host_settings(host, request)

    async def _host_settings_changed(self, host_label: str, *, enabled: bool = False) -> None:
        """Publish every connected channel again at once, with the machine's new name and capabilities.

        Switched on while running (review P2): a channel that connected while transcription was off never started
        preparing, and the transcriber notes each connection once, so it is told about every live connection again.
        """

        if enabled:
            self._transcriber_connections.clear()
        for worker_name, session in list(self._sessions.items()):
            if session.closing:
                continue
            adapter = session.adapter
            if host_label and adapter.config.host_label != host_label:
                adapter.config = replace(adapter.config, host_label=host_label)
            if enabled:
                self._transcriber_note_connection(worker_name, session)
            try:
                await adapter._publish_worker(reconcile_ceiling_seconds=adapter._published_interval)
            except Exception as exc:  # noqa: BLE001 - the next registration publishes it anyway
                logger.warning("Problem Board machine settings publish failed worker=%s error=%s",
                               worker_name, getattr(exc, "code", "") or type(exc).__name__)

    def _sweep_card_links_once(self, host: HostRelayConfig, channel: WorkerChannelConfig) -> None:
        """After the first open of a channel, report the links a previous relay left waiting as expired, and resume
        the Card cleanups it left pending (review: a cleanup-only record must be resumed too)."""

        if RESIDENT_LINKS_KEY not in self._card_links_swept:
            # W1082: resident links a previous relay left waiting, reported through the first channel that opens.
            self._card_links_swept.add(RESIDENT_LINKS_KEY)
            resident = self._resident_links_for(host)
            resident_taken = resident._taken()
            if resident_taken or resident._pending_cleanups():
                async def report_resident(payload: Mapping[str, Any]) -> Any:
                    project_ref = resident_taken.get(str(payload.get("link_id") or ""), "")
                    return await self._card_link_report(host, channel, project_ref)(payload)

                sweep = asyncio.get_running_loop().create_task(
                    resident.sweep_after_restart(report_resident, self._resident_link_discard(host)))
                self._card_link_sweeps.add(sweep)
                sweep.add_done_callback(self._card_link_sweeps.discard)
        if channel.worker_name in self._card_links_swept:
            return
        self._card_links_swept.add(channel.worker_name)
        links = self._card_links_for(host, channel.worker_name)
        taken = links._taken()
        if not taken and not links._pending_cleanups():
            return

        async def report_any(payload: Mapping[str, Any]) -> Any:
            project_ref = taken.get(str(payload.get("link_id") or ""), "")
            return await self._card_link_report(host, channel, project_ref)(payload)

        task = asyncio.get_running_loop().create_task(
            links.sweep_after_restart(report_any, self._card_link_discard(channel)))
        self._card_link_sweeps.add(task)
        task.add_done_callback(self._card_link_sweeps.discard)

    async def _drop_session(self, worker_name: str) -> None:
        session = self._sessions.get(worker_name)
        if session is None:
            return
        if session.close_failure is not None:
            logger.error(
                "Problem Board relay channel lifecycle event=stop_blocked "
                "worker_name=%s channel_identity=%s replacement_epoch=%d "
                "error_code=%s",
                session.worker_name,
                session.channel_identity,
                session.replacement_epoch,
                self._failure_code(session.close_failure),
            )
            raise session.close_failure
        session.closing = True
        # W1116: a background project Card repair for this session is cancelled and joined first, so a slow open
        # can never register on a stack that is closing (the open closes what it had entered).
        repair = self.__dict__.get("_project_card_repairs", {}).pop(worker_name, None)
        if repair is not None and not repair.done() and repair is not asyncio.current_task():
            repair.cancel()
            await asyncio.gather(repair, return_exceptions=True)
        # Review of #1060: a project Card close the repair started is joined, never cut short. The join is
        # shielded: a cancelled drop (a session mismatch, or the turn wrapper cancelling its body) would
        # otherwise cancel gather's children, the session-owned closes themselves. They keep running, and a
        # retried drop joins whatever is still in flight.
        closes = list(getattr(session, "project_closes", ()) or ())
        if closes:
            await asyncio.shield(asyncio.gather(*closes, return_exceptions=True))
        # A drain beside the cycle may be using this session's client. Closing
        # marks the session so no new drain starts; the running one finishes
        # its request and writes the response before the client closes.
        side_drains = [
            task
            for task in (
                self._coordinate_draining.get(worker_name),
                self._outbox_draining.get(worker_name),
            )
            if task is not None
            and not task.done()
            and task is not asyncio.current_task()
        ]
        if side_drains:
            await asyncio.gather(*side_drains, return_exceptions=True)
        logger.info(
            "Problem Board relay channel lifecycle event=stopping worker_name=%s "
            "channel_identity=%s replacement_epoch=%d",
            session.worker_name,
            session.channel_identity,
            session.replacement_epoch,
        )
        try:
            await session.aclose()
        except Exception as exc:
            logger.error(
                "Problem Board relay channel lifecycle event=stop_failed "
                "worker_name=%s channel_identity=%s replacement_epoch=%d",
                session.worker_name,
                session.channel_identity,
                session.replacement_epoch,
                exc_info=True,
            )
            session.close_failure = DomainError(
                "work_relay_channel_stop_failed",
                "The superseded worker channel did not stop; this relay process "
                "cannot open a replacement and must be replaced by its service "
                "supervisor.",
                status=500,
                details={
                    "worker_name": session.worker_name,
                    "channel_identity": session.channel_identity,
                    "replacement_epoch": session.replacement_epoch,
                    "error_type": failure_type(exc),
                },
            )
            raise session.close_failure from exc
        if self._sessions.get(worker_name) is session:
            self._sessions.pop(worker_name)
        logger.info(
            "Problem Board relay channel lifecycle event=stopped worker_name=%s "
            "channel_identity=%s replacement_epoch=%d",
            session.worker_name,
            session.channel_identity,
            session.replacement_epoch,
        )

    def _coordinate_drain_lock(self, worker_name: str) -> asyncio.Lock:
        lock = self._coordinate_drain_locks.get(worker_name)
        if lock is None:
            lock = self._coordinate_drain_locks[worker_name] = asyncio.Lock()
        return lock

    def _outbox_drain_lock(self, worker_name: str) -> asyncio.Lock:
        lock = self._outbox_drain_locks.get(worker_name)
        if lock is None:
            lock = self._outbox_drain_locks[worker_name] = asyncio.Lock()
        return lock

    async def _drain_coordinate_for_worker(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        session: _ChannelSession,
    ) -> dict[str, int]:
        """Drain this worker's requests, one drain at a time across both paths.

        The channel cycle and the side server both end here. The cycle waits
        for a side drain in progress, so a later request is claimed only after
        the earlier one has run and answered, and the side server does not
        start while the cycle holds the lock (serve_coordinate_once checks it).
        """

        async with self._coordinate_drain_lock(channel.worker_name):
            return await self._drain_coordinate_requests(host, channel, session)

    async def _drain_coordinate_requests(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        session: _ChannelSession,
    ) -> dict[str, int]:
        """Run bounded local requests through this exact worker Card channel."""

        # The queue's file reads and writes run in this channel's store thread
        # (W461). run_off_loop submits a call before its first suspension and
        # lets it finish when the caller is cancelled, so no queue step is
        # split: a claim whose caller is gone is recovered by its lease expiry.
        store_executor = self._store_executors.for_channel(channel.worker_name)
        queue = await run_off_loop(CoordinateQueue, host.field_root, executor=store_executor)
        requests = await run_off_loop(
            queue.claim, worker_name=channel.worker_name, executor=store_executor
        )
        counts = {
            "claimed": len(requests),
            "completed": 0,
            "deferred": 0,
            "refused": 0,
        }
        expected_identity = {
            "worker_name": channel.worker_name,
            "worker_identity": channel.worker_identity,
            "runtime_kind": channel.runtime_kind,
            "runtime_session_id": channel.runtime_session_id,
        }

        def log_stages(
            request: Mapping[str, Any],
            *,
            outcome: str,
            relay_started: float,
            governed_action_seconds: float,
            wait_context: Sequence[Mapping[str, Any]],
        ) -> None:
            queue_wait = _coordinate_queue_wait_seconds(request)
            queue_wait_text = (
                "unavailable" if queue_wait is None else f"{queue_wait:.3f}"
            )
            relay_total_seconds = time.monotonic() - relay_started
            if queue_wait is not None and queue_wait >= self._trace.slow_seconds:
                logger.warning(
                    "Problem Board coordinate slow wait worker=%s request_id=%s "
                    "operation=%s queue_wait_seconds=%.3f threshold_seconds=%.3f "
                    "waited_on=%s",
                    channel.worker_name,
                    str(request.get("request_id") or ""),
                    str(request.get("action") or ""),
                    queue_wait,
                    self._trace.slow_seconds,
                    json.dumps(
                        list(wait_context),
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
            logger.info(
                "Problem Board coordinate stages worker=%s request_id=%s "
                "operation=%s outcome=%s queue_wait_seconds=%s "
                "relay_local_seconds=%.3f governed_action_seconds=%.3f "
                "relay_total_seconds=%.3f "
                "transport_attempts=%d",
                channel.worker_name,
                str(request.get("request_id") or ""),
                str(request.get("action") or ""),
                outcome,
                queue_wait_text,
                max(0.0, relay_total_seconds - governed_action_seconds),
                governed_action_seconds,
                relay_total_seconds,
                int(request.get("transport_attempts") or 0),
            )

        # W461: the request being executed, for this drain's stages and the
        # turn's summary. Reset on every way out of the loop.
        request_scope = self._trace.request_scope()
        try:
            return await self._drain_claimed_requests(
                host, channel, session, queue, store_executor, requests, counts,
                expected_identity, log_stages, request_scope,
            )
        finally:
            request_scope.close()

    async def _drain_claimed_requests(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        session: _ChannelSession,
        queue: Any,
        store_executor: Any,
        requests: Sequence[Mapping[str, Any]],
        counts: dict[str, int],
        expected_identity: Mapping[str, str],
        log_stages: Callable[..., None],
        request_scope: Any,
    ) -> dict[str, int]:
        for request in requests:
            request_scope.enter(str(request.get("request_id") or ""))
            relay_started = time.monotonic()
            # W574: only a fresh send's answer may meet a lose_reply fault.
            fresh_send = False
            arguments: Mapping[str, Any] = {}
            governed_action_seconds = 0.0
            outcome = "refused"
            queue_window = _coordinate_queue_window(request)
            wait_context = (
                self._trace.wait_context(*queue_window)
                if queue_window is not None
                and queue_window[1] - queue_window[0]
                >= self._trace.slow_seconds
                else []
            )
            observed_identity = {
                key: str(request.get(key) or "") for key in expected_identity
            }
            if observed_identity != expected_identity:
                try:
                    await run_off_loop(
                        queue.complete,
                        request,
                        executor=store_executor,
                        error={
                            "code": "work_coordinate_worker_mismatch",
                            "message": (
                                "The relay request does not belong to this worker channel."
                            ),
                            "status": 409,
                            "details": {
                                "request_id": str(request.get("request_id") or ""),
                                "worker_name": channel.worker_name,
                            },
                        },
                    )
                except DomainError as exc:
                    if exc.code != COORDINATE_LEASE_LOST:
                        raise
                    continue
                counts["refused"] += 1
                outcome = "worker_mismatch"
                log_stages(
                    request,
                    outcome=outcome,
                    relay_started=relay_started,
                    governed_action_seconds=governed_action_seconds,
                    wait_context=wait_context,
                )
                continue
            if str(request.get("action") or "") in RUN_UTILITY_ONLY_OPERATIONS:
                # An answer with secret values never goes through this queue, whose answers are files.
                try:
                    await run_off_loop(
                        queue.complete,
                        request,
                        executor=store_executor,
                        error=run_utility_only_error(str(request.get("action") or "")),
                    )
                except DomainError as exc:
                    if exc.code != COORDINATE_LEASE_LOST:
                        raise
                    continue
                counts["refused"] += 1
                log_stages(
                    request,
                    outcome="run_utility_only",
                    relay_started=relay_started,
                    governed_action_seconds=governed_action_seconds,
                    wait_context=wait_context,
                )
                continue
            try:
                request, card_now = await run_off_loop(
                    self._mark_attempt_and_read_card, queue, request, host, channel,
                    executor=store_executor,
                )
                # The session, its closing flag and the Card may have changed
                # while the store thread ran: check them here, on the loop,
                # with no await before the dispatch (W461 review). A request
                # fenced off goes back to pending under its transport id, so
                # the channel's current session carries it.
                fence_reason = self._dispatch_fence_failure(channel, session, card_now)
                if fence_reason:
                    try:
                        await run_off_loop(
                            queue.defer_after_unknown,
                            request,
                            error=DomainError(
                                "work_coordinate_session_changed",
                                "The worker channel session changed before dispatch.",
                                status=409,
                            ),
                            executor=store_executor,
                        )
                    except DomainError as queue_exc:
                        if queue_exc.code == COORDINATE_LEASE_LOST:
                            continue
                        raise
                    counts["deferred"] += 1
                    logger.warning(
                        "Problem Board coordinate dispatch fenced worker=%s request_id=%s reason=%s",
                        channel.worker_name,
                        str(request.get("request_id") or ""),
                        fence_reason,
                    )
                    log_stages(
                        request,
                        outcome="session_changed_deferred",
                        relay_started=relay_started,
                        governed_action_seconds=governed_action_seconds,
                        wait_context=wait_context,
                    )
                    continue
                if is_agent_services_action(str(request.get("action") or "")):
                    # W918: the services this Card allows, through Connection Hub's
                    # gateway with this channel's Card; never the board's Data Bus.
                    # W1098: a call naming a further project goes with that project's Card,
                    # and is refused (work_relay_project_card_unavailable) when it is not open.
                    card_project = str(request.get("card_project_ref") or "").strip()
                    try:
                        card_project = _request_project(request)
                        services_client = _request_client(session, request)
                    except DomainError as exc:
                        logger.warning(
                            "Problem Board agent services refused worker=%s request_id=%s action=%s "
                            "project=%s code=%s",
                            channel.worker_name, str(request.get("request_id") or ""),
                            str(request.get("action") or ""), card_project or "own", exc.code,
                        )
                        raise
                    agent_services = getattr(services_client, "agent_services", None)
                    if not callable(agent_services):
                        logger.warning(
                            "Problem Board agent services refused worker=%s request_id=%s action=%s "
                            "project=%s code=work_agent_services_unavailable",
                            channel.worker_name, str(request.get("request_id") or ""),
                            str(request.get("action") or ""), card_project or "own",
                        )
                        raise DomainError(
                            "work_agent_services_unavailable",
                            "This relay cannot reach the services the Card allows.",
                            status=503,
                            details={"project_ref": card_project},
                        )
                    logger.info(
                        "Problem Board agent services card worker=%s request_id=%s action=%s card=%s",
                        channel.worker_name, str(request.get("request_id") or ""),
                        str(request.get("action") or ""),
                        card_project if services_client is not session.adapter.client else "own",
                    )
                    action_started = time.monotonic()
                    try:
                        result = await agent_services(
                            str(request.get("action") or ""), dict(request.get("payload") or {}),
                        )
                    finally:
                        governed_action_seconds = time.monotonic() - action_started
                else:
                    stable_action = getattr(
                        _request_client(session, request),
                        "action_with_transport_identity",
                        None,
                    )
                    if not callable(stable_action):
                        raise DomainError(
                            "work_coordinate_transport_identity_unavailable",
                            "The worker relay client cannot preserve retry identity.",
                            status=503,
                        )
                    arguments = {
                        "object_ref": str(request.get("object_ref") or ""),
                        "action": str(request.get("action") or ""),
                        "payload": dict(request.get("payload") or {}),
                    }
                    action_started = time.monotonic()
                    try:
                        # W574: a mutation whose earlier send ended with an unknown
                        # outcome is settled by reading the board's durable receipt,
                        # never by sending it again, on any board.
                        settled = await _settle_unknown_by_receipt(stable_action, request, arguments)
                        if settled is not None:
                            result = settled
                        else:
                            result = await stable_action(
                                **arguments,
                                transport_request_id=str(request.get("request_id") or ""),
                            )
                            fresh_send = True
                    finally:
                        governed_action_seconds = time.monotonic() - action_started
                if not isinstance(result, Mapping):
                    raise DomainError(
                        "work_coordinate_response_invalid",
                        "The governed operation returned no response object.",
                        status=502,
                    )
            except Exception as exc:  # noqa: BLE001 - becomes a bounded response
                if (
                    isinstance(exc, DomainError)
                    and exc.code == COORDINATE_LEASE_LOST
                ):
                    continue
                if (
                    isinstance(exc, DomainError)
                    and exc.code == "data_bus_outcome_unknown"
                    and not queue.expired(request)
                ):
                    try:
                        await run_off_loop(
                            queue.defer_after_unknown, request, error=exc, executor=store_executor
                        )
                    except DomainError as queue_exc:
                        if queue_exc.code == COORDINATE_LEASE_LOST:
                            continue
                        raise
                    counts["deferred"] += 1
                    outcome = "outcome_unknown_deferred"
                else:
                    try:
                        await run_off_loop(queue.fail, request, exc, executor=store_executor)
                    except DomainError as queue_exc:
                        if queue_exc.code == COORDINATE_LEASE_LOST:
                            continue
                        raise
                    counts["refused"] += 1
                    outcome = "refused"
            else:
                try:
                    dropped = await self._complete_or_lose_reply(
                        channel, request, arguments, dict(result), queue, store_executor,
                        fresh_send=fresh_send,
                    )
                except DomainError as exc:
                    if exc.code == COORDINATE_LEASE_LOST:
                        continue
                    raise
                if dropped:
                    counts["deferred"] += 1
                    outcome = "outcome_unknown_deferred"
                else:
                    counts["completed"] += 1
                    outcome = "completed"
            log_stages(
                request,
                outcome=outcome,
                relay_started=relay_started,
                governed_action_seconds=governed_action_seconds,
                wait_context=wait_context,
            )
        return counts

    async def _complete_or_lose_reply(
        self,
        channel: WorkerChannelConfig,
        request: Mapping[str, Any],
        arguments: Mapping[str, Any],
        result: dict[str, Any],
        queue: Any,
        store_executor: Any,
        *,
        fresh_send: bool,
    ) -> bool:
        """Complete the request with the board's answer, or drop it on a lose_reply fault (W574).

        Returns True when the answer was discarded and the request deferred as
        an unknown outcome; the next drain settles it by operation.receipt.get,
        never by a resend. Only a fresh send of a keyed mutation qualifies: a
        read, a keyless mutation, the receipt read and a receipt-settled answer
        complete as always.

        Either way this is exactly one store-thread call, as the plain
        completion was, and a cancellation waits for it (run_off_loop): the
        fault step adds no await between the answer and its recording. With no
        fault file the call is the plain completion.
        """

        action = str(arguments.get("action") or "")
        payload = arguments.get("payload") if isinstance(arguments.get("payload"), Mapping) else {}
        eligible = (
            fresh_send
            and not operation_is_read(action)
            and action != RECEIPT_READ_OPERATION
            and bool(str(payload.get("idempotency_key") or "").strip())
        )
        try:
            armed = eligible and relay_fault_may_be_armed(self.config_path, worker_name=channel.worker_name)
        except Exception:  # noqa: BLE001 - the board's answer is kept
            armed = False
        if not armed:
            await run_off_loop(queue.complete, request, result=result, executor=store_executor)
            return False
        outcome = await run_off_loop(
            _complete_or_drop_reply,
            queue,
            request,
            result,
            self.config_path,
            channel.worker_name,
            executor=store_executor,
        )
        failure = outcome.get("check_error")
        if failure:
            logger.warning(
                "Problem Board relay lose-reply check failed code=work_relay_fault_check_failed "
                "worker=%s request_id=%s operation=%s error=%s; %s",
                channel.worker_name,
                str(request.get("request_id") or ""),
                action,
                failure,
                "the request was already deferred" if outcome["dropped"] else "the board's reply is kept",
            )
        if not outcome["dropped"]:
            return False
        logger.warning(
            "Problem Board relay discarded a reply for live acceptance code=%s "
            "fault_id=%s worker=%s request_id=%s operation=%s",
            LOSE_REPLY_CODE,
            str((outcome.get("fault") or {}).get("fault_id") or ""),
            channel.worker_name,
            str(request.get("request_id") or ""),
            action,
        )
        return True

    async def _stop_board_session(self, host: HostRelayConfig, channel: WorkerChannelConfig) -> str:
        """Retire's stop: "stopped", "none" (no session of the board's here, e.g. started by hand), or the refusal."""

        import asyncio
        import secrets

        from . import machine_agents

        try:
            request = machine_agents.request_from({"request_id": "ar_" + secrets.token_urlsafe(18), "action": "stop",
                                                   "worker_name": channel.worker_name})
            await asyncio.get_running_loop().run_in_executor(None, machine_agents.AgentRunner(host).stop, request)
        except DomainError as exc:
            outcome = "none" if exc.code in {"work_agent_not_running", "work_agent_not_recorded_here",
                                             "work_agent_run_program_refused"} else exc.code
        except Exception as exc:  # noqa: BLE001 - named by type; the retirement goes on
            outcome = type(exc).__name__
        else:
            outcome = "stopped"
        logger.info("Problem Board relay channel lifecycle event=retire_session worker_name=%s outcome=%s",
                    channel.worker_name, outcome)
        return outcome

    async def _retire_channel(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        reason: str,
    ) -> dict[str, Any]:
        """Apply the server tombstone to this host's exact session channel."""

        # Retirement first removes the live capability. Only after the Data
        # Bus client has stopped do local state and relay configuration exclude
        # this worker. If close cannot be proved, _drop_session fails closed
        # and this channel remains visible for process-level recovery.
        await self._drop_session(channel.worker_name)
        # The coordinator, 7 Dec 2026 (claude-e2e5 retired at 11:12Z, its tmux session still ran until ended by hand):
        # a session this relay started for the agent is stopped first, by the same path as Stop. A session it didn't
        # start (an agent started by hand) is never touched, and a failed stop never blocks the retirement.
        session = await self._stop_board_session(host, channel)
        identity = WorkerSessionIdentity.create(
            channel.runtime_kind, channel.runtime_session_id
        )
        set_worker_channel_state(
            self.config_path,
            identity=identity,
            state="disabled",
        )
        field = SharedFieldStore(host.field_root)
        try:
            local = field.retire_worker(
                channel.worker_name,
                actor="control-plane",
                reason=reason or "Retired by the Project Board operator.",
            )
        except DomainError as exc:
            if exc.code != "field_record_not_found":
                raise
            local = {}
        # End-to-end rerun 4: the retired agent leaves relay.json (its disabled row is no channel any more).
        try:
            removed = remove_worker_channel(self.config_path, identity=identity)
        except (DomainError, OSError) as exc:
            removed = False
            logger.warning("Problem Board relay channel lifecycle event=not_removed worker_name=%s code=%s",
                           channel.worker_name, getattr(exc, "code", "") or type(exc).__name__)
        return {
            "worker_name": channel.worker_name,
            "worker_identity": channel.worker_identity,
            "state": "retired",
            "reason": reason,
            "session": session,
            "local_record": bool(local),
            "removed_from_config": removed,
        }

    @staticmethod
    def _terminal_listener_reason(listener: Mapping[str, Any] | None) -> str:
        if not listener:
            return ""
        if str(listener.get("state") or "") == "detached":
            return "field_listener_detached"
        subscription = (
            listener.get("subscription")
            if isinstance(listener.get("subscription"), Mapping)
            else {}
        )
        if str(subscription.get("state") or "") == "retired":
            return "field_listener_subscription_retired"
        return ""

    async def _disable_locally_terminal_channels(
        self, host: HostRelayConfig
    ) -> list[dict[str, Any]]:
        """Close and disable channels whose session listener has ended."""

        field = SharedFieldStore(host.field_root)
        retired: list[dict[str, Any]] = []
        for channel in host.workers:
            if channel.state not in {"active", "pending_authorization"}:
                continue
            try:
                listener = field.worker_listener_session(channel.worker_name)
            except DomainError as exc:
                if exc.code != "field_record_not_found":
                    raise
                continue
            reason = self._terminal_listener_reason(listener)
            if not reason:
                continue

            await self._drop_session(channel.worker_name)

            # A user can explicitly resume while an old cycle is closing. Do
            # not disable that new listener: its next cycle must be allowed to
            # re-enter pending authorization.
            try:
                current_listener = field.worker_listener_session(
                    channel.worker_name
                )
            except DomainError as exc:
                if exc.code != "field_record_not_found":
                    raise
                current_listener = None
            current_reason = self._terminal_listener_reason(current_listener)
            if not current_reason:
                continue

            identity = WorkerSessionIdentity.create(
                channel.runtime_kind, channel.runtime_session_id
            )
            try:
                set_worker_channel_state(
                    self.config_path,
                    identity=identity,
                    state="disabled",
                    expected_state=channel.state,
                )
            except DomainError as exc:
                if exc.code != "work_relay_worker_state_changed":
                    raise
                continue
            logger.info(
                "Problem Board relay channel lifecycle event=disabled "
                "worker_name=%s channel_identity=%s reason=%s",
                channel.worker_name,
                channel.worker_identity,
                current_reason,
            )
            retired.append(
                {
                    "worker_name": channel.worker_name,
                    "worker_identity": channel.worker_identity,
                    "state": "retired",
                    "reason": current_reason,
                    "local_record": True,
                }
            )
        return retired

    async def _apply_host_retirements(
        self,
        host: HostRelayConfig,
        results: Sequence[object],
    ) -> list[dict[str, Any]]:
        directives: dict[str, Mapping[str, Any]] = {}
        for result in results:
            if isinstance(result, BaseException) or not isinstance(result, Mapping):
                continue
            for raw in result.get("host_retirements") or []:
                if not isinstance(raw, Mapping):
                    continue
                name = str(raw.get("worker_name") or "")
                identity = str(raw.get("worker_identity") or "")
                if name and identity:
                    directives[name] = raw
        retired: list[dict[str, Any]] = []
        for worker_name, directive in directives.items():
            channel = next(
                (
                    candidate
                    for candidate in host.workers
                    if candidate.worker_name == worker_name
                    and candidate.worker_identity
                    == str(directive.get("worker_identity") or "")
                ),
                None,
            )
            if channel is None or channel.state == "disabled":
                continue
            retired.append(
                await self._retire_channel(
                    host,
                    channel,
                    reason=str(directive.get("retirement_reason") or ""),
                )
            )
        return retired

    # How long a cycle waits for a dropped socket's own reconnect before it
    # replaces the session. The Data Bus client reconnects on its own and each
    # reconnect handshake presents the bearer valid at that moment, so a
    # channel whose runtime is up is back within seconds. A replacement costs
    # a fresh credential and the pacing backoff, minutes rather than seconds.
    reconnect_grace_seconds = 10.0

    async def _await_own_reconnect(
        self, channel: WorkerChannelConfig, session: _ChannelSession
    ) -> bool:
        """True when the session's socket is connected, waiting for its own reconnect first."""

        client = session.adapter.client
        if getattr(client, "connected", True):
            return True
        wait = getattr(client, "wait_until_connected", None)
        if not callable(wait):
            return False
        logger.info(
            "Problem Board relay channel lifecycle event=awaiting_reconnect "
            "worker_name=%s channel_identity=%s replacement_epoch=%d grace_seconds=%.0f",
            channel.worker_name,
            session.channel_identity,
            session.replacement_epoch,
            self.reconnect_grace_seconds,
        )
        connected = bool(await wait(self.reconnect_grace_seconds))
        logger.info(
            "Problem Board relay channel lifecycle event=%s worker_name=%s "
            "channel_identity=%s replacement_epoch=%d",
            "reconnect_observed" if connected else "reconnect_grace_expired",
            channel.worker_name,
            session.channel_identity,
            session.replacement_epoch,
        )
        return connected

    async def _poll_channel(
        self, host: HostRelayConfig, channel: WorkerChannelConfig
    ) -> dict[str, Any]:
        # A file lock and a file read: off the event loop (W456 criterion 4,
        # dev-main 2026-10-05: the lock's holder write held the loop 4.4 s).
        # In this channel's own store thread, not the loop's shared pool: with
        # more channels than that pool has threads, one channel's slow file
        # read queued every other channel's (W456 criterion 1, 2026-10-06).
        injected = await self._channel_off_loop(
            channel,
            consume_relay_fault,
            self.config_path,
            worker_name=channel.worker_name,
        )
        if injected is not None:
            await self._drop_session(channel.worker_name)
            raise DomainError(
                str(injected["code"]),
                "A host operator injected one relay channel-open failure for live acceptance.",
                status=503,
                details={
                    "fault_id": str(injected["fault_id"]),
                    "worker_name": channel.worker_name,
                    "source": "host_operator_live_acceptance",
                },
            )
        session = self._sessions.get(channel.worker_name)
        rebind = getattr(getattr(session, "adapter", None), "rebind_claude_profile", None)
        if callable(rebind):
            # W763: a binding confirmed on this host since the session opened.
            rebind(channel.claude_profile)
        # The Card fingerprint reads the profile file: off the event loop
        # (W456 criterion 4, dev-main 2026-10-05: that read held it 3.2 s).
        if session is not None and not self._session_matches(
            host, channel, session, require_card=False,
            card=await self._channel_off_loop(channel, self._card_fingerprint, host, channel),
        ):
            await self._drop_session(channel.worker_name)
            session = None
        if session is None:
            # The Card can be replaced while the connector opens. The new
            # session then carries the Card read before the open, so it is
            # checked again before anything is drained through it, and
            # reopened once against the Card the profile holds now.
            for _attempt in range(2):
                started = time.monotonic()
                try:
                    with self._trace.stage(
                        "channel.open",
                        channel=channel.worker_name,
                        operation="data_bus.connect",
                    ):
                        session = await self._open_session(host, channel)
                except Exception as exc:
                    failure = staged_failure(
                        exc, operation="channel.open", target=host.endpoint,
                        elapsed_seconds=time.monotonic() - started,
                        retryable=self._is_retryable(exc),
                    )
                    if failure is exc:
                        raise
                    raise failure from exc
                self._sessions[channel.worker_name] = session
                if self._session_matches(
                    host, channel, session, require_card=False,
                    card=await self._channel_off_loop(channel, self._card_fingerprint, host, channel),
                ):
                    break
                logger.info(
                    "Problem Board relay channel lifecycle event=card_replaced_during_open "
                    "worker_name=%s channel_identity=%s replacement_epoch=%d",
                    session.worker_name,
                    session.channel_identity,
                    session.replacement_epoch,
                )
                await self._drop_session(channel.worker_name)
                session = None
            if session is None:
                raise DomainError(
                    "work_relay_channel_card_replaced_during_open",
                    "The worker's Card changed twice while its channel opened; "
                    "the next cycle opens it again.",
                    status=503,
                    details={"worker_name": channel.worker_name},
                )
        # W1116: a further project's Card that failed to open, or dropped, is retried inside the live session, in
        # the background: a slow project Card never holds up the agent's own channel.
        self._schedule_project_card_repair(host, channel, session)
        # A socket the client is reconnecting on its own is given its grace
        # before anything is asked of it. When the grace expires the drain and
        # the poll below fail as they always did, and the cycle records the
        # failure and replaces the session.
        with self._trace.stage(
            "channel.reconnect",
            channel=channel.worker_name,
            operation="data_bus.wait_until_connected",
        ):
            await self._await_own_reconnect(channel, session)
        started = time.monotonic()
        try:
            with self._trace.stage(
                "coordinate.drain",
                channel=channel.worker_name,
                operation="coordinate.claim_and_execute",
            ):
                coordinate = await self._drain_coordinate_for_worker(
                    host,
                    channel,
                    session,
                )
        except Exception as exc:
            failure = staged_failure(
                exc, operation="coordinate.drain", target=channel.worker_name,
                elapsed_seconds=time.monotonic() - started,
                retryable=self._is_retryable(exc),
            )
            if failure is exc:
                raise
            raise failure from exc
        started = time.monotonic()
        try:
            self._channel_status.note_attendance_poll(channel.worker_name)
            with self._trace.stage(
                "attendance.poll",
                channel=channel.worker_name,
                operation="attendance.reconcile",
            ):
                result = await session.adapter.poll_attendances_once()
            attended = getattr(session.adapter, "attended_project_refs", None)
            refs = attended() if callable(attended) else None
            if isinstance(refs, list):
                self._channel_status.note_projects(channel.worker_name, refs)   # W1198: pb agents, board down
            self._transcriber_note_connection(channel.worker_name, session)
            if coordinate["claimed"]:
                result = {**dict(result), "coordinate_requests": coordinate}
            return result
        except BaseException as exc:
            # An unknown outcome keeps the session when its transport is up or
            # only reconnecting, and only while it still belongs to this
            # channel and Card. Anything else, cancellation included, drops it.
            keep_uncertain_session = bool(
                isinstance(exc, DomainError)
                and exc.code == "data_bus_outcome_unknown"
                and _transport_retained(session)
                and self._still_bound(host, channel, session)
            )
            if not keep_uncertain_session:
                await self._drop_session(channel.worker_name)
            if isinstance(exc, Exception):
                failure = staged_failure(
                    exc, operation="attendance.poll", target=channel.worker_name,
                    elapsed_seconds=time.monotonic() - started,
                    retryable=self._is_retryable(exc),
                )
                if failure is not exc:
                    raise failure from exc
            raise

    async def aclose(self) -> None:
        # W1258: first, while every agent's route still works, each open terminal's page is told the machine is
        # reconnecting (bounded); it reopens by itself when this relay is back.
        if self._terminals is not None:
            with contextlib.suppress(Exception):
                await self._terminals.farewell()
        # Stop side servers before any session closes, so no drain starts on a
        # client that is being torn down.
        await self.stop_coordinate_server()
        await self.stop_outbox_server()
        await self.stop_local_state_maintenance()
        await self.stop_loop_lag_sampler()
        await self._transcriber.close()
        await self._residents.aclose()
        await self._machine_presence.aclose()
        if self._machine_agents is not None:
            await self._machine_agents.aclose()
        streams = list(self._machine_streams.values())
        self._machine_streams.clear()
        for task in streams:
            task.cancel()
        for task in streams:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._terminals is not None:
            await self._terminals.aclose()
        # W461: turns still running now are counted once as abandoned at
        # shutdown, before their cancellation below, and the final bucket is
        # handed to the writer with one bounded wait.
        try:
            await self._trace.close_accounting()
        except Exception:  # noqa: BLE001 - accounting never blocks shutdown
            logger.warning("Problem Board relay turn accounting close failed", exc_info=True)
        for worker_name in list(self._channel_turns):
            await self._cancel_channel_turn(worker_name)
        for worker_name in list(self._beside_notifies):
            await self._cancel_notify_beside_turn(worker_name)
        self._store_executors.shutdown()
        self._mail_scan_executors.shutdown()
        self._console_message_counts.close()
        self._work_measures.close()
        self._local_work_scanner.close()
        for worker_name in list(self._sessions):
            await self._drop_session(worker_name)

    def _listener_reconciliation_signature(
        self, worker_path: Path
    ) -> tuple:
        try:
            stat = worker_path.stat()
        except OSError:
            stat_signature = None
        else:
            stat_signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        cache_key = str(worker_path)
        cached = self._listener_signature_cache.get(cache_key)
        if cached is not None and cached[0] == stat_signature:
            return cached[1]
        if stat_signature is None:
            semantic = ("missing",)
        else:
            try:
                worker = read_json(worker_path)
            except DomainError as exc:
                semantic = ("unreadable", exc.code)
            else:
                listener = (
                    worker.get("listener")
                    if isinstance(worker.get("listener"), Mapping)
                    else {}
                )
                subscription = (
                    listener.get("subscription")
                    if isinstance(listener.get("subscription"), Mapping)
                    else {}
                )
                terminal_reason = self._terminal_listener_reason(listener)
                if terminal_reason:
                    semantic = ("terminal", terminal_reason)
                elif subscription.get("queue_reconciliation_required"):
                    semantic = (
                        "required",
                        str(subscription.get("outstanding_wake_id") or ""),
                        tuple(subscription.get("wake_queued_submission_ids") or []),
                    )
                else:
                    semantic = (
                        "settled",
                        str(listener.get("state") or ""),
                        str(subscription.get("state") or ""),
                    )
        self._listener_signature_cache[cache_key] = (stat_signature, semantic)
        return semantic

    def _local_work_signature(
        self,
        field_root: Path,
        *,
        worker_names: Sequence[str] = (),
        served_workers: frozenset[str] = frozenset(),
    ) -> tuple:
        """What locally raised work looks like right now, cheaply.

        Push covers work that arrives from the board. It does not cover work
        raised on this machine: an operator action lands in the local field as
        an outbox row or an operator response, and nothing on the Data Bus
        announces it. Without this the relay sleeps to the ceiling before
        noticing, so a click waits thirty seconds for a relay that was idle the
        whole time.
        """

        control = field_root / ".problem-board"
        # W875 (A4): rows of a worker the side servers will serve (both servers up and that worker's session open)
        # are served beside the cycle and are no reason to run every channel's full turn (each with board pulls).
        # Rows of every other worker keep waking the cycle, which opens the session and drains them.
        unserved = [name for name in worker_names if name not in served_workers]
        cycle_drains = unserved if served_workers else list(worker_names)
        signature: list[tuple] = []
        if cycle_drains or not served_workers:
            signature.append(
                ("outbox-ready", OutboxStore(control).ready_signature(worker_names=cycle_drains))
            )
        response_directory = control / "operator-responses"
        try:
            response_entries = sorted(response_directory.iterdir())
        except OSError:
            signature.append(("operator-responses", None))
        else:
            newest = 0
            for entry in response_entries:
                try:
                    newest = max(newest, entry.stat().st_mtime_ns)
                except OSError:
                    continue
            signature.append(
                ("operator-responses", len(response_entries), newest)
            )
        if cycle_drains or not served_workers:
            signature.append(
                (
                    "coordinate",
                    *CoordinateQueue(field_root).work_signature(
                        worker_names=cycle_drains
                    ),
                )
            )
        for worker_name in sorted(set(worker_names)):
            worker_path = control / "workers" / f"{worker_name}.json"
            signature.append(
                (
                    "worker-listener",
                    worker_name,
                    *self._listener_reconciliation_signature(worker_path),
                )
            )
        fault_root = self.config_path.parent / "relay-faults"
        try:
            fault_entries = sorted(fault_root.glob("*.json"))
        except OSError:
            signature.append(("relay-faults", None))
        else:
            newest = 0
            for entry in fault_entries:
                try:
                    newest = max(newest, entry.stat().st_mtime_ns)
                except OSError:
                    continue
            signature.append(("relay-faults", len(fault_entries), newest))
        return tuple(signature)

    async def _local_work_handles(
        self, field_root: Path
    ) -> tuple[CoordinateQueue, OutboxStore, str]:
        """The local-work wait's queue, outbox and resolved key, built off the loop (W456).

        Building them resolves the field path, a filesystem call: on dev-main
        (2026-10-05) that resolve held the event loop 3.7 s. They are built
        once per field root in a thread and kept on this relay; a relay serves
        one field for its lifetime.
        """

        key = str(field_root)
        cache = self.__dict__.setdefault("_local_work_handle_cache", {})
        handles = cache.get(key)
        if handles is None:
            def build() -> tuple[CoordinateQueue, OutboxStore, str]:
                return (
                    CoordinateQueue(field_root),
                    OutboxStore(field_root / ".problem-board"),
                    str(field_root.expanduser().resolve()),
                )

            handles = await asyncio.to_thread(build)
            cache[key] = handles
        return handles

    async def _wait_for_local_work(
        self,
        field_root: Path,
        timeout_seconds: float,
        *,
        worker_names: Sequence[str] = (),
        served_workers: Callable[[], frozenset[str]] | None = None,
    ) -> bool:
        """Wake on work raised on this machine, the way push wakes on the board.

        Every signature here is a pure directory read with no lock and no
        claim, and it runs off the event loop: the scans blocked the loop for
        3.2 s on 2026-10-01 (W456). They run in the relay's one local-work
        scanner thread, and a wait joins a scan of the same kind that is
        already running: a cancelled wait leaves its scan to finish and serve
        the next wait, and never adds a scan beside it (W459, W321).
        """

        coordinate_queue, outbox, outbox_key = await self._local_work_handles(field_root)
        scanned = (str(field_root), tuple(sorted(worker_names)))
        scan = self._local_work_scanner.scan
        served = served_workers() if served_workers is not None else frozenset()
        if served:
            # W875 (A4): the coordinate and outbox servers serve these workers' rows beside the cycle; only other
            # local work (other workers' rows, operator responses, listener state, relay faults) starts a full
            # cycle. A change in who is served (a server stopped, a session closed or opened) wakes the cycle once.
            def side_signature(*args: Any, **kwargs: Any) -> tuple:
                return self._local_work_signature(*args, served_workers=served, **kwargs)

            key = ("local-work-side-served", *scanned, tuple(sorted(served)))
            initial = await scan(key, side_signature, field_root, worker_names=worker_names)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + max(0.0, float(timeout_seconds))
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                await asyncio.sleep(min(0.25, remaining))
                if served_workers is not None and served_workers() != served:
                    return True
                if await scan(key, side_signature, field_root, worker_names=worker_names) != initial:
                    return True
        if await scan(
            ("coordinate-ready", *scanned),
            coordinate_queue.has_ready_work,
            worker_names=worker_names,
        ):
            return True
        ready_signature = await scan(
            ("outbox-ready", *scanned), outbox.ready_signature, worker_names=worker_names
        )
        if (
            ready_signature
            and self._local_outbox_ready_signatures.get(outbox_key, ())
            != ready_signature
        ):
            self._local_outbox_ready_signatures[outbox_key] = ready_signature
            return True
        initial = await scan(
            ("local-work", *scanned),
            self._local_work_signature,
            field_root,
            worker_names=worker_names,
        )
        # Close the check-to-baseline race: a row that became the baseline is
        # already work and must not wait for a second change.
        ready_signature = await scan(
            ("outbox-ready", *scanned), outbox.ready_signature, worker_names=worker_names
        )
        if (
            ready_signature
            and self._local_outbox_ready_signatures.get(outbox_key, ())
            != ready_signature
        ):
            self._local_outbox_ready_signatures[outbox_key] = ready_signature
            return True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout_seconds))
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.25, remaining))
            if await scan(
                ("local-work", *scanned),
                self._local_work_signature,
                field_root,
                worker_names=worker_names,
            ) != initial:
                self._local_outbox_ready_signatures[outbox_key] = await scan(
                    ("outbox-ready", *scanned),
                    outbox.ready_signature,
                    worker_names=worker_names,
                )
                return True

    @staticmethod
    def _profile_store_signature(path: Path) -> tuple[int, int, int] | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    async def _wait_for_profile_store_change(
        self, path: Path, timeout_seconds: float
    ) -> bool:
        """Use local profile persistence as a wake hint, never as authorization."""

        initial = self._profile_store_signature(path)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout_seconds))
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.5, remaining))
            if self._profile_store_signature(path) != initial:
                return True

    def _record_push_state(
        self, *, push_sessions: int, sessions: int, ceiling_seconds: float
    ) -> None:
        """Report the transition between push and ceiling, not every cycle.

        Degradation here is invisible by construction: the relay keeps working,
        just slowly, so nothing fails and nobody is told. The log already
        carried the evidence, work_relay_transport_unavailable over five hundred
        times, while the only thing that reached a person was that opening a
        plan node took half a minute.
        """

        degraded = sessions > 0 and push_sessions == 0
        if degraded == getattr(self, "_push_degraded", None):
            return
        self._push_degraded = degraded
        # Write it where an operator can read it. A log line is evidence only
        # for whoever already suspects the relay; the point of this item is
        # that the slowdown reaches the board without anyone suspecting first.
        try:
            host = HostRelayConfig.load(self.config_path)
            SharedFieldStore(host.field_root).record_relay_transport_state(
                degraded=degraded,
                reason="relay_push_transport_unavailable" if degraded else "",
                ceiling_seconds=ceiling_seconds,
            )
        except Exception:  # noqa: BLE001
            # Reporting the degradation must never become a second failure on
            # top of it. The log below still runs.
            logger.debug("Could not record relay transport state.", exc_info=True)
        if degraded:
            logger.warning(
                "Problem Board relay lost its push transport; every wake now "
                "waits the full reconciliation ceiling of %.0fs. Operator "
                "actions will feel slow until it returns. sessions=%d",
                ceiling_seconds,
                sessions,
            )
        else:
            logger.info(
                "Problem Board relay is waking on push again: %d of %d sessions.",
                push_sessions,
                sessions,
            )

    async def wait_for_wakeup(
        self, timeout_seconds: float, stop_event: asyncio.Event | None = None
    ) -> bool:
        """Wake a reconciliation cycle on PB push without treating push as state."""

        waiters = []
        push_waiters: dict[asyncio.Task, ProblemBoardHostRelayAdapter] = {}
        push_channels: dict[asyncio.Task, str] = {}
        push_sessions = 0
        for channel_name, session in self._sessions.items():
            wait_for_event = getattr(session.adapter.client, "wait_for_event", None)
            if callable(wait_for_event):
                push_sessions += 1
                waiter = asyncio.create_task(
                    wait_for_event(float(timeout_seconds))
                )
                waiters.append(waiter)
                push_waiters[waiter] = session.adapter
                push_channels[waiter] = str(channel_name)
        # A relay with no push waiter is not idle, it is deaf, and the only
        # symptom anyone ever sees is that the board feels slow. Losing the Data
        # Bus turns every wake into the full ceiling, so say so once per
        # transition rather than letting it read as normal latency.
        # Every file step of the wait runs in the host-config thread, never on
        # the shared loop (W456 criterion 4): each wake read the config and the
        # fault file inline, and the push-state record wrote one.
        host_executor = self._store_executors.for_channel("host-config")
        await run_off_loop(
            self._record_push_state,
            push_sessions=push_sessions,
            sessions=len(self._sessions),
            ceiling_seconds=float(timeout_seconds),
            executor=host_executor,
        )
        host = await self._load_host_config()
        active_worker_names = [
            worker.worker_name for worker in host.workers if worker.state == "active"
        ]
        relay_worker_names = [
            worker.worker_name
            for worker in host.workers
            if worker.state in {"active", "pending_authorization"}
        ]
        if await run_off_loop(
            pending_relay_faults,
            self.config_path,
            worker_names=active_worker_names,
            executor=host_executor,
        ):
            return False
        # An operator action is not a board event, so push never carries it.
        # This waiter is what makes a click cost its own latency instead of the
        # reconciliation ceiling.
        local_work = asyncio.create_task(
            self._wait_for_local_work(
                host.field_root,
                float(timeout_seconds),
                worker_names=relay_worker_names,
                served_workers=self._side_served_workers,
            )
        )
        waiters.append(local_work)
        if (
            host.connection_hub_state_root is not None
            and any(worker.state == "pending_authorization" for worker in host.workers)
        ):
            waiters.append(
                asyncio.create_task(
                    self._wait_for_profile_store_change(
                        host.connection_hub_state_root / "profiles.json",
                        float(timeout_seconds),
                    )
                )
            )
        # A channel turn that ended after its cycle returned wakes the next
        # cycle at once (W456): its outcome is reported, and a channel whose
        # socket dropped starts its reopen without waiting out the interval.
        late_turn = self._late_turn_finished
        if late_turn is not None:
            waiters.append(asyncio.create_task(late_turn.wait()))
        stop_task = (
            asyncio.create_task(stop_event.wait()) if stop_event is not None else None
        )
        if stop_task is not None:
            waiters.append(stop_task)
        if not waiters:
            if stop_event is None:
                await asyncio.sleep(timeout_seconds)
                return False
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                return False
            return True
        done, pending = await asyncio.wait(
            waiters,
            timeout=max(0.1, float(timeout_seconds)),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            adapter = push_waiters.get(task)
            if adapter is None or task.cancelled():
                if task is local_work and not task.cancelled():
                    self._channel_next_at.clear()   # an operator action or an agent's send: every channel is due
                continue
            try:
                event = task.result()
            except Exception:  # noqa: BLE001 - the next poll owns transport recovery
                continue
            if not isinstance(event, Mapping):
                continue
            # the push reached this channel's session: this channel turns now, the others keep their own time
            self._channel_next_at.pop(push_channels.get(task, ""), None)
            data = event.get("data")
            if not isinstance(data, Mapping):
                data = event
            kind = str(data.get("kind") or "")
            if kind in {
                "project.linked",
                "project.unlinked",
                "worker.retired",
            }:
                # Attendance is server-owned. A targeted transition event is
                # the explicit reason to bypass the discovery heartbeat
                # deadline for this channel; unrelated pushes only reconcile
                # controls and cannot amplify its presence traffic.
                refs = data.get("refs")
                adapter.request_attendance_refresh(
                    kind=kind,
                    refs=refs if isinstance(refs, Mapping) else {},
                )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        stopping = bool(stop_task is not None and stop_task in done and stop_task.result())
        if stopping:
            await self.stop_coordinate_server()
            await self.stop_outbox_server()
        return stopping

    # -- local-state housekeeping, beside the channel cycle -------------------

    LOCAL_STATE_MAINTENANCE_FIRST_DELAY_SECONDS = 30.0
    LOCAL_STATE_MAINTENANCE_INTERVAL_SECONDS = 300.0

    def _ensure_loop_lag_sampler(self) -> None:
        """Run the trace's event-loop lag sampler beside the channel cycle (W448)."""

        task = self._loop_lag_task
        if task is not None and task.done() and not task.cancelled():
            error = task.exception()
            if error is not None:
                # Without this line, no stall lines would read the same as
                # no sampler at all.
                logger.warning(
                    "Problem Board relay loop-lag sampler ended error=%s; restarting",
                    type(error).__name__,
                )
        if task is None or task.done():
            self._loop_lag_task = asyncio.create_task(
                self._trace.sample_loop_lag(),
                name="problem-board-relay-loop-lag",
            )
            # The sampler's beat feeds the watchdog thread, which names the
            # frames holding the loop while a stall is happening (W456).
            self._trace.watchdog.start()
            self._trace.accounting.announce_process_start()

    # --- W1051: the machine's transcriber ------------------------------

    def _transcribe_enabled(self) -> bool:
        """W1086: this machine's transcription switch from its host config (``pb host configure --transcribe``),
        re-read only when the file changed. An unreadable config keeps the last value, or the default."""

        try:
            mtime = Path(self.config_path).stat().st_mtime
        except OSError:
            mtime = -1.0
        cached = self._transcribe_setting
        if cached is not None and cached[0] == mtime:
            return cached[1]
        try:
            enabled = HostRelayConfig.load(self.config_path).transcribe
        except (OSError, DomainError, ValueError):
            enabled = cached[1] if cached is not None else TRANSCRIBE_DEFAULT
        self._transcribe_setting = (mtime, enabled)
        return enabled

    def _transcriber_client(self, worker_name: str, project_ref: str = "") -> ControlClient | None:
        """A worker's live client for the transcriber in ``project_ref``: that project's own Card for a further
        project (W1140: the agent's own Card is refused there), else the agent's own; None while closing,
        reconnecting, or while the project's own Card is not connected."""

        session = self._sessions.get(worker_name)
        if session is None or session.closing:
            return None
        if project_ref:
            try:
                client = session.adapter._project_client(project_ref)
            except DomainError:
                return None
        else:
            client = session.adapter.client
        if not getattr(client, "connected", True):
            return None
        return client

    def _transcriber_note_connection(self, worker_name: str, session: "_ChannelSession") -> None:
        """After an attendance poll: on a new connection, let the transcriber check the role and drain."""

        client = session.adapter.client
        key = (id(client), int(getattr(client, "connection_generation", 0) or 0))
        if self._transcriber_connections.get(worker_name) == key:
            return
        self._transcriber_connections[worker_name] = key
        cache = getattr(session.adapter, "_attendance_cache", None) or {}
        items = cache.get("items") if isinstance(cache, Mapping) else None
        project_refs = sorted({
            str(item.get("project_ref") or "")
            for item in (items or [])
            if isinstance(item, Mapping) and item.get("project_ref")
        })
        self._transcriber.connected(worker_name, project_refs, client)

    async def _transcriber_capabilities_changed(self) -> None:
        """Publish every connected channel again at once, so the board sees the new readiness."""

        for worker_name, session in list(self._sessions.items()):
            if self._transcriber_client(worker_name) is None:
                continue
            try:
                await session.adapter._publish_worker(
                    reconcile_ceiling_seconds=session.adapter._published_interval
                )
            except Exception as exc:  # the next registration publishes it anyway
                logger.warning(
                    "Problem Board transcriber capability publish failed worker=%s error=%s",
                    worker_name,
                    getattr(exc, "code", "") or type(exc).__name__,
                )

    async def stop_loop_lag_sampler(self) -> None:
        self._trace.watchdog.stop()
        task = self._loop_lag_task
        self._loop_lag_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _ensure_local_state_maintenance(self, field_root: Path) -> None:
        task = self._maintenance_task
        if task is None or task.done():
            self._maintenance_task = asyncio.create_task(
                self._maintain_local_state(field_root),
                name="problem-board-local-state-maintenance",
            )

    async def stop_local_state_maintenance(self) -> None:
        task = self._maintenance_task
        self._maintenance_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _read_root_maintenance(self) -> dict[str, Any]:
        """The host's repository map and read-root state file, read each pass (W262).

        Read from the host config on every pass, so a read root added by the
        operator is advanced without a restart. A config that cannot be read
        skips only this job.
        """

        try:
            host = HostRelayConfig.load(self.config_path)
            repositories = RepositoryMap.from_mapping(
                host.repository_mapping(), require_existing=False
            )
        except Exception:  # noqa: BLE001 - housekeeping never stops the relay
            logger.debug("Read-root housekeeping skipped: host config unreadable", exc_info=True)
            return {}
        if not repositories.read_roots:
            return {}
        return {
            "repositories": repositories,
            "read_roots_state": self.config_path.parent / READ_ROOTS_STATE,
        }

    async def _maintain_local_state(self, field_root: Path) -> None:
        """Run housekeeping in a thread, first shortly after start, then on an interval.

        Whether retention is due is recorded in the field (LS4), so this
        interval only decides how often the check runs.
        """

        await asyncio.sleep(self.LOCAL_STATE_MAINTENANCE_FIRST_DELAY_SECONDS)
        while True:
            try:
                await asyncio.to_thread(
                    run_local_state_maintenance,
                    SharedFieldStore(field_root),
                    **self._read_root_maintenance(),
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - housekeeping never stops the relay
                logger.warning(
                    "Problem Board local-state maintenance failed field=%s",
                    field_root,
                    exc_info=True,
                )
            await asyncio.sleep(self.LOCAL_STATE_MAINTENANCE_INTERVAL_SECONDS)

    def _side_served_workers(self) -> frozenset[str]:
        """W875 (A4): workers whose outbox and coordinate rows the side servers serve right now.

        Both servers must run, and the worker must have an open, non-closing session: the servers skip a worker
        without one and leave it to the cycle (outbox_drain.py; ``serve_coordinate_once``).
        """

        if not self._side_servers_running():
            return frozenset()
        return frozenset(
            name for name, session in self._sessions.items()
            if session is not None and not getattr(session, "closing", False)
        )

    def _side_servers_running(self) -> bool:
        """W875 (A4): both beside-the-cycle servers are up, so outbox and coordinate rows need no full cycle."""

        coordinate = self._coordinate_task
        outbox = getattr(self._outbox_server, "task", None)
        return (
            coordinate is not None and not coordinate.done()
            and outbox is not None and not outbox.done()
        )

    # -- outbox rows, served beside the channel cycle -----------------------

    def _ensure_outbox_server(self) -> None:
        self._outbox_server.ensure_started()

    async def stop_outbox_server(self) -> None:
        await self._outbox_server.stop()

    def serve_outbox_once(self) -> list[str]:
        return self._outbox_server.serve_once()

    # -- coordinate requests, served beside the channel cycle -----------------

    COORDINATE_SERVE_INTERVAL_SECONDS = 0.25

    def _ensure_coordinate_server(self) -> None:
        task = self._coordinate_task
        if task is None or task.done():
            self._coordinate_task = asyncio.create_task(
                self._serve_coordinate_requests(),
                name="problem-board-coordinate-server",
            )

    async def stop_coordinate_server(self) -> None:
        tasks = [
            task
            for task in (self._coordinate_task, *self._coordinate_draining.values(),
                         *self._coordinate_checking.values())
            if task is not None and not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._coordinate_task = None
        self._coordinate_draining.clear()
        self._coordinate_checking.clear()

    async def _serve_coordinate_requests(self) -> None:
        """Serve local coordinate requests as they arrive, not once per cycle.

        Why: the channel cycle runs every channel's network work together and
        waits for the slowest, so a request that arrived mid-cycle can wait out
        a reload or another channel's Data Bus timeout. Claims stay exclusive per
        request, so the cycle's own drain remains a safe fallback.
        """

        while True:
            try:
                await self.serve_coordinate_pass(wait=False)
            except Exception:  # noqa: BLE001 - the next pass retries
                logger.warning("Problem Board coordinate server pass failed", exc_info=True)
            await asyncio.sleep(self.COORDINATE_SERVE_INTERVAL_SECONDS)

    def serve_coordinate_once(self) -> list[str]:
        """Start a drain for each worker with ready requests and an open channel.

        Returns the worker names a drain was started for. A worker without an
        open session is left to the cycle. A retained connected session with
        unknown delivery may recover before periodic backoff, but its live
        channel/Card fences still apply; unavailable transport remains fenced.
        This form reads files inline, for tests and one-shot callers; the
        relay's own loop runs ``serve_coordinate_pass``.
        """

        host = HostRelayConfig.load(self.config_path)
        return self._start_coordinate_drains(
            host, self._coordinate_ready(host, self._coordinate_candidates(host))
        )

    async def serve_coordinate_pass(self, *, wait: bool = True) -> list[str]:
        """``serve_coordinate_once`` with every file read off the event loop (W461).

        It runs every 0.25 s for every channel. Inline, its host config read
        and request-queue globs were the most frequent relay loop block on
        2026-10-02 (51 of 128 before the upgrade).

        Each channel is checked in its own store thread, as its own task
        (W456 criterion 1, 2026-10-06): one shared thread checked every
        channel's queue and Card in turn, so a slow read for one channel held
        every other channel's coordinate calls. The server loop does not wait
        for a channel's check (``wait=False``); a channel still being checked
        is skipped until it finishes. One-shot callers and tests wait.
        """

        host = await self._load_host_config()
        launched = []
        for name, session in self._coordinate_candidates(host):
            if name in self._coordinate_checking:
                continue
            task = asyncio.create_task(
                self._check_coordinate_candidate(host, name, session),
                name=f"problem-board-coordinate-check-{name}",
            )
            self._coordinate_checking[name] = task
            task.add_done_callback(
                lambda done, name=name: self._coordinate_checking.pop(name, None)
                if self._coordinate_checking.get(name) is done else None
            )
            launched.append(task)
        if not wait or not launched:
            return []
        return [name for name in await asyncio.gather(*launched) if name]

    async def _check_coordinate_candidate(
        self, host: HostRelayConfig, name: str, session: "_ChannelSession"
    ) -> str:
        """One channel's ready requests and Card, in its own store thread; starts its drain."""

        executor = self._store_executors.for_channel(name)
        ready = await run_off_loop(self._coordinate_ready, host, [(name, session)], executor=executor)
        # A session may have closed, been replaced or had its Card replaced
        # while the files were read. The loop state is checked again here; the
        # Card is read once more off the loop, and only what still matches is
        # dispatched in the same loop step as that answer (W461 review P1).
        ready = self._still_coordinate_candidates(host, ready)
        if not ready:
            return ""
        bound = await run_off_loop(self._coordinate_cards_match, host, ready, executor=executor)
        started = self._start_coordinate_drains(
            host,
            [(n, s) for n, s in self._still_coordinate_candidates(host, ready) if n in bound],
        )
        return started[0] if started else ""

    def _still_coordinate_candidates(
        self, host: HostRelayConfig, ready: Sequence[tuple[str, "_ChannelSession"]]
    ) -> list[tuple[str, "_ChannelSession"]]:
        still = {name: session for name, session in self._coordinate_candidates(host)}
        return [(name, session) for name, session in ready if still.get(name) is session]

    def _mark_attempt_and_read_card(
        self,
        queue: CoordinateQueue,
        request: Mapping[str, Any],
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
    ) -> tuple[dict[str, Any], str]:
        """Persist the attempt, then read the Card the dispatch must still match; store thread."""

        marked = queue.mark_attempt(request)
        return marked, self._card_fingerprint(host, channel)

    def _dispatch_fence_failure(
        self,
        channel: WorkerChannelConfig,
        session: "_ChannelSession",
        card_now: str,
    ) -> str:
        """Why ``session`` may no longer carry a request now, or ``""``; loop state only."""

        if self._sessions.get(channel.worker_name) is not session:
            return "session_replaced"
        if session.closing:
            return "session_closing"
        if session.profile != channel.profile or session.channel_identity != channel.worker_identity:
            return "channel_changed"
        if session.card_fingerprint != card_now:
            return "card_changed"
        return ""

    def _coordinate_cards_match(
        self, host: HostRelayConfig, ready: Sequence[tuple[str, "_ChannelSession"]]
    ) -> set[str]:
        """Names whose session still matches its channel and current Card; reads the profile record."""

        channels = {channel.worker_name: channel for channel in host.workers}
        return {
            name
            for name, session in ready
            if self._session_matches(host, channels[name], session, require_card=True)
        }

    def _coordinate_candidates(self, host: HostRelayConfig) -> list[tuple[str, "_ChannelSession"]]:
        """Channels whose open session may carry a coordinate drain now; loop state only."""

        candidates: list[tuple[str, _ChannelSession]] = []
        for channel in host.workers:
            name = channel.worker_name
            if channel.state != "active" or name in self._coordinate_draining:
                continue
            if self._coordinate_drain_lock(name).locked():
                continue  # the cycle is draining this worker now
            session = self._sessions.get(name)
            if session is None or session.closing:
                continue
            if not self._pacing.channel_request_due(
                name, connected=bool(getattr(session.adapter.client, "connected", False))
            ):
                continue
            candidates.append((name, session))
        return candidates

    def _coordinate_ready(
        self, host: HostRelayConfig, candidates: Sequence[tuple[str, "_ChannelSession"]]
    ) -> list[tuple[str, "_ChannelSession"]]:
        """The candidates with ready requests whose session matches its channel and Card.

        Reads files: the request queue, then the profile record. Only the
        session opened for this exact channel and Card may carry its
        requests. During a replacement the cached session can still belong to
        the old one; the cycle drops and reopens it before its own drain, and
        until then the requests wait. The Card is read only when there is
        work to carry.
        """

        queue = CoordinateQueue(host.field_root)
        channels = {channel.worker_name: channel for channel in host.workers}
        # Runs in the coordinate-server thread and reads the loop-owned session
        # attributes (closing, profile, Card fingerprint): plain attribute
        # reads under the GIL, and the loop re-checks that each session is
        # still the same before it starts a drain.
        ready: list[tuple[str, _ChannelSession]] = []
        for name, session in candidates:
            if not queue.has_ready_work(worker_names=[name]):
                continue
            if not self._session_matches(host, channels[name], session, require_card=True):
                continue
            ready.append((name, session))
        return ready

    def _start_coordinate_drains(
        self, host: HostRelayConfig, ready: Sequence[tuple[str, "_ChannelSession"]]
    ) -> list[str]:
        channels = {channel.worker_name: channel for channel in host.workers}
        started: list[str] = []
        for name, session in ready:
            if name in self._coordinate_draining:
                continue
            task = asyncio.create_task(
                self._drain_coordinate_beside_cycle(host, channels[name], session),
                name=f"problem-board-coordinate-{name}",
            )
            self._coordinate_draining[name] = task
            started.append(name)
        return started

    async def _drain_coordinate_beside_cycle(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        session: _ChannelSession,
    ) -> None:
        try:
            # The Card is checked again here, as the drain's first step: the
            # pass that started it read the Card in a thread, and a Card
            # replaced between that read and this task would otherwise carry
            # requests under the old one (W461 review). Off the loop, fail
            # closed: a mismatch leaves the requests to the cycle.
            still_bound = await run_off_loop(
                self._session_matches,
                host,
                channel,
                session,
                require_card=True,
                executor=self._store_executors.for_channel("coordinate-server"),
            )
            if not still_bound:
                logger.info(
                    "Problem Board coordinate drain beside the cycle skipped worker=%s reason=card_changed",
                    channel.worker_name,
                )
                return
            await self._drain_coordinate_for_worker(host, channel, session)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - per-request errors are already answered
            logger.warning(
                "Problem Board coordinate drain beside the cycle failed worker=%s",
                channel.worker_name,
                exc_info=True,
            )
        finally:
            self._coordinate_draining.pop(channel.worker_name, None)

    # -- one channel's turn, independent of every other channel (W456) --------

    # How long a cycle waits for the turns it started. Half a second reports
    # a prompt outcome in the cycle that started it, so the cycle still says
    # when every channel failed (the host runtime's degraded state and retry
    # rest on it), while a hung new turn costs the other channels at most this
    # once: later cycles never wait for it. A turn that ends later reports in
    # the next cycle, and a failed one wakes that cycle at once. A one-shot
    # `pb relay --once` sets this to the whole turn ceiling.
    CHANNEL_TURN_CYCLE_GRACE_SECONDS = 0.5
    # The ceiling on one channel's whole turn: poll, retirements and its own
    # finishing. Each network call inside has its own transport timeout; this
    # bounds a turn that hangs beyond them, so a hung channel fails alone with
    # a named outcome and backs off.
    CHANNEL_TURN_DEADLINE_SECONDS = 300.0
    # How long a cancelled turn and its session drop are awaited. Past it the
    # relay goes on and logs the leftover, so cleanup never holds a channel.
    CHANNEL_TURN_CLEANUP_SECONDS = 10.0

    def _start_channel_turn(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        fingerprint: str | None,
    ) -> asyncio.Task:
        task = asyncio.create_task(
            self._channel_turn(host, channel, fingerprint=fingerprint),
            name=f"problem-board-channel-turn-{channel.worker_name}",
        )
        self._channel_turns[channel.worker_name] = task
        return task

    async def _cancel_channel_turn(self, worker_name: str) -> None:
        task = self._channel_turns.pop(worker_name, None)
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def _late_turn_done(self, task: asyncio.Task) -> None:
        """Wake the next cycle for a late turn that needs a prompt report.

        A failed, refused, activated or retiring turn is reported at once. A
        successful poll waits for the ordinary interval, so turns that end
        quickly never make the cycle spin.
        """

        if self._late_turn_finished is None or task.cancelled():
            return
        if task.exception() is None:
            outcome = task.result()
            if not (
                outcome["failure"] is not None
                or outcome["pending_row"] is not None
                or outcome["promoted"]
                or outcome["retired"]
            ):
                return
        self._late_turn_finished.set()

    def _turn_outcome(
        self, worker_name: str, task: asyncio.Task
    ) -> dict[str, Any] | None:
        """A finished turn's outcome, or None when it was cancelled or broke."""

        if task.cancelled():
            return None
        error = task.exception()
        if error is not None:
            logger.warning(
                "Problem Board relay channel turn failed worker=%s "
                "error_type=%s error_code=%s message=%s",
                worker_name,
                failure_type(error),
                self._failure_code(error),
                failure_message(error),
                exc_info=error,
            )
            return None
        return task.result()

    @staticmethod
    def _empty_turn_outcome() -> dict[str, Any]:
        return {
            "worker_row": None,
            "pending_row": None,
            "failure": None,
            "next_poll_seconds": None,
            "demoted": 0,
            "promoted": 0,
            "retired": [],
        }

    async def _channel_turn(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        fingerprint: str | None,
    ) -> dict[str, Any]:
        """One channel turn, counted once with its own opaque id (W461).

        The id is set in this task's context before the body task is made, so
        the body, its stages, its coordinate requests and its executor calls
        carry it. Every way out (result, deadline, failure, cancellation) is
        classified once; nothing about the turn itself changes.
        """

        turn = self._trace.begin_turn(channel.worker_name)
        outcome, code = "cancelled", ""
        try:
            result = await self._channel_turn_under_deadline(
                host, channel, fingerprint=fingerprint
            )
            failure = result.get("failure")
            if failure is None:
                outcome = "succeeded"
            else:
                code = self._failure_code(failure)
                outcome = (
                    "deadline"
                    if code == "work_relay_channel_turn_deadline_exceeded"
                    else "failed"
                )
            return result
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except BaseException as exc:
            outcome, code = "failed", self._failure_code(exc)
            raise
        finally:
            self._trace.end_turn(turn, outcome, code=code)
            self._channel_status.note_turn(channel.worker_name, outcome, code)
            self._write_channel_status_soon()

    def _write_channel_status_soon(self) -> None:
        """Write the channels' status in a thread when due; never awaited by a turn."""

        if not self._channel_status.due():
            return
        running = self._channel_status_write
        if running is not None and not running.done():
            return
        snapshot = self._channel_status.take_snapshot(local_work_scanner=self._local_work_scanner.stats())
        write = asyncio.ensure_future(
            asyncio.to_thread(write_channel_status, self.config_path, snapshot)
        )
        write.add_done_callback(
            lambda done: done.cancelled()
            or done.exception() is None
            or logger.warning(
                "Problem Board relay channel status not written error_type=%s",
                type(done.exception()).__name__,
            )
        )
        self._channel_status_write = write

    async def _channel_turn_under_deadline(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        fingerprint: str | None,
    ) -> dict[str, Any]:
        """One channel's whole turn under its own deadline.

        ``fingerprint`` is set for a channel waiting on authorization. The
        deadline covers the poll, retirements and the channel's own finishing.
        Past it the turn is cancelled, its cleanup is awaited for a bounded
        time, and the deadline outcome is recorded without awaiting anything
        that can hang. Nothing here awaits another channel.
        """

        started = time.monotonic()
        body = asyncio.ensure_future(
            self._channel_turn_body(
                host, channel, fingerprint=fingerprint, started=started
            )
        )
        try:
            done, _ = await asyncio.wait(
                {body}, timeout=self.CHANNEL_TURN_DEADLINE_SECONDS
            )
        except asyncio.CancelledError:
            body.cancel()
            await asyncio.wait({body}, timeout=self.CHANNEL_TURN_CLEANUP_SECONDS)
            raise
        if body in done:
            return body.result()
        body.cancel()
        await asyncio.wait({body}, timeout=self.CHANNEL_TURN_CLEANUP_SECONDS)
        if not body.done():
            # Retrieve the eventual result so a late failure is not lost.
            body.add_done_callback(
                lambda task: task.cancelled() or task.exception()
            )
            logger.warning(
                "Problem Board relay turn still running after its cancel bound "
                "worker=%s bound_seconds=%.1f",
                channel.worker_name,
                self.CHANNEL_TURN_CLEANUP_SECONDS,
            )
        await self._bounded_drop_session(channel.worker_name)
        elapsed = time.monotonic() - started
        failure = RelayStageError(
            "work_relay_channel_turn_deadline_exceeded",
            f"The channel's turn did not finish within "
            f"{self.CHANNEL_TURN_DEADLINE_SECONDS:.0f}s; only this channel "
            "backs off and reopens.",
            details={
                "worker_name": channel.worker_name,
                "operation": "channel.turn",
                "elapsed_seconds": round(elapsed, 3),
                "deadline_seconds": self.CHANNEL_TURN_DEADLINE_SECONDS,
            },
            retryable=True,
        )
        outcome = self._deadline_outcome(host, channel, fingerprint, failure)
        self._log_slow_turn(channel, failure, elapsed)
        return outcome

    async def _bounded_drop_session(self, worker_name: str) -> None:
        drop = asyncio.ensure_future(self._drop_session(worker_name))
        done, _ = await asyncio.wait(
            {drop}, timeout=self.CHANNEL_TURN_CLEANUP_SECONDS
        )
        if drop in done:
            if not drop.cancelled() and drop.exception() is not None:
                logger.warning(
                    "Problem Board relay session drop after a turn deadline failed "
                    "worker=%s",
                    worker_name,
                    exc_info=drop.exception(),
                )
            return
        # Retrieve the eventual result so a late failure is logged once.
        drop.add_done_callback(
            lambda task: task.cancelled() or task.exception()
        )
        logger.warning(
            "Problem Board relay session drop still running after its bound "
            "worker=%s bound_seconds=%.1f",
            worker_name,
            self.CHANNEL_TURN_CLEANUP_SECONDS,
        )

    def _deadline_outcome(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        fingerprint: str | None,
        failure: RelayStageError,
    ) -> dict[str, Any]:
        """The outcome of a turn cut at its deadline: records only, no awaits."""

        pacing = self._pacing
        outcome = self._empty_turn_outcome()
        code = self._failure_code(failure)
        pacing.observe(failure)
        if fingerprint is not None:
            pacing.record_pending_refusal(
                channel.worker_name,
                fingerprint=fingerprint,
                permanent=False,
                reason=code,
                credential=False,
            )
        self._record_channel_failure(pacing, channel.worker_name, failure)
        try:
            self._record_relay_channel_degraded(host, channel, failure)
        except Exception:  # noqa: BLE001 - the outcome stands without the record
            logger.warning(
                "Problem Board relay degraded record failed worker=%s",
                channel.worker_name,
                exc_info=True,
            )
        logger.warning(
            "Problem Board worker channel failed worker=%s profile=%s "
            "error_type=%s error_code=%s retryable=True message=%s",
            channel.worker_name,
            channel.profile,
            failure_type(failure),
            code,
            failure_message(failure),
        )
        if fingerprint is not None:
            observation = self._authorization_failure_observation(failure)
            try:
                self._record_authorization(host, channel, observation)
            except Exception:  # noqa: BLE001 - the outcome stands without the record
                logger.warning(
                    "Problem Board relay authorization record failed worker=%s",
                    channel.worker_name,
                    exc_info=True,
                )
            outcome["pending_row"] = {
                **channel.to_mapping(),
                "observation": observation,
            }
            return outcome
        outcome["failure"] = failure
        outcome["worker_row"] = {
            "worker_name": channel.worker_name,
            "worker_alias": channel.worker_alias,
            "state": "error",
            "error_type": failure_type(failure),
            "error_code": code,
            "retryable": True,
            "message": failure_message(failure),
            "needed": {},
        }
        return outcome

    def _log_slow_turn(
        self, channel: WorkerChannelConfig, result: object, elapsed: float
    ) -> None:
        if elapsed < self._trace.slow_seconds:
            return
        # W456 criterion 6: the warning names the stage that took longest
        # in this turn (open, reconnect, coordinate drain, attendance poll),
        # not only the channel.
        # The poll stage encloses the heartbeat, controls and outbox; name the one inside that took the time.
        stage, stage_seconds = self._trace.slowest_turn_stage(enclosing=frozenset({"attendance.poll"}))
        logger.warning(
            "Problem Board relay slow channel turn worker=%s outcome=%s "
            "seconds=%.3f threshold_seconds=%.3f stage=%s stage_seconds=%.3f",
            channel.worker_name,
            (
                f"failed:{self._failure_code(result)}"
                if isinstance(result, BaseException)
                else "succeeded"
            ),
            elapsed,
            self._trace.slow_seconds,
            stage or "none",
            stage_seconds,
        )

    async def _channel_turn_body(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        fingerprint: str | None,
        started: float,
    ) -> dict[str, Any]:
        """The turn itself: the poll, retirements, then the channel's finishing."""

        result: object
        try:
            result = await self._poll_channel(host, channel)
        except Exception as exc:  # noqa: BLE001 - a failed poll is this turn's result
            result = exc
        retired = await self._apply_host_retirements(host, [result])
        for row in retired:
            if row["worker_name"] != channel.worker_name:
                await self._cancel_channel_turn(row["worker_name"])
        if any(row["worker_name"] == channel.worker_name for row in retired):
            outcome = self._empty_turn_outcome()
        elif fingerprint is None:
            outcome = await self._finish_active_turn(host, channel, result)
        else:
            outcome = await self._finish_pending_turn(
                host, channel, fingerprint, result
            )
        outcome["retired"] = [*retired, *outcome["retired"]]
        self._log_slow_turn(channel, result, time.monotonic() - started)
        return outcome

    def _start_notify_beside_turn(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        operation: str,
    ) -> dict[str, Any] | None:
        """Start the session wake for a channel without a finished turn; never wait.

        The wake runs as its own task, one per channel at a time, so a wake
        that hangs holds only that channel. Returns the delivery of the wake
        the previous cycle started, when it has finished.
        """

        name = channel.worker_name
        delivery: dict[str, Any] | None = None
        previous = self._beside_notifies.get(name)
        if previous is not None:
            if not previous.done():
                return None
            del self._beside_notifies[name]
            if not previous.cancelled() and previous.exception() is None:
                delivery = previous.result()
        if not self._notify_lock(name).locked():
            self._beside_notifies[name] = asyncio.create_task(
                self._notify_beside_turn(host, channel, operation=operation),
                name=f"problem-board-session-wake-{name}",
            )
        return delivery

    async def _cancel_notify_beside_turn(self, worker_name: str) -> None:
        task = self._beside_notifies.pop(worker_name, None)
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.wait({task}, timeout=self.CHANNEL_TURN_CLEANUP_SECONDS)

    async def _notify_beside_turn(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        *,
        operation: str,
    ) -> dict[str, Any] | None:
        """The local session wake for a channel the cycle did not finish a turn for.

        A turn that is notifying this channel right now holds its notify lock;
        the wake is then that turn's, and this one is skipped.
        """

        lock = self._notify_lock(channel.worker_name)
        if lock.locked():
            return None
        lock_started = time.monotonic()
        try:
            async with lock:
                lock_seconds = time.monotonic() - lock_started
                with self._trace.stage(
                    "session.notify",
                    channel=channel.worker_name,
                    operation=operation,
                ):
                    return await self._notify_available_input(
                        host, channel, lock_wait=("beside_turn", lock_seconds),
                    )
        except Exception:  # noqa: BLE001 - a local wake never blocks the cycle
            logger.warning(
                "Problem Board session wake failed worker=%s", channel.worker_name,
                exc_info=True,
            )
            return None

    def _notify_lock(self, worker_name: str) -> asyncio.Lock:
        lock = self._notify_locks.get(worker_name)
        if lock is None:
            lock = asyncio.Lock()
            self._notify_locks[worker_name] = lock
        return lock

    async def _finish_active_turn(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        result: object,
    ) -> dict[str, Any]:
        """An active channel's own finishing after its poll: wake, pacing, rows."""

        pacing = self._pacing
        outcome = self._empty_turn_outcome()
        if isinstance(result, BaseException):
            pacing.observe(result)
        if (
            isinstance(result, DomainError)
            and result.code == "work_worker_retired"
        ):
            outcome["retired"].append(
                await self._retire_channel(
                    host,
                    channel,
                    reason=str(result.details.get("retirement_reason") or ""),
                )
            )
            return outcome

        lock_started = time.monotonic()
        async with self._trace.timed_lock(
            self._notify_lock(channel.worker_name),
            "session.notify_lock_wait",
            channel=channel.worker_name,
            operation="input.available",
        ):
            lock_seconds = time.monotonic() - lock_started
            # Local mail and the native session wake do not depend on a healthy
            # Data Bus reconciliation. A poisoned outbox or remote operation
            # refusal must not make an already-running coding session deaf.
            try:
                notification_started = time.monotonic()
                with self._trace.stage(
                    "session.notify",
                    channel=channel.worker_name,
                    operation="input.available",
                ):
                    delivery = await self._notify_available_input(
                        host, channel, lock_wait=("normal", lock_seconds),
                    )
            except Exception as exc:  # noqa: BLE001
                failure = staged_failure(
                    exc, operation="session.notify", target=channel.worker_name,
                    elapsed_seconds=time.monotonic() - notification_started,
                    retryable=self._is_retryable(exc),
                )
                logger.warning(
                    "Problem Board session wake failed worker=%s "
                    "error_type=%s error_code=%s message=%s",
                    channel.worker_name,
                    failure_type(failure),
                    self._failure_code(failure),
                    failure_message(failure),
                    exc_info=True,
                )
                delivery = {
                    "adapter": "unknown",
                    "state": "error",
                    "event_kind": "input.available",
                    "delivered": False,
                    "reason": self._failure_code(failure),
                    "message": failure_message(failure),
                    "request": self._failure_evidence(failure),
                }

        if isinstance(result, BaseException):
            observation = self._authorization_failure_observation(result)
            if observation["terminal_channel"]:
                pacing.record_pending_refusal(
                    channel.worker_name,
                    fingerprint=self._profile_fingerprint(host, channel),
                    permanent=True,
                    reason=self._failure_code(result),
                    credential=credential_refused(result),
                    connection_hub_error=connection_hub_failure_code(result),
                )
                identity = WorkerSessionIdentity.create(
                    channel.runtime_kind, channel.runtime_session_id
                )
                set_worker_channel_state(
                    self.config_path,
                    identity=identity,
                    state="pending_authorization",
                    expected_state="active",
                )
                self._record_authorization(host, channel, observation)
                pending_row = {
                    **channel.to_mapping(),
                    "observation": observation,
                }
                if delivery is not None:
                    pending_row["session_delivery"] = delivery
                outcome["pending_row"] = pending_row
                outcome["demoted"] = 1
                return outcome
            retryable = self._is_retryable(result)
            if retryable:
                self._record_relay_channel_degraded(host, channel, result)
            # Every failed channel backs off. The classification only
            # decides the log, the degraded record and the operator hint.
            # The one exception is a relay process that must be replaced:
            # that failure is about this process, not the gateway, and it
            # has to keep surfacing until the supervisor replaces it.
            if self._failure_code(result) != "work_relay_channel_stop_failed":
                self._record_channel_failure(pacing, channel.worker_name, result)
            outcome["failure"] = result
            # An authorization refusal that does not name what it wanted is
            # a dead end for whoever reads it. work_worker_operation_not_granted
            # appeared 1131 times in this log without once saying which
            # operation or which claim, so nobody could act on any of them.
            details = getattr(result, "details", None)
            details = dict(details) if isinstance(details, Mapping) else {}
            request = self._failure_evidence(result)
            wanted = " ".join(
                f"{key}={details[key]}"
                for key in ("operation", "required_grants", "resource", "held_grants")
                if details.get(key) and key not in request
            )
            request_log = "".join(
                f" {key}={json.dumps(value, ensure_ascii=True)}"
                for key, value in request.items()
            )
            logger.warning(
                "Problem Board worker channel failed worker=%s profile=%s "
                "error_type=%s error_code=%s retryable=%s%s%s%s",
                channel.worker_name,
                channel.profile,
                failure_type(result),
                self._failure_code(result),
                retryable,
                request_log,
                f" {wanted}" if wanted else "",
                f" message={failure_message(result)}",
            )
            # The log says what it wanted; the surfaced row did not, and the
            # row is what a person actually sees. Carrying only error_type
            # and retryable is why 1131 refusals produced no action: the
            # reader could tell something failed and never what to grant.
            error_row = {
                "worker_name": channel.worker_name,
                "worker_alias": channel.worker_alias,
                "state": "error",
                "error_type": failure_type(result),
                "error_code": self._failure_code(result),
                "retryable": retryable,
                "message": failure_message(result),
                "needed": {
                    key: details[key]
                    for key in (
                        "operation",
                        "required_grants",
                        "resource",
                        "held_grants",
                    )
                    if details.get(key)
                },
            }
            # A Card whose operation list predates the operation is fixed
            # by one command, and the row names it with this channel's
            # profile (W262, operator 2026-09-23: re-approval, no fallback).
            actionable = actionable_card_refusal(
                self._failure_code(result), details, profile=channel.profile
            )
            if actionable:
                error_row["needed"] = {**error_row["needed"], **actionable}
            if request:
                error_row["request"] = request
            if delivery is not None:
                error_row["session_delivery"] = delivery
            outcome["worker_row"] = error_row
        else:
            row = dict(result)
            pacing.record_success(channel.worker_name)
            await self._record_relay_channel_recovered(host, channel)
            if delivery is not None:
                row["session_delivery"] = delivery
            hint = row.get("next_poll_seconds")
            if isinstance(hint, (int, float)) and hint > 0:
                outcome["next_poll_seconds"] = int(hint)
            outcome["worker_row"] = row
        return outcome

    async def _finish_pending_turn(
        self,
        host: HostRelayConfig,
        channel: WorkerChannelConfig,
        fingerprint: str,
        result: object,
    ) -> dict[str, Any]:
        """A pending channel's own finishing: refusal pacing or activation."""

        pacing = self._pacing
        outcome = self._empty_turn_outcome()
        if isinstance(result, BaseException):
            pacing.observe(result)
            # A runtime that is not there refused nothing: never permanent.
            permanent = not self._is_retryable(result) and not is_runtime_unavailable(result)
            pacing.record_pending_refusal(
                channel.worker_name,
                fingerprint=fingerprint,
                permanent=permanent,
                reason=self._failure_code(result),
                credential=permanent and credential_refused(result),
                connection_hub_error=connection_hub_failure_code(result),
            )
            if not permanent:
                self._record_channel_failure(pacing, channel.worker_name, result)
            if (
                isinstance(result, DomainError)
                and result.code == "work_worker_retired"
            ):
                outcome["retired"].append(
                    await self._retire_channel(
                        host,
                        channel,
                        reason=str(result.details.get("retirement_reason") or ""),
                    )
                )
                return outcome
            observation = self._authorization_failure_observation(result)
            self._record_authorization(host, channel, observation)
            if self._is_retryable(result):
                self._record_relay_channel_degraded(host, channel, result)
            outcome["pending_row"] = {
                **channel.to_mapping(),
                "observation": observation,
            }
            return outcome
        identity = WorkerSessionIdentity.create(
            channel.runtime_kind, channel.runtime_session_id
        )
        try:
            set_worker_channel_state(
                self.config_path,
                identity=identity,
                state="active",
                expected_state="pending_authorization",
            )
        except DomainError:
            await self._drop_session(channel.worker_name)
            raise
        row = dict(result)
        row["authorization_transition"] = "activated"
        pacing.record_success(channel.worker_name)
        await self._record_relay_channel_recovered(host, channel)
        with self._trace.stage(
            "session.notify",
            channel=channel.worker_name,
            operation="control_plane.connected",
        ):
            row["session_delivery"] = await self._notify_session(
                host,
                channel,
                event_kind="control_plane.connected",
            )
        hint = row.get("next_poll_seconds")
        if isinstance(hint, (int, float)) and hint > 0:
            outcome["next_poll_seconds"] = int(hint)
        outcome["worker_row"] = row
        outcome["promoted"] = 1
        return outcome

    async def poll_once(self) -> dict[str, Any]:
        cycle = self._trace.start_cycle()
        outcome = "succeeded"
        try:
            return await self._poll_once_body()
        except BaseException as exc:
            outcome = (
                "cancelled"
                if isinstance(exc, asyncio.CancelledError)
                else f"failed:{self._failure_code(exc)}"
            )
            raise
        finally:
            self._trace.finish_cycle(cycle, outcome=outcome)
            # W461: a due bucket and queued lines go to the writer's own
            # thread; a stuck write is left running, never waited on here.
            try:
                await self._trace.flush_accounting()
            except Exception:  # noqa: BLE001 - accounting never fails the cycle
                logger.warning("Problem Board relay turn accounting flush failed", exc_info=True)

    async def _poll_once_body(self) -> dict[str, Any]:
        if self._late_turn_finished is None:
            self._late_turn_finished = asyncio.Event()
        self._late_turn_finished.clear()
        self._ensure_coordinate_server()
        self._ensure_outbox_server()
        with self._trace.stage("host.load", operation="relay.config"):
            # Off the event loop (W456 criterion 4, dev-main 2026-10-06: this
            # read held the shared loop 4.7 s). Read fresh every cycle.
            host = await self._load_host_config()
        self._ensure_local_state_maintenance(host.field_root)
        self._ensure_loop_lag_sampler()
        self._transcriber.start(self._transcriber_client)
        # W1177 machine-flow merge: also each project the machine is switched on for, with the machine's own Card
        self._residents.reconcile(host, self.config_path, Path(host.field_root).parent / "core-view" / "residents",
                                  attached=self._machine_presence.residents())
        self._machine_presence.tick(host, self.config_path, self._machine_direct_call)
        self._machine_wake_host = host            # W1177 pushed control: the wake reads with the cycle's own config
        self._keep_machine_streams(host)
        # W1177: a profile request (pb relay-profile) is noticed here, one stat a cycle, and runs beside the cycle
        if self._profile_requests is None:
            from .relay_profiler import ProfileRequests

            self._profile_requests = ProfileRequests(Path(self.config_path).parent, log=logger.info)
        self._profile_requests.check()
        with self._trace.stage(
            "channels.retire_local",
            operation="terminal_listener.reconcile",
        ):
            locally_retired = await self._disable_locally_terminal_channels(host)
        if locally_retired:
            host = await self._load_host_config()
        channels = [worker for worker in host.workers if worker.state == "active"]
        pending_channels = [
            worker for worker in host.workers if worker.state == "pending_authorization"
        ]
        active_names = {
            worker.worker_name for worker in (*channels, *pending_channels)
        }
        for worker_name in list(self._channel_turns):
            if worker_name not in active_names:
                await self._cancel_channel_turn(worker_name)
        for worker_name in list(self._beside_notifies):
            if worker_name not in active_names:
                await self._cancel_notify_beside_turn(worker_name)
        for worker_name in list(self._sessions):
            if worker_name not in active_names:
                with self._trace.stage(
                    "channel.close",
                    channel=worker_name,
                    operation="inactive_session.close",
                ):
                    await self._drop_session(worker_name)
        with self._trace.stage(
            "native_queue.reconcile",
            operation="session_queue.preflight",
        ):
            await self._reconcile_queues_before_channels(
                host, [*channels, *pending_channels]
            )
        # Only channels the pacing allows call the gateway this cycle. A
        # deferred active channel still gets its local session wake below.
        pacing = self._pacing
        host_quiet = pacing.host_quiet_seconds() > 0
        cadence_now = time.monotonic()
        due_channels = [
            worker for worker in channels
            if not host_quiet and pacing.channel_due(worker.worker_name)
            and self._channel_next_at.get(worker.worker_name, 0.0) <= cadence_now
        ]
        fingerprints = {
            worker.worker_name: self._profile_fingerprint(host, worker)
            for worker in pending_channels
        }
        due_pending = [
            worker for worker in pending_channels
            if not host_quiet
            and pacing.pending_due(worker.worker_name, fingerprints[worker.worker_name])
        ]
        due_pending_names = {worker.worker_name for worker in due_pending}
        # Each due channel's turn runs as its own task (W456). The cycle waits
        # only a short grace for the turns it starts, never for a turn started
        # earlier, so one slow, hung or failing channel delays only itself. A
        # channel whose turn is still running is not started again; it is
        # reported as running and still gets its local session wake below.
        turns = self._channel_turns
        outcomes: dict[str, dict[str, Any]] = {}
        for worker_name, task in list(turns.items()):
            if task.done():
                del turns[worker_name]
                outcome = self._turn_outcome(worker_name, task)
                if outcome is not None:
                    outcomes[worker_name] = outcome
        started: dict[str, asyncio.Task] = {}
        for worker in due_channels:
            if worker.worker_name not in turns:
                started[worker.worker_name] = self._start_channel_turn(
                    host, worker, fingerprint=None
                )
        for worker in due_pending:
            if worker.worker_name not in turns:
                started[worker.worker_name] = self._start_channel_turn(
                    host, worker, fingerprint=fingerprints[worker.worker_name]
                )
        if started and self.CHANNEL_TURN_CYCLE_GRACE_SECONDS > 0:
            with self._trace.stage(
                "channels.turns",
                operation="channel.turn_grace",
            ):
                await asyncio.wait(
                    set(started.values()),
                    timeout=self.CHANNEL_TURN_CYCLE_GRACE_SECONDS,
                )
        for worker_name, task in started.items():
            if not task.done():
                task.add_done_callback(self._late_turn_done)
                continue
            if turns.get(worker_name) is task:
                del turns[worker_name]
            outcome = self._turn_outcome(worker_name, task)
            if outcome is not None:
                outcomes[worker_name] = outcome
        retired = list(locally_retired)
        retired_names = {row["worker_name"] for row in retired}
        for outcome in outcomes.values():
            for row in outcome["retired"]:
                if row["worker_name"] not in retired_names:
                    retired.append(row)
                    retired_names.add(row["worker_name"])
        workers: list[dict[str, Any]] = []
        failures: list[BaseException] = []
        next_poll_seconds: list[int] = []
        pending: list[dict[str, Any]] = []
        demoted = 0
        promoted = 0
        for worker_name, outcome in outcomes.items():
            if worker_name in retired_names:
                continue
            if outcome["worker_row"] is not None:
                workers.append(outcome["worker_row"])
            if outcome["pending_row"] is not None:
                pending.append(outcome["pending_row"])
            if outcome["failure"] is not None:
                failures.append(outcome["failure"])
            if outcome["next_poll_seconds"]:
                next_poll_seconds.append(int(outcome["next_poll_seconds"]))
            if outcome["failure"] is None and outcome["next_poll_seconds"]:
                self._channel_next_at[worker_name] = time.monotonic() + int(outcome["next_poll_seconds"])
            else:
                self._channel_next_at.pop(worker_name, None)   # a failure: the pacing's backoff decides
            demoted += int(outcome["demoted"])
            promoted += int(outcome["promoted"])
        # the cycle wakes for the soonest channel's own time, whether or not that channel turned this cycle
        active_names = {channel.worker_name for channel in channels}
        for name in [n for n in self._channel_next_at if n not in active_names]:
            self._channel_next_at.pop(name, None)
        cadence_now = time.monotonic()
        for name, due_at in self._channel_next_at.items():
            if name not in outcomes and due_at > cadence_now:
                next_poll_seconds.append(max(1, math.ceil(due_at - cadence_now)))
        running_names = set(turns)
        unreported_channels = [
            channel
            for channel in channels
            if channel.worker_name not in outcomes
            and channel.worker_name not in retired_names
        ]
        for channel in unreported_channels:
            running = channel.worker_name in running_names
            delivery = self._start_notify_beside_turn(
                host,
                channel,
                operation=(
                    "input.available.running_channel"
                    if running
                    else "input.available.deferred_channel"
                ),
            )
            deferred_row = {
                "worker_name": channel.worker_name,
                "worker_alias": channel.worker_alias,
                "state": "running" if running else "deferred",
                "reason": (
                    "turn_in_progress"
                    if running
                    else "host_rate_limited"
                    if host_quiet
                    else "not_due"
                    if self._channel_next_at.get(channel.worker_name, 0.0) > time.monotonic()
                    else "backing_off"
                ),
            }
            if delivery is not None:
                deferred_row["session_delivery"] = delivery
            workers.append(deferred_row)
        for channel in pending_channels:
            name = channel.worker_name
            if name in outcomes or name in retired_names:
                continue
            if name in running_names:
                pending.append({**channel.to_mapping(), "running": True})
            elif name not in due_pending_names:
                pending.append({**channel.to_mapping(), "deferred": True})
        if (
            failures
            and len(failures) == len(channels)
            and not pending_channels
        ):
            first = failures[0]
            if all(self._is_retryable(error) for error in failures):
                raise HostRelayRetryableError(
                    "work_relay_transport_unavailable",
                    f"Every worker channel failed this cycle: {first}",
                ) from first
            raise first
        active_channel_names = {item.worker_name for item in channels}
        retired_active_count = sum(
            1 for row in retired if row["worker_name"] in active_channel_names
        )
        result: dict[str, Any] = {
            "host_id": host.host_id,
            "relay_id": host.relay_id,
            "configured_workers": len(host.workers),
            "active_workers": max(
                0,
                len(channels) - demoted + promoted - retired_active_count,
            ),
            "pending_authorization": pending,
            "retired_workers": retired,
            "workers": workers,
            "pacing": pacing.snapshot(),
        }
        hint = self._cycle_next_poll(next_poll_seconds, failures, pacing)
        if hint is not None:
            result["next_poll_seconds"] = hint
        return result

__all__ = [
    "CONFIG_SCHEMA",
    "ChannelConnector",
    "ProblemBoardHostRelayAdapter",
    "ProblemBoardRelaySupervisor",
    "RelayConfig",
    "channel_lifecycle_labels",
]



def host_settings_report_retry_seconds() -> tuple[float, ...]:
    """In-process attempts to report a machine settings outcome; one still unreported resumes on the next start."""

    return HOST_SETTINGS_REPORT_RETRY_SECONDS


HOST_SETTINGS_REPORT_RETRY_SECONDS: tuple[float, ...] = (0.0, 5.0, 30.0)
