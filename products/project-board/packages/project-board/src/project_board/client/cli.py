from __future__ import annotations

from dataclasses import replace
import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path, PurePosixPath
from typing import Any, AsyncIterator, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from ..contract.errors import DomainError, permanent_credential_refusal
from ..contract.operator_mail_contract import ROLE_RECIPIENTS
from ..contract.operation_outcomes import require_successful_operation_envelope
from ..contract.plan_nodes import plan_node_identity_ref
from ..contract.reference_artifacts import (
    REFERENCE_MAPPING_ARTIFACT_SCHEMA,
    decode_reference_mapping_document,
    encode_reference_mapping_document,
)
from ..contract.refs import normalize_reference_mapping, parse_ref
from .agent_session import resolve_agent_session
from .authorization import (
    CARD_CONFIRM_ACTION,
    PROFILE_METADATA_ABSENT,
    authorization_command,
    authorize_worker_profile,
    inspect_profile_metadata,
)
from .host_config import (
    agent_workspace,
    default_working_directory,
    is_inside,
    HOST_CONFIG_SCHEMA,
    HostRelayConfig,
    enroll_worker_channel,
    default_pointer_path,
    host_config_selection,
    initialize_host_config,
    known_profiles,
    profile_config_path,
    PROFILE_ENV,
    resolve_host_config_path,
    selection_arguments,
    update_host_config,
    WorkerChannelConfig,
)
from .diagnostics import host_relay_diagnostics
from .journals import (
    JournalWorkspace,
    MachineHere,
    RepositoryMap,
    parse_source_repositories,
    worker_journal_root,
)
from .journal_operations import JournalIndexWorkflow
from .plan_authority import require_plan_item
from .prose_arguments import (
    OPERATOR_RECIPIENTS,
    guard_inline_payload_prose,
    guard_inline_prose,
    refuse_unreadable_board_text,
    refuse_unreadable_operator_prose,
    refuse_unresolved_payload_slots,
    refuse_unresolved_slots,
)
from .commands import load_json
from .relay_pacing import channel_pending_refusal, channel_reconnect_state, host_relay_hold
from .relay_channel_status import channel_status, local_work_scanner_status
from .coordinate_contract import coordinate_contract, require_coordinate_shape
from .coordinate_recovery import (
    RECEIPT_READ_OPERATION,
    CoordinateRecovery,
    error_outcome,
    lookup_remote_receipt,
    mutation_idempotency_key,
    recovery_identity,
)
from .coordinate_queue import (
    DEFAULT_COORDINATE_TIMEOUT_SECONDS,
    CoordinateQueue,
)
from .io import atomic_write_json, content_hash, new_id, read_json, utc_now
from .mail_attachments import worker_message_with_attachments
from .outbox_outcomes import (
    DEFAULT_OUTBOX_WAIT_SECONDS as DEFAULT_REPORT_WAIT_SECONDS,
    await_outbox_outcome as _await_outbox_outcome,
    submit_assignment_report,
)
from .quarantine import list_quarantine, read_quarantine, settle_quarantine
from ..contract.worker_identity import WorkerSessionIdentity
from .card_refusal import with_actionable_refusal
from .stop_guard import stop_guard_decision
from .worker_watch import worker_watch_events
from .runtime_model import runtime_model_from_claude_statusline
from .github_key import (
    CARD_BEARER_HEADER,
    STAMP_ACCOUNT_KEY,
    STAMP_PROJECT_KEY,
    verified_login,
    GitHubKeyRefused,
    classify_failure,
    repository_name,
    GitHubToken,
    card_repositories,
    credential_answer,
    credential_repository,
    find_gh,
    gh_forwarded_args,
    gh_repository,
    helper_command,
    issue_token,
    issue_url,
    parse_credential_request,
)
from .github_refusal import owner_name, refusal_lines
from .project_connect import Connector, Machine, connect_repositories, next_step
from .runtime_launch import capture as capture_runtime_launch, capture_session_binding
from .project_files import changed_files, files_context, files_fingerprint, missing_files
from .knowledge_location import knowledge_context, parse_location, require_known_host
from .workspace_report import build_workspace_report, commit_identity, report_signature
from .limit_state import (
    limit_state_from_claude_statusline,
    limit_state_from_claude_stop_failure,
    limit_state_line,
)
from .claude_profile import capture_binding as capture_claude_profile
from .claude_profile import qualify_profile_limit_state
from .render import (
    FORMATS,
    FORMAT_BRIEF,
    render_envelope,
    render_text,
    select_format,
    worker_flags_from_argv,
)
from .relay_faults import (
    DEFAULT_RELAY_FAULT_TTL_SECONDS,
    INJECTABLE_RELAY_FAULT_CODES,
    clear_relay_fault,
    inject_relay_fault,
    pending_relay_faults,
)
from .session import (
    listen_worker_input,
    probe_worker_input,
    pull_worker_input,
)
from .store import SharedFieldStore
from .commands import execute


def _tcp_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "callback port must be an integer between 1 and 65535"
        ) from exc
    if not 1 <= port <= 65_535:
        raise argparse.ArgumentTypeError(
            "callback port must be between 1 and 65535"
        )
    return port


def _field(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--field", required=True, help="Root of the worker-shared project field.")


def _project(parser: argparse.ArgumentParser) -> None:
    _field(parser)
    parser.add_argument("--project-id", required=True)


def _actor(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--actor", required=True)


def _worker(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--worker", required=True)


def _journal_workspace(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--journal-workspace",
        required=True,
        help="LOCAL user-wide journal aggregate; links and index here are rebuildable.",
    )
    parser.add_argument(
        "--source-repo",
        action="append",
        required=True,
        help="Private LOCAL repository map NAME=/absolute/checkout/path; repeat as needed.",
    )
    parser.add_argument(
        "--source-repo-url",
        action="append",
        default=[],
        help="ALIAS=https://... remote URL for a mapped repository alias; the board links repo:ALIAS refs to it.",
    )


def _agent_identity(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--runtime-kind",
        choices=("codex", "claude-code"),
        help="Detected for Codex; Claude Code supplies claude-code explicitly.",
    )
    parser.add_argument(
        "--runtime-session-id",
        "--session-id",
        dest="runtime_session_id",
        help="Native resumable session id; Codex detects CODEX_SESSION_ID.",
    )


def _relay_profile_command(args: argparse.Namespace, *, wait: Any = None) -> dict[str, Any]:
    """W1177: write the profile request beside the host config and wait for the running relay's result."""

    import json as _json
    import time as _time

    from . import relay_profiler

    folder = resolve_host_config_path(args.config, profile=getattr(args, "kdcube_profile", None)).parent
    seconds = max(1.0, min(float(args.seconds), relay_profiler.MAX_SECONDS))
    request = folder / relay_profiler.REQUEST_FILENAME
    request.write_text(_json.dumps({"seconds": seconds, "requested_at": utc_now()}), encoding="utf-8")
    requested = request.stat().st_mtime
    result_path = folder / relay_profiler.RESULT_FILENAME
    deadline = _time.monotonic() + seconds + 120.0   # the relay notices it at its next cycle
    sleep = wait or _time.sleep
    while _time.monotonic() < deadline:
        try:
            result = _json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = {}
        if result.get("requested_mtime") == requested:
            return {"state": "done", "path": str(result_path), "busy_samples": result.get("busy_samples"),
                    "thread_samples": result.get("thread_samples"), "rounds": result.get("rounds"),
                    "elapsed_seconds": result.get("elapsed_seconds"), "self": result.get("self", [])[:20],
                    "cumulative": result.get("cumulative", [])[:20]}
        sleep(2.0)
    raise DomainError("work_relay_profile_timeout",
                      "The relay didn't answer the profile request; check that it runs (pb relay-service status).",
                      status=504)


def _host_config(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        help="Host relay config; defaults to this user's selected Project Board target.",
    )
    # W909: the KDCube profile, the target id `pb setup --target-id` named. Not a
    # Card authorization profile (`pb worker authorize <profile> --device`).
    parser.add_argument(
        "--profile",
        dest="kdcube_profile",
        help=(
            "KDCube profile: the setup target id of the deployment to use (env PB_PROFILE). "
            "Not a Card authorization profile. --config wins over it."
        ),
    )


def _project_board_version() -> str:
    try:
        return metadata.version("project-board")
    except metadata.PackageNotFoundError:
        return "source"


_GIVEN = "_pb_options_given"
_RUN_UTILITY_OPTIONS = ("--code", "--secrets", "--clone", "--project-ref")


class _StoreOnce(argparse._StoreAction):
    """W974: a single-valued option given twice with different values is refused, never silently the last one."""

    def __call__(self, parser, namespace, values, option_string=None):  # type: ignore[no-untyped-def]
        given = namespace.__dict__.setdefault(_GIVEN, {})
        if self.dest in given and given[self.dest] != values:
            hint = " To address several recipients, send one message to each." if self.dest == "recipient" else ""
            raise argparse.ArgumentError(
                self,
                f"given more than once with different values ({given[self.dest]!r}, then {values!r}); "
                f"it takes one value, and none is dropped silently.{hint}",
            )
        given[self.dest] = values
        super().__call__(parser, namespace, values, option_string)


class _Parser(argparse.ArgumentParser):
    """Every parser and subparser stores single-valued options with `_StoreOnce` (W974)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.register("action", None, _StoreOnce)
        self.register("action", "store", _StoreOnce)

    def parse_known_args(self, args=None, namespace=None):  # type: ignore[no-untyped-def,override]
        parsed, extras = super().parse_known_args(args, namespace)
        parsed.__dict__.pop(_GIVEN, None)
        return parsed, extras


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="problem-board", description="Operate a Project Board shared field.")
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {_project_board_version()}",
    )
    parser.add_argument(
        "--format",
        choices=FORMATS,
        default=None,
        help=(
            "Output form for any command, accepted anywhere on the command line: "
            "json (default, the full envelope) or brief (readable delivery and "
            "receipt ledgers plus bounded summaries for read-heavy commands; "
            "displayed refs stay whole and errors go to stdout). PB_FORMAT sets "
            "the default."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # W1198: listed for help only; the entry point hands `pb agents` to the project-board-client program before this parser runs.
    sub.add_parser(
        "agents",
        help=(
            "This machine's agents per project, whether each runs, and how to reach its console. "
            "Works with the board down."
        ),
    )

    status = sub.add_parser(
        "status",
        help=(
            "Show which first-run step this machine and session are at, and the "
            "next one. Read-only, and works before anything is configured."
        ),
    )
    _host_config(status)
    status.add_argument(
        "--runtime-kind",
        choices=("codex", "claude-code"),
        default="",
        help="This agent session's runtime, to include its own enrollment and projects.",
    )
    status.add_argument(
        "--runtime-session-id",
        "--session-id",
        dest="runtime_session_id",
        default="",
        help="This agent session's native resumable id.",
    )

    connect = sub.add_parser(
        "connect",
        help="Join a project from the board's copy line: this agent session, or this machine for PM Center.",
    )
    connect.add_argument(
        "endpoint",
        help="The board address in the copy line, or the address you open the board with (this machine joins "
             "the board), or - to read the whole line from standard input (not shown).",
    )
    connect.add_argument("join_id", nargs="?", default="",
                         help="The join id in the copy line (none with -). Without one, this machine joins the board "
                              "itself: approve it on your own device with the link and code shown.")

    connect.add_argument("--no-service", action="store_true",
                         help="Enroll this machine without a user service and print the foreground relay command.")

    machines = sub.add_parser(
        "machines", help="What this machine serves on the board.")
    machines.add_argument("--config", default="", help="This machine's host config, when it has more than one board.")
    machine = sub.add_parser("machine", help="This machine on the board: its projects.")
    machine_sub = machine.add_subparsers(dest="machine_command", required=True)
    machine_projects = machine_sub.add_parser(
        "projects", help="List the projects this machine serves, or ask to serve one (the owner confirms on the board).")
    machine_projects.add_argument("--attach", default="", metavar="PROJECT_REF",
                                  help="Ask to serve this project; prints the board link the owner opens to confirm.")
    machine_projects.add_argument("--config", default="",
                                  help="This machine's host config, when it has more than one board.")
    # W1177 sign-in: run by the login steps in a board-started agent's own session, after the runtime's login.
    machine_check = machine_sub.add_parser(
        "account-check", help="Whether this machine's sign-in for an account is that very account (exit 0) or not.")
    machine_check.add_argument("kind", choices=("claude-code", "codex"))
    machine_check.add_argument("email")

    setup = sub.add_parser(
        "setup", help="Create one machine-scoped Project Board relay and local field."
    )
    setup.add_argument("--target-id", required=True)
    setup.add_argument("--endpoint", required=True)
    setup.add_argument(
        "--tenant", default="",
        help="Optional: read from the endpoint; when given it must agree.",
    )
    setup.add_argument(
        "--platform-project", default="",
        help="Optional: read from the endpoint; when given it must agree.",
    )
    setup.add_argument("--host-id", default="")
    setup.add_argument("--host-label", default="Local machine")
    setup.add_argument(
        "--allow-root",
        action="append",
        required=True,
        help="Filesystem root coding sessions may use; repeat for each approved root.",
    )
    setup.add_argument(
        "--source-repo",
        action="append",
        default=[],
        help="Portable repository alias NAME=/absolute/checkout; repeat as needed.",
    )
    setup.add_argument(
        "--source-repo-url",
        action="append",
        default=[],
        help="ALIAS=https://... remote URL for a mapped repository alias; the board links repo:ALIAS refs to it.",
    )
    setup.add_argument(
        "--no-verify-endpoint",
        action="store_true",
        help="Write the configuration without first checking that the endpoint answers as the board's MCP (offline setup).",
    )
    setup.add_argument("--config")
    setup.add_argument(
        "--make-default",
        action="store_true",
        help=(
            "Also make this KDCube profile the machine default. Without it, an existing "
            "default stays, so sessions that run pb without a profile do not move."
        ),
    )
    setup.add_argument("--state-root")
    setup.add_argument("--connection-hub-state-root")
    setup.add_argument(
        "--idle-reconcile-ceiling",
        "--idle-poll-interval",
        dest="idle_poll_interval",
        type=int,
        default=120,
        help=(
            "Longest a relay cycle may be delayed while a worker attends no "
            "project. A ceiling on waiting, not a polling schedule."
        ),
    )

    host = sub.add_parser(
        "host", help="Inspect or revise this machine's non-secret relay configuration."
    )
    host_commands = host.add_subparsers(dest="host_command", required=True)
    command = host_commands.add_parser("inspect", help="Show the selected host configuration.")
    _host_config(command)
    command = host_commands.add_parser(
        "probe-worker",
        help="Prove one worker's inbox, wake, receive, and settlement path.",
    )
    _host_config(command)
    command.add_argument("--worker", required=True)
    command.add_argument("--timeout-seconds", type=float, default=180.0)
    command.add_argument("--poll-seconds", type=float, default=0.5)
    command = host_commands.add_parser(
        "configure", help="Apply a reviewed local-root or receiver-policy revision."
    )
    _host_config(command)
    command.add_argument(
        "--endpoint",
        default="",
        help=(
            "Replace the governed Project Board service endpoint; rotates every "
            "resource-scoped worker profile and requires authorization again."
        ),
    )
    command.add_argument(
        "--connection-hub-state-root",
        help=(
            "Select the one host-scoped Connection Hub profile metadata store; "
            "credentials remain in native custody."
        ),
    )
    command.add_argument("--host-label", default="")
    command.add_argument("--add-allow-root", action="append", default=[])
    command.add_argument("--set-source-repo", action="append", default=[])
    command.add_argument(
        "--set-source-repo-url",
        action="append",
        default=[],
        help="ALIAS=https://... remote URL the board links for repo:ALIAS refs.",
    )
    command.add_argument(
        "--allow-control-kind",
        action="append",
        help="Set the kinds this host accepts; replaces the whole list. To accept one more, use --add-control-kind.",
    )
    command.add_argument(
        "--add-control-kind",
        action="append",
        default=[],
        help="Accept one more control kind, keeping the rest.",
    )
    command.add_argument(
        "--remove-control-kind",
        action="append",
        default=[],
        help="Stop accepting one control kind, keeping the rest.",
    )
    peers = command.add_mutually_exclusive_group()
    peers.add_argument("--allow-peer-worker", action="append")
    peers.add_argument("--deny-all-peers", action="store_true")
    command.add_argument(
        "--remove-disabled-channels",
        action="store_true",
        help=(
            "Remove the relay channel rows of detached or retired sessions "
            "(state disabled). Active and pending channels are kept."
        ),
    )
    command.add_argument("--max-control-bytes", type=int)
    command.add_argument(
        "--allow-session-resume-view",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Allow an owner to request an expiring host-generated resume command.",
    )
    command.add_argument(
        "--reconcile-ceiling",
        "--poll-interval",
        dest="poll_interval",
        type=int,
        help=(
            "Longest the relay may go without a reconciliation cycle when no "
            "push arrives. A ceiling on waiting, not a polling schedule."
        ),
    )
    command.add_argument(
        "--idle-reconcile-ceiling",
        "--idle-poll-interval",
        dest="idle_poll_interval",
        type=int,
        help=(
            "Longest a relay cycle may be delayed while a worker attends no "
            "project."
        ),
    )
    command.add_argument(
        "--create-missing-journal-home",
        action=argparse.BooleanOptionalAction,
        default=None,
    )
    command.add_argument(
        "--transcribe",
        choices=("on", "off"),
        default=None,
        help=(
            "Whether this machine transcribes its person's voice recordings (on by default). While on, the relay "
            "downloads the speech model (large-v3-turbo, about 1.6 GB) once, in the background, on its first "
            "connect, then publishes the transcriber capability. Switch it off first on a machine short of disk."
        ),
    )
    command.add_argument(
        "--agent-line",
        nargs=2,
        metavar=("RUNTIME", "LINE"),
        default=None,
        help=(
            "Stores a start line for RUNTIME (claude-code or codex) on this machine. Run on the board no longer "
            "uses it: it starts the lines Set up on a machine prints, in a folder named after the agent. An empty "
            "LINE clears it."
        ),
    )
    command.add_argument(
        "--workspace-sweep-auto-apply",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Let the automatic workspace sweep (session start, idle, review decision) remove "
            "finished, clean, fully pushed trees on this host. Off by default: it only reports "
            "what it would remove. The operator's decision per host."
        ),
    )
    command.add_argument(
        "--workspace-sweep-protect",
        action="append",
        default=None,
        help="An absolute path the workspace sweep never removes (repeat for several; replaces the list).",
    )
    command.add_argument(
        "--backup-root",
        default=None,
        help=(
            "Absolute LOCAL folder, outside every Git tree, holding runtime-window database "
            "backups: one private folder per project with its manifest (pb worker backup). "
            "An empty value clears it. The operator's choice per host."
        ),
    )
    timing = command.add_mutually_exclusive_group()
    timing.add_argument("--message-timing-until", help="Opt in to bounded UUID timing until this UTC ISO timestamp, at most 15 minutes away; activation requires a coordinated diagnostic window.")
    timing.add_argument("--message-timing-off", action="store_true", help="Disable bounded UUID timing (the default).")
    command.add_argument(
        "--agent-workspace-root",
        default=None,
        help=(
            "Absolute LOCAL folder (~ allowed) inside an approved work root, holding one "
            "workspace per agent (<root>/<alias>). An empty value clears it; unset, the "
            "alphabetically first approved work root is used, so set it explicitly."
        ),
    )

    resident = host_commands.add_parser(
        "resident",
        help="This machine's resident: serves a project's PM Center reads with no agent session.",
    )
    resident_commands = resident.add_subparsers(dest="resident_command", required=True)
    command = resident_commands.add_parser(
        "authorize",
        help="Take this machine's resident Card for one project; a project admin approves it on their own device.",
    )
    _host_config(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--device", action="store_true")
    command.add_argument("--no-open", action="store_true")
    command.add_argument("--callback-port", type=int)
    command.add_argument("--wait-seconds", type=float, default=600.0)
    command.add_argument("--replace-card", action="store_true")
    command = resident_commands.add_parser("list", help="The projects this machine serves and their state.")
    _host_config(command)
    command = resident_commands.add_parser(
        "forget", help="Stop serving one project here (the Card itself is revoked in Connection Hub)."
    )
    _host_config(command)
    command.add_argument("--project-ref", required=True)
    command = resident_commands.add_parser(
        "results-home",
        help="The folder this machine keeps a project's Lab results in, and the run-live argument for a Run here.",
    )
    _host_config(command)
    command.add_argument("--project-ref", required=True)

    relay_fault = host_commands.add_parser(
        "relay-fault",
        help="Exercise one retryable worker-channel failure during a coordinated live test.",
    )
    relay_fault_commands = relay_fault.add_subparsers(
        dest="relay_fault_command", required=True
    )
    command = relay_fault_commands.add_parser(
        "inject",
        help="Arm one expiring, one-shot failure for an active worker channel.",
        description=(
            "Arm one expiring, one-shot failure for an active worker channel. The default "
            "mode, channel-open, fires the next time the relay polls the worker's channel, "
            "before that poll can dispatch work, and it can drop a session that was already "
            "open: it proves channel failure and recovery, never a reply lost after the board "
            "committed a change. The lose-reply mode does that instead: the next keyed "
            "mutation reaches the board, its reply is discarded, and the relay must settle it "
            "by the board's receipt."
        ),
    )
    _host_config(command)
    command.add_argument("--worker", required=True)
    command.add_argument(
        "--code",
        required=True,
        choices=sorted(INJECTABLE_RELAY_FAULT_CODES),
    )
    command.add_argument(
        "--ttl-seconds",
        type=int,
        default=DEFAULT_RELAY_FAULT_TTL_SECONDS,
    )
    command.add_argument(
        "--mode",
        choices=("channel-open", "lose-reply"),
        default="channel-open",
        help=(
            "channel-open (default): fail the channel's next poll, before anything is sent. "
            "lose-reply: let the next keyed mutation reach the board, then discard its reply "
            "and every late copy, so the relay must settle it by operation.receipt.get "
            "(needs --code data_bus_outcome_unknown)."
        ),
    )
    command.add_argument(
        "--confirm-live-interruption",
        action="store_true",
        help="Confirm that the named worker channel may be interrupted once.",
    )
    command = relay_fault_commands.add_parser(
        "status",
        help="Show unconsumed host-local relay faults.",
    )
    _host_config(command)
    command.add_argument("--worker", default="")
    command = relay_fault_commands.add_parser(
        "clear",
        help="Disarm one fault before the relay consumes it.",
    )
    _host_config(command)
    command.add_argument("--worker", required=True)

    # W1250: a team's own command, from the project's command list (pb worker commands), run through run-utility.
    command = sub.add_parser(
        "do",
        help=(
            "Run one of the project's own commands (pb worker commands lists them): its utility's pinned code, with the "
            "project secrets a project admin approved for it, masked in its output. Example: "
            "`pb do tasks.estimate --item <key> -- --since 2026-12-01`."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("name", help="The command's name, as pb worker commands shows it.")
    command.add_argument("--item", default="", help="The plan item it is for: PB_ITEM_KEY, and one note on the item.")
    command.add_argument("--clone", default="", help="The clone of the code's repository; default this folder.")
    command.add_argument("--project-ref", default="", help="The project, when this agent attends several.")
    command.add_argument("--wait-seconds", type=float, default=None,
                         help="How long to wait for each of the serving machine's answers (default 30).")
    command.add_argument("command_args", nargs=argparse.REMAINDER,
                         help="After --: the command's own arguments; pb do's options may also follow the name.")

    worker = sub.add_parser(
        "worker", help="Operate the coding-agent session invoking this command."
    )
    worker_commands = worker.add_subparsers(dest="worker_command", required=True)

    coordinate = sub.add_parser(
        "coordinate",
        help="Call one Project Board operation with this session's own card.",
        description=(
            "Invoke a canonical Project Board operation against the governed "
            "endpoint using the card this session already holds. The operation "
            "ids are the ones the catalog publishes, so there is no second "
            "namespace to learn: worker.retire is worker.retire on every surface. "
            "pb coordinate <operation> --contract prints the operation's object, "
            "payload fields and a copyable command, and each call is checked "
            "against that shape before it is sent."
        ),
    )
    coordinate.add_argument(
        "action",
        help="Canonical operation id, for example worker.retire or project.register.",
    )
    coordinate.add_argument(
        "--object-ref",
        default="",
        help="The object the operation acts on, when it takes one.",
    )
    coordinate.add_argument("--payload-json", default="", help="Inline JSON object payload.")
    coordinate.add_argument("--payload-file", default="", help="File holding a JSON object payload, or - for stdin.")
    coordinate.add_argument(
        "--contract",
        action="store_true",
        help=(
            "Print the operation's object, payload fields and a copyable command "
            "from the operation catalog, and send nothing."
        ),
    )
    coordinate.add_argument(
        "--route",
        choices=("relay", "direct"),
        default="relay",
        help=(
            "Use this worker's persistent relay channel by default; direct keeps "
            "the credential-bearing in-process path for an unrestricted terminal."
        ),
    )
    coordinate.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_COORDINATE_TIMEOUT_SECONDS,
        help="Maximum time to wait for the worker relay response (1..600 seconds).",
    )
    coordinate.add_argument(
        "--project-ref",
        dest="card_project_ref",
        default="",
        help=(
            "The project the call is for, when the object is one of its records: "
            "the call then carries that project's own Card if this agent has one."
        ),
    )
    _agent_identity(coordinate)
    _host_config(coordinate)

    plan = sub.add_parser(
        "plan",
        help="Migrate, compare, or sync the canonical project plan.",
    )
    plan_commands = plan.add_subparsers(dest="plan_command", required=True)
    command = plan_commands.add_parser(
        "migrate",
        help="Normalize plan storage while preserving minted canonical node URIs.",
    )
    _host_config(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument(
        "--migration-id",
        default="",
        help="Stable retry ID; required with --restore-ref.",
    )
    command.add_argument(
        "--restore-ref",
        action="append",
        default=[],
        metavar="CURRENT=ESTABLISHED",
        help=(
            "Restore a title-reminted canonical URI while retaining its creation "
            "timestamp and key; repeat for each node."
        ),
    )
    command.add_argument(
        "--expected-project-revision",
        type=int,
        help="Required project revision fence when --restore-ref is used.",
    )
    command.add_argument(
        "--confirm-cutover",
        action="store_true",
        help="Confirm that plan writes are paused and the PostgreSQL publisher is ready.",
    )
    command = plan_commands.add_parser(
        "cutover-local",
        help="Preview or commit the guarded local-plan recovery into PostgreSQL.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    cutover_mode = command.add_mutually_exclusive_group()
    cutover_mode.add_argument(
        "--preview",
        action="store_true",
        help="Show every URI rewrite and recovered assignment outcome without writing.",
    )
    cutover_mode.add_argument(
        "--confirm-cutover",
        action="store_true",
        help="Commit the exact operator-reviewed preview into PostgreSQL.",
    )
    command.add_argument(
        "--expected-cutover-hash",
        default="",
        help="Exact cutover_content_hash returned by --preview.",
    )
    command.add_argument(
        "--reviewed-preview",
        default="",
        metavar="FILE",
        help="JSON output from the exact --preview invocation the operator reviewed.",
    )
    command.add_argument(
        "--expected-plan-revision",
        type=int,
        help="Current PostgreSQL plan revision that the recovered plan may replace.",
    )
    command.add_argument(
        "--idempotency-key",
        default="",
        help="Stable retry key; reuse it unchanged after an uncertain response.",
    )

    references = sub.add_parser(
        "references",
        help="Preview or apply one project-wide durable-reference migration.",
    )
    reference_commands = references.add_subparsers(
        dest="references_command",
        required=True,
    )
    command = reference_commands.add_parser(
        "preview",
        help="Show affected PostgreSQL rows and exact local and tracked-journal rewrites without writing.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command = reference_commands.add_parser(
        "migrate",
        help="Apply one reviewed preview across PostgreSQL, the local field, and Git.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument(
        "--reviewed-preview",
        required=True,
        metavar="FILE",
        help="JSON output from the exact references preview invocation reviewed by the operator.",
    )
    command.add_argument(
        "--expected-preview-hash",
        required=True,
        help="The preview_hash printed by the reviewed preview.",
    )
    command.add_argument(
        "--idempotency-key",
        required=True,
        help="Stable retry key; reuse it unchanged after an interrupted migration.",
    )
    for name, help_text in (
        ("drift", "Compare the Git export with the complete PostgreSQL plan index."),
        ("sync", "Write and commit the complete PostgreSQL plan index to Git."),
    ):
        command = plan_commands.add_parser(name, help=help_text)
        _host_config(command)
        _agent_identity(command)
        command.add_argument("--project-ref", required=True)
        if name == "sync":
            command.add_argument(
                "--author",
                default="",
                help="Optional Git author in 'Name <email>' form.",
            )
    command = plan_commands.add_parser(
        "import",
        help="Validate a Git plan package and atomically write it to PostgreSQL.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True, help="The PostgreSQL target project.")
    command.add_argument(
        "--from",
        dest="source",
        default="",
        help="Journal home whose plan export (plan/index.json; data/plan/<tree path> for a PM Center journals node) is read; defaults to this project's bound journal home.",
    )
    command.add_argument(
        "--rebind-project",
        action="store_true",
        help="Allow an export from another project to be imported into --project-ref.",
    )
    command.add_argument(
        "--expected-plan-revision",
        required=True,
        type=int,
        help="Current PostgreSQL plan revision that this import may replace.",
    )
    command.add_argument(
        "--idempotency-key",
        required=True,
        help="Stable retry key; reuse it unchanged after an uncertain response.",
    )

    procedure = sub.add_parser(
        "procedure",
        help="Inspect, install, or verify the Project Board worker skill package.",
    )
    procedure_commands = procedure.add_subparsers(
        dest="procedure_command", required=True
    )
    command = procedure_commands.add_parser(
        "show", help="Show the canonical package and installed version state."
    )
    command.add_argument(
        "--target",
        action="append",
        choices=("codex", "claude-code"),
        default=[],
    )
    command.add_argument("--home", help="Testing or alternate user home.")
    command.add_argument("--codex-home", help="The Codex account home to install or check, instead of ~/.codex.")
    command.add_argument(
        "--claude-config-dir",
        action="append",
        help=(
            "A Claude profile folder to cover; repeat for several. Without it: ~/.claude and this "
            "session's CLAUDE_CONFIG_DIR. Any other folder is covered only when named."
        ),
    )
    command = procedure_commands.add_parser(
        "verify", help="Verify every file in an installed procedure package."
    )
    command.add_argument(
        "--target",
        action="append",
        choices=("codex", "claude-code"),
        default=[],
    )
    command.add_argument("--home", help="Testing or alternate user home.")
    command.add_argument("--codex-home", help="The Codex account home to install or check, instead of ~/.codex.")
    command.add_argument(
        "--claude-config-dir",
        action="append",
        help=(
            "A Claude profile folder to cover; repeat for several. Without it: ~/.claude and this "
            "session's CLAUDE_CONFIG_DIR. Any other folder is covered only when named."
        ),
    )
    command.add_argument(
        "--detail", action="store_true",
        help="Brief output lists the package manifest and every changed file, not only the verdict.",
    )
    command = procedure_commands.add_parser(
        "install", help="Install the complete package as a local coding-agent skill."
    )
    command.add_argument(
        "--target",
        action="append",
        choices=("codex", "claude-code"),
        required=True,
    )
    command.add_argument("--home", help="Testing or alternate user home.")
    command.add_argument("--codex-home", help="The Codex account home to install or check, instead of ~/.codex.")
    command.add_argument(
        "--claude-config-dir",
        action="append",
        help=(
            "A Claude profile folder to cover; repeat for several. Without it: ~/.claude and this "
            "session's CLAUDE_CONFIG_DIR. Any other folder is covered only when named."
        ),
    )
    command.add_argument("--force", action="store_true")
    command.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Install a package older than the installed revision on purpose.",
    )

    command = worker_commands.add_parser(
        "whoami", help="Show this runtime's stable Project Board identity."
    )
    _agent_identity(command)

    command = worker_commands.add_parser(
        "list",
        help=(
            "List this host's workers with local relay diagnostics; host-local only, "
            "not team availability (see worker context)."
        ),
    )
    _host_config(command)

    wake_recover_help = (
        "Recover one Codex session whose wake was taken twice without a "
        "receive while mail waits: name the worker and its "
        "outstanding wake from pb worker list. One recovery per wake; only "
        "the worker's own receive resolves it."
    )
    command = worker_commands.add_parser(
        "wake-recover", help=wake_recover_help, description=wake_recover_help
    )
    _host_config(command)
    command.add_argument("--worker", required=True, help="The stranded session's stable worker name.")
    command.add_argument("--wake-id", required=True, help="Its outstanding wake, as pb worker list shows it.")
    command.add_argument("--requested-by", default="", help="Who asks, for the record (defaults to this host).")

    command = worker_commands.add_parser(
        "listen", help="Enroll this exact session and begin its inbox lifecycle."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--alias", default="")
    command.add_argument("--capability", action="append", default=[])
    command.add_argument("--check-interval", type=int, default=30)

    command = worker_commands.add_parser(
        "authorize",
        help="Authorize one enrolled worker profile from the user's interactive terminal.",
    )
    _host_config(command)
    command.add_argument("profile")
    command.add_argument("--wait-seconds", type=float, default=600.0)
    command.add_argument("--no-open", action="store_true")
    command.add_argument(
        "--device",
        action="store_true",
        help="Authorize in a browser on another device without a callback listener.",
    )
    command.add_argument(
        "--callback-port",
        type=_tcp_port,
        help="Fixed loopback callback port, including for an SSH-forwarded browser.",
    )
    command.add_argument(
        "--replace-card",
        action="store_true",
        help="Revoke the recorded Card and authorize a new one.",
    )
    command.add_argument(
        "--coordinator",
        action="store_true",
        help=(
            "Request the descriptor's coordinator profile for a first or "
            "replacement Card."
        ),
    )
    command.add_argument(
        "--project-ref",
        default="",
        help=(
            "Authorize this session's own Card for a further project: the "
            "owner consents to a new Card that acts in that project only. The first "
            "project uses the agent's own Card."
        ),
    )
    command.add_argument(
        "--forget",
        action="store_true",
        help=(
            "With --project-ref: forget the profile of a project this agent left, "
            "so it can take another. No consent is asked; the Card itself ends on the board."
        ),
    )

    command = worker_commands.add_parser(
        "forget-card",
        help=(
            "Forget a lost Card's local record after a password store reset: revoked in Connection Hub, "
            "or, for an agent that attends a project, ended by the project when the agent moves to its new Card. "
            "Without --access-id it only reads and names the access_id."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument(
        "profile",
        nargs="?",
        default="",
        help="The agent's Card profile, from a host terminal; in the agent's own session it is found.",
    )
    command.add_argument(
        "--access-id",
        default="",
        help="The access_id you revoked in Connection Hub; the exact one this machine recorded.",
    )

    command = worker_commands.add_parser(
        "receive", help="Receive and lease this worker's available direct and project mail."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--limit", type=int, default=5)
    command.add_argument("--lease-seconds", type=int, default=1800)
    command.add_argument("--message-ref", default="", help="Lease one exact addressed mail message if pending.")
    command.add_argument("--correlation-id", default="", help="Select a thread with --sender stable worker name.")
    command.add_argument("--sender", default="", help="Stable sender worker name; required with --correlation-id.")
    command.add_argument("--project-ref", default="", help="Optional attended project constraint for a selection.")
    command.add_argument("--work-ref", default="", help="Optional canonical work-item constraint for a selection.")
    command.add_argument(
        "--wake-id",
        default="",
        help="Acknowledge the exact automatic Codex wake that requested this receive.",
    )
    command.add_argument(
        "--backlog",
        action="store_true",
        help="Lease the mail a backlog mark set aside, oldest first (operator mail still comes first).",
    )

    command = worker_commands.add_parser(
        "backlog-mark",
        help=(
            "Set this worker's pending mail aside as backlog: the ordinary receive and native "
            "wakes then deliver current mail. Nothing is settled; every receive counts the backlog."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--reason", default="", help="Why the backlog is set aside (required to set a mark).")
    command.add_argument("--clear", action="store_true", help="End the mark: its mail is ordinary pending mail again.")

    command = worker_commands.add_parser(
        "quarantine", help="Inspect or resolve this worker's held mail."
    )
    _host_config(command)
    _agent_identity(command)
    quarantine_commands = command.add_subparsers(dest="quarantine_command", required=True)
    command = quarantine_commands.add_parser("list", help="Page held messages and reasons.")
    command.add_argument("--cursor", default="")
    command.add_argument("--limit", type=int, default=20)
    for action in ("read", "release", "discard"):
        command = quarantine_commands.add_parser(action, help=f"{action.title()} one held message.")
        command.add_argument("--project-ref", default="")
        command.add_argument("--message-ref", required=True)
        if action in {"release", "discard"}:
            command.add_argument("--expected-quarantined-at", required=True)
        if action == "discard":
            command.add_argument("--reason", required=True)

    command = worker_commands.add_parser(
        "inbox",
        help="Page pending headers, or inspect one exact message without leasing it.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--limit", type=int, default=_INBOX_DEFAULT)
    command.add_argument("--kind", action="append", default=[])
    command.add_argument("--sender", default="")
    command.add_argument("--since", default="", help="Only mail created at or after this UTC time.")
    command.add_argument("--cursor", default="")
    command.add_argument("--message-ref", default="", help="Inspection only: read one addressed message without a lease.")

    command = worker_commands.add_parser("return-confirm", help="Explicitly checkpoint a current coordinator return-reconciliation decision after recording item dispositions.")
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--episode-id", required=True)
    command.add_argument("--decision-message-ref", required=True)

    command = worker_commands.add_parser(
        "inbox-retire",
        help="Plan, and with --apply settle, superseded board notices in this worker's own mail.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--apply", action="store_true", help="Settle the reviewed selection.")
    command.add_argument("--digest", default="", help="The reviewed dry run's selection digest (with --apply).")
    command.add_argument("--approval-ref", default="", help="The ref of the approval to retire it (with --apply).")

    command = worker_commands.add_parser(
        "wake-ack",
        help="Acknowledge a native wake without receiving mail (for a session held by a window).",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--wake-id", required=True)

    command = worker_commands.add_parser(
        "leases",
        help="Page the active mail leases held by this exact worker session.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--cursor", default="")
    command.add_argument("--limit", type=int, default=20)

    command = worker_commands.add_parser(
        "lease-read",
        help="Re-read one active mail lease held by this exact worker session.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument(
        "--project-ref",
        default="",
        help="The project ref from worker leases; omit for direct mail.",
    )
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)

    command = worker_commands.add_parser(
        "attachment-read",
        help="Resolve one attached file from a lease held by this exact worker session.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument(
        "--project-ref",
        default="",
        help="The project ref from the attachment read command; omit for direct mail.",
    )
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    command.add_argument("--file-ref", required=True)

    # W1067 (b): an experiment's requests to ops agents as board mail, and their replies written back.
    command = worker_commands.add_parser(
        "experiment-relay",
        help=(
            "Mail an experiment run's open PROVISION, EXTEND and RELEASE requests to their ops agents, or, with "
            "--message-ref and --lease-id, write one leased READY/FAILED/EXTENDED/RELEASED/KEPT reply back to the run."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True, help="The project whose team the ops agents attend.")
    command.add_argument("--root", required=True, help="The experiment run's artifact root (experiment --root).")
    command.add_argument("--message-ref", default="", help="A leased reply from an ops agent to write back.")
    command.add_argument("--lease-id", default="", help="That reply's lease id.")

    command = worker_commands.add_parser(
        "experiment-reply",
        help=(
            "As an experiment host's ops agent, answer one leased PROVISION, EXTEND or RELEASE request with a "
            "checked reply: kind, receipt or reason, and no secrets."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True, help="The project the request came in.")
    command.add_argument("--message-ref", required=True, help="The leased request.")
    command.add_argument("--lease-id", required=True, help="Its lease id.")
    command.add_argument(
        "--reply-file", required=True,
        help="A JSON object: {kind: ready, receipt}, {kind: failed|kept, reason} or {kind: extended|released}.",
    )

    # W918: the services this worker's Card allows, through Connection Hub.
    service_project_help = (
        "The project whose Card the call carries; a multi-project agent outside that project's folder "
        "must name it."
    )
    command = worker_commands.add_parser(
        "services", help="List the services this worker's Card allows now."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="", help=service_project_help)
    command = worker_commands.add_parser(
        "service-describe", help="Describe one service: its arguments and schema."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="", help=service_project_help)
    command.add_argument("name")
    command = worker_commands.add_parser(
        "service-call", help="Call one service the Card allows; consent is the owner's."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="", help=service_project_help)
    command.add_argument("name")
    command.add_argument("--args-file", default="", help="JSON object of arguments.")
    command.add_argument("--args-json", default="", help="JSON object of arguments.")
    command.add_argument(
        "--invocation-id", default="",
        help="Repeat the same id after consent; a new id is made when omitted.",
    )
    command.add_argument(
        "--output", default="",
        help="Write the result (bounded at 64 KiB) to this owner-only file instead of printing it.",
    )
    command.add_argument("--replace", action="store_true", help="Overwrite an existing --output file.")

    command = worker_commands.add_parser(
        "item-attach", help="Attach a local file to one current work item."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--item-key", required=True)
    command.add_argument("--file", required=True)

    command = worker_commands.add_parser(
        "project-import",
        help="Import a project export archive into an empty project you or your grantor own.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--file", required=True, help="The .tar.gz export archive.")
    command.add_argument("--client-key", default="", help="Retry key; the same key resumes the same upload and import.")
    command.add_argument("--wait", action="store_true", help="Wait until the import has finished.")

    command = worker_commands.add_parser(
        "item-read",
        help="Read one work item's text fields whole: no notes, history or download links.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--item-key", required=True)
    command.add_argument(
        "--field", action="append", choices=_ITEM_READ_FIELDS, default=[],
        help="Read only this field (repeatable); every text field by default.",
    )

    command = worker_commands.add_parser(
        "note-read",
        help="Read one work-item note whole by its ref: no item body, attachments or links.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--item-key", required=True)
    command.add_argument("--note-ref", required=True)

    command = worker_commands.add_parser(
        "item-attachment-list",
        help="List one page of a work item's files: name and file ref, never a link.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--item-key", required=True)
    command.add_argument("--offset", type=int, default=0)
    command.add_argument("--limit", type=int, default=_ATTACHMENT_LIST_DEFAULT)

    command = worker_commands.add_parser(
        "item-attachment-read", help="Download one file listed on a work item."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--item-key", required=True)
    command.add_argument("--file-ref", required=True)
    command.add_argument("--output", required=True)

    # W1282: a project mail's files belong to the project, readable by any member whoever the mail went to.
    command = worker_commands.add_parser(
        "mail-attachment-list",
        help="List the files of one project mail by its message ref, whoever it was sent to: name and file ref, never a link.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--message-ref", required=True)

    command = worker_commands.add_parser(
        "mail-attachment-read",
        help="Download one file of a project mail by its message ref, whoever it was sent to.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--message-ref", required=True)
    command.add_argument("--file-ref", required=True)
    command.add_argument("--output", required=True)

    command = worker_commands.add_parser(
        "renew",
        help="Extend one active mail lease held by this exact worker session.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument(
        "--project-ref",
        default="",
        help="The project ref from worker leases; omit for direct mail.",
    )
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    command.add_argument("--lease-seconds", type=int, default=1800)
    command.add_argument("--note", default="")

    command = worker_commands.add_parser(
        "watch", help="Emit notification-only inbox availability without leasing mail."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--check-interval", type=int, default=30)
    command.add_argument("--coalesce-seconds", type=float, default=1.0)
    command.add_argument(
        "--once", action="store_true", help="Probe once instead of staying attached."
    )

    command = worker_commands.add_parser(
        "detach", help="Mark this user-started session as no longer listening."
    )
    _host_config(command)
    _agent_identity(command)

    command = worker_commands.add_parser(
        "busy-until",
        help=(
            "State until when (UTC) this worker expects to finish what it is on, "
            "in one line, so the board can show it and mark it overdue. Set it "
            "after planning, set it again with the reason when it slips, clear "
            "it with --clear when the work is done."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument(
        "until",
        nargs="?",
        default="",
        help="ISO-8601 UTC instant, for example 2026-09-23T21:30Z.",
    )
    command.add_argument("--note", default="", help="One line naming the work, required with a time.")
    command.add_argument("--clear", action="store_true", help="Clear the estimate: the work is done.")
    command.add_argument(
        "--project-ref",
        default="",
        help="State the estimate for one project this agent attends; without it, the agent-level estimate.",
    )

    command = worker_commands.add_parser(
        "info",
        help=(
            "Publish one line about this agent that everyone on its projects "
            "must know, for example that the operator told it not to be used "
            "actively. It shows first on every card of the agent and in the "
            "team of pb worker context. `show` prints the current line, "
            "`write \"<line>\"` replaces it, `clear` removes it when it no "
            "longer holds."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument(
        "action", nargs="?", default=None, metavar="{show,write,clear}",
        help="show (the default) prints the line, write replaces it, clear removes it from every card.",
    )
    command.add_argument("text", nargs="?", default=None, help="With write: the line, at most 200 characters.")

    command = worker_commands.add_parser(
        "workspace-report",
        help=(
            "Tell the board what your project workspace holds: for each "
            "repository on the project card, whether <workspace>/<alias> is a "
            "checkout of the listed URL that answers (verified), or unreachable "
            "and why. Run it after setting the workspace up and after any "
            "re-clone; the relay carries it on the next heartbeat."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="", help="The project, when this agent attends several.")
    command.add_argument(
        "--no-verify",
        action="store_true",
        help="Do not ask each remote (git ls-remote); a matching checkout is reported as cloned.",
    )
    command.add_argument("--timeout-seconds", type=float, default=15.0, help="Per git call (default 15).")
    command.add_argument(
        "--set-identity",
        action="store_true",
        help=(
            "First set each clone's repository-local user.name and user.email to this agent's "
            "alias and the project's commit email; worktrees inherit them."
        ),
    )

    command = worker_commands.add_parser(
        "connect-project",
        help=(
            "Set up this machine for the project you attend: for each "
            "repository on the project card, clone what this machine reaches, or fetch it and "
            "fast-forward a clone on its default branch (a clone on another branch is never switched), make this machine's deploy key for a GitHub repository it does not "
            "reach yet and print the grant the person adds on GitHub, then set the "
            "commit identity and report the workspace. Run it again once the keys are added."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="", help="The project, when this agent attends several.")
    command.add_argument(
        "--ssh-dir",
        default="",
        help="Where this Linux user's deploy keys and SSH config are (default ~/.ssh).",
    )
    command.add_argument("--timeout-seconds", type=float, default=15.0, help="Per git status check (default 15).")
    command.add_argument(
        "--transfer-timeout-seconds",
        type=float,
        default=1800.0,
        help="Per git clone or fetch, which moves the repository (default 1800).",
    )

    command = worker_commands.add_parser(
        "git-credential",
        help=(
            "git's credential helper for github.com: answers with your owner's "
            "GitHub key for a repository on the project card, and stores nothing. "
            "connect-project names it in each clone's config; you do not run it by hand."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("action", nargs="?", default="get", choices=("get", "store", "erase"))
    command.add_argument("--project-ref", default="", help="The project, when this agent attends several.")

    command = worker_commands.add_parser(
        "gh",
        help=(
            "Run gh with your owner's GitHub key for this one command, e.g. "
            "`pb worker gh -- pr create --fill`. The repository is -R/--repo, else this "
            "clone's origin, and must be on the project card."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="", help="The project, when this agent attends several.")
    command.add_argument("gh_args", nargs=argparse.REMAINDER, help="gh's own arguments, after --.")

    command = worker_commands.add_parser(
        "run-utility",
        help="Run a project script or a recorded Go utility.",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Run a project utility with approved secrets. The utility receives the\n"
            "values through its environment, and pb masks them in its output.\n"
            "If the first run requests approval, run it again after approval.\n"
            "Runner options can go before or after the utility ID, before --.\n"
            "For a recorded Go utility, give its ID followed by -- and its arguments."
        ),
        epilog=(
            "Script example:\n"
            "  `pb worker run-utility --code repo:<owner>/<repo>/<path> --secrets API_TOKEN "
            "knowledge:record-utility:<path> -- zsh tool.zsh <args>`"
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("utility_id", help="The utility record's id, knowledge:record-utility:<path>.")
    command.add_argument("--code", help="The script's recorded code reference; omit to run a recorded Go utility.")
    command.add_argument("--secrets", help="For scripts, the secret names declared by the record, comma-separated.")
    command.add_argument("--clone", default="", help="The clone of the code's repository; default this folder.")
    command.add_argument("--project-ref", default="", help="The project, when this agent attends several.")
    command.add_argument("command_args", nargs=argparse.REMAINDER,
                         help="After --: a Go utility's arguments, or the script command and its arguments.")

    command = worker_commands.add_parser(
        "push",
        help=(
            "git push with your owner's GitHub key or not at all: when the key is unavailable or "
            "refused, the push fails and names the key's answer; it is never retried through this "
            "machine's deploy key. Before pushing to a repository with a PM Center package, it refuses a push "
            "whose touched project's index is older than its changes, with the index-update to run; on a "
            "machine without PM Center's program (the pm-center wheel, or knowledge on PATH) that check is skipped "
            "and logged, and the repository's own check stays the guard. "
            "Example: `pb worker push -- origin HEAD:refs/heads/my-branch`."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="", help="The project, when this agent attends several.")
    command.add_argument(
        "--owner-key-only",
        action="store_true",
        help=(
            "Kept for old scripts; every push now checks this: the named remote pushes over HTTPS "
            "with the owner's key only, never SSH or a deploy key."
        ),
    )
    command.add_argument("git_args", nargs=argparse.REMAINDER, help="git push's own arguments, after --.")

    command = worker_commands.add_parser(
        "limit-state",
        help=(
            "Record what the coding-agent runtime itself says about its usage "
            "limit. Claude Code runs this as its statusLine command and as "
            "its StopFailure hook for rate_limit: the JSON arrives on stdin, the "
            "state is recorded for the relay, and one status line is printed."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument(
        "--source",
        default="statusline",
        choices=("statusline", "stop-failure"),
        help="Which Claude Code surface is calling: the status line (default) or the StopFailure hook.",
    )
    command.add_argument(
        "--payload-file",
        default="-",
        help="The JSON Claude Code passed, a file or - for stdin (default).",
    )

    command = worker_commands.add_parser(
        "claude-profile",
        help=(
            "The Claude account profile of each Claude session on this host: status, "
            "bind a session to its account email, migrate its files into that profile, roll back."
        ),
    )
    profile_commands = command.add_subparsers(dest="claude_profile_command", required=True)
    profile_command = profile_commands.add_parser("status", help="Every Claude session here, its profile and its verified account.")
    _host_config(profile_command)
    profile_command = profile_commands.add_parser("bind", help="Confirm one session's profile by its Claude account email.")
    _host_config(profile_command)
    profile_command.add_argument("--runtime-session-id", "--session-id", dest="runtime_session_id", required=True)
    profile_command.add_argument("--email", required=True, help="The Claude account email; the folder is ~/.claude-accounts/<email>.")
    profile_command.add_argument("--confirm", action="store_true", help="The operator confirms this account for this session.")
    profile_command = profile_commands.add_parser(
        "migrate", help="Dry run, or --apply: copy the session's own files into its profile and verify them."
    )
    _host_config(profile_command)
    profile_command.add_argument("--runtime-session-id", "--session-id", dest="runtime_session_id", required=True)
    profile_command.add_argument("--source", help="The folder the session ran in (default ~/.claude).")
    profile_command.add_argument("--apply", action="store_true", help="Copy; without it nothing is written.")
    profile_command.add_argument(
        "--session-stopped",
        action="store_true",
        help="The operator confirms the session has exited; --apply refuses without it.",
    )
    profile_command.add_argument(
        "--with-login",
        action="store_true",
        help=(
            "Keep this machine's login of the same account in the profile (copied locally, never shown); "
            "refused for another account or where the login is not a file."
        ),
    )
    profile_command.add_argument(
        "--with-memory",
        action="store_true",
        help="Also copy the project folder's memory, once the operator confirmed it is this agent's.",
    )
    profile_command = profile_commands.add_parser("rollback", help="Remove what one migrate created, if none of it changed.")
    _host_config(profile_command)
    profile_command.add_argument("--runtime-session-id", "--session-id", dest="runtime_session_id", required=True)
    profile_command = profile_commands.add_parser(
        "unattended",
        help="A person's choice for one profile: --on gives it the unattended settings even though a person works in it; "
             "--off keeps them out of it. pb procedure install applies the choice.",
    )
    profile_command.add_argument("--config-dir", required=True, help="The Claude profile folder.")
    switch = profile_command.add_mutually_exclusive_group(required=True)
    switch.add_argument("--on", dest="unattended", action="store_true")
    switch.add_argument("--off", dest="unattended", action="store_false")

    command = worker_commands.add_parser(
        "stop-guard",
        help=(
            "Claude Code's Stop hook: when an attending worker's turn ends with "
            "no pb worker watch running, block the stop once with the commands that "
            "re-arm it. Reads the hook JSON on stdin; never blocks anything else."
        ),
    )
    _host_config(command)

    command = worker_commands.add_parser(
        "workspace",
        help=(
            "Declare where on this host you edit one repository for one assignment, so the "
            "relay can publish the tracked files you have in flight. Local only. "
            "--list shows the declarations, --clear forgets them."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--assignment-ref", default="", help="The assignment (work:assignment:...) the worktree serves.")
    command.add_argument("--repository", default="", help="The repository ref the assignment binds, for example repo:app-ecosystem/products.")
    command.add_argument("--path", default="", help="The worktree directory on this host. With --list: only that tree's declarations.")
    command.add_argument("--clear", action="store_true", help="Forget the declaration(s) for --assignment-ref (and --repository when given).")
    command.add_argument("--list", action="store_true", help="Show this session's declared worktrees: counts and the newest in brief, every record in JSON.")
    # W423: every tree is registered against its job and swept when the job ends.
    command.add_argument("--kind", default="implementation", choices=["implementation", "review"], help="What the tree serves; a review tree names the reviewed item's work ref as --assignment-ref.")
    command.add_argument("--item", default="", help="The item key the tree serves, for the sweep report. With --list: only that item's declarations.")
    command.add_argument("--end", action="store_true", help="Record that the job of --path (or of --assignment-ref) ended, so the sweep may remove it.")
    command.add_argument("--reason", default="", help="With --end: why the job ended (change request closed, released, ...).")
    command.add_argument("--sweep", action="store_true", help="List every tree in this agent's workspace with its state and what --apply would remove.")
    command.add_argument("--apply", action="store_true", help="With --sweep: remove what the last dry run listed as removable and still is; never with force.")
    command.add_argument("--measure", action="store_true", help="With --sweep: also measure each scratch run's size, which reads every file of every run.")
    command.add_argument("--detail", action="store_true", help="With --sweep: one brief line per tree, run and loose entry, not only the verdict and what would be removed. With --list: one brief line per declaration.")
    command.add_argument("--pin", default="", metavar="CONSUMER", help="With --path: a review or release that still needs this tree; the sweep keeps it.")
    command.add_argument("--unpin", default="", metavar="CONSUMER", help="With --path: that consumer no longer needs this tree.")
    command.add_argument("--generated", default="", metavar="RELATIVE_PATH", help="With --path and --generated-by: an ignored path in this tree that a command makes again; the sweep may let it go.")
    command.add_argument("--generated-by", dest="workspace_generated_by", default="", metavar="COMMAND", help="With --generated: the command that makes that path again.")

    command = worker_commands.add_parser(
        "scratch",
        help=(
            "Work files that are not git trees, in one run folder per item: "
            "scratch/<item>/<run>/ with an owner, a purpose and a hash per file. "
            "The sweep removes a run only after its owner closed it and its content is published."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    scratch_modes = command.add_mutually_exclusive_group(required=True)
    scratch_modes.add_argument("--new", action="store_true", help="Make a run folder for --item with --purpose; prints its path.")
    scratch_modes.add_argument("--record", action="store_true", help="Record --file (with --published or --generated-by), --consumer or --consumer-done in --run.")
    scratch_modes.add_argument("--close", action="store_true", help="The job of --run is over: --reason, and --findings where its findings are published.")
    scratch_modes.add_argument("--list", action="store_true", help="Every run and loose root entry, with what the sweep would do.")
    command.add_argument("--item", default="", help="With --new: the item key the run serves. With --list: only that item's runs.")
    command.add_argument("--purpose", default="", help="With --new: why the run exists.")
    command.add_argument("--run", default="", help="The run folder (path, or <item>/<run> under scratch/). With --list: that run, printed whole.")
    command.add_argument("--file", default="", help="With --record: a file in the run, relative to it.")
    command.add_argument("--published", default="", metavar="REF", help="With --record --file: where its content now lives, repo:<alias>/<path>@<commit>.")
    command.add_argument("--generated-by", default="", metavar="COMMAND", help="With --record --file: the command that makes it again.")
    command.add_argument("--consumer", default="", help="With --record: a review, PR or release that still needs this run.")
    command.add_argument("--consumer-done", default="", help="With --record: that consumer no longer needs it.")
    command.add_argument("--reason", default="", help="With --close: why the job is over.")
    command.add_argument("--findings", default="", metavar="REF", help="With --close: where the run's findings are published, repo:<alias>/<path>@<commit>.")
    command.add_argument("--detail", action="store_true", help="With --list: one brief line per run and loose entry, not only the newest.")

    command = worker_commands.add_parser(
        "backup",
        help=(
            "Runtime-window database backups in this host's managed folder for one project: "
            "--new names where to write the next one, --record verifies it and adds it to the "
            "manifest, --prune keeps only the newest after the ALL CLEAR. Without a mode, lists them."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True, help="The project whose backups these are.")
    command.add_argument("--new", action="store_true", help="Print the path to write the next backup of --dump-format to (creates the private folder).")
    command.add_argument("--record", default="", metavar="FILE", help="Verify a backup written into the folder and add it to the manifest.")
    command.add_argument("--dump-format", dest="backup_format", default="plain-sql-gzip", choices=["plain-sql-gzip", "pg-custom"], help="plain-sql-gzip (pg_dump | gzip) or pg-custom (pg_dump -Fc). Not --format, which every pb command reads as its output form.")
    command.add_argument("--label", default="", help="With --record: what the backup precedes (the window and its source head).")
    command.add_argument("--pg-restore", default="pg_restore", help="With --record of a pg-custom backup: the pg_restore command; the archive is read on stdin (for example \"docker exec -i <container> pg_restore\").")
    command.add_argument("--prune", action="store_true", help="Keep only the newest backup, which must have passed verification; report only unless --apply.")
    command.add_argument("--all-clear", default="", help="With --prune: the evidence that the window's ALL CLEAR was verified (its receipt or message).")
    command.add_argument("--apply", action="store_true", help="With --prune: delete the older backups the manifest lists.")
    command.add_argument("--for-item", dest="for_item", default="", metavar="WN", help="With --new or --record: the window's item, which the board shows assigned to you and Working; the coordinator's delegate takes the backup with it. --prune stays the coordinator's.")

    command = worker_commands.add_parser(
        "idle",
        help=(
            "Report that this session has run out of work, naming why. Silence "
            "already means unreachable, so this is said rather than inferred."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument(
        "--reason",
        required=True,
        choices=("finished", "blocked", "nothing_assigned"),
    )
    command.add_argument(
        "--summary",
        default="",
        help="What you were doing and where it got to, so the thread can be picked up.",
    )
    command.add_argument(
        "--work-ref",
        default="",
        help="The item this session last worked on.",
    )

    command = worker_commands.add_parser(
        "inspect", help="Inspect this session's local enrollment and presence."
    )
    _host_config(command)
    _agent_identity(command)

    command = worker_commands.add_parser(
        "knowledge-projects",
        help=(
            "List the projects this agent attends with their knowledge package's state on this machine: "
            "which ones a viewer here can serve (state present), and where."
        ),
    )
    _host_config(command)
    _agent_identity(command)

    command = worker_commands.add_parser(
        "knowledge",
        help=(
            "Search and read PM Center through the project's serving machine: search <words> [--node N], "
            "read <id>, browse [<folder>], journal [<words>] [--node N], journal-read <path>; and write a journal "
            "entry: journal-write --node N --title T --file F, or journal-write --path P --version V --edits E."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("action", choices=["search", "read", "browse", "journal", "journal-read", "journal-write"])
    command.add_argument("terms", nargs="*", help="The words to search for, or the id, folder or journal path.")
    command.add_argument("--node", default="", help="Only this product-tree node and below (search, journal).")
    command.add_argument("--entity", choices=["item", "test"], default="item",
                         help="read: an item (the default: pages, skills, terms, records) or a test.")
    command.add_argument("--limit", type=int, default=20, help="At most this many hits (1 to 20).")
    command.add_argument("--project-ref", default="")
    command.add_argument("--wait-seconds", type=float, default=None,
                         help="How long to wait for the serving machine's answer (default 30; 300 for journal-write, "
                              "which may fetch, index and push).")
    command.add_argument("--title", default="", help="journal-write, a new entry: its title.")
    command.add_argument("--file", default="", help="journal-write, a new entry: the Markdown file with its text.")
    command.add_argument("--summary", default="", help="journal-write, a new entry: one line on what it records.")
    command.add_argument("--feature", default="", help="journal-write, a new entry: the feature whose running entry for the "
                                                        "month it starts, a short slug (e.g. agent-terminal); one entry per "
                                                        "feature a month, edited after that.")
    command.add_argument("--keywords", default="", help="journal-write, a new entry: comma-separated keywords.")
    command.add_argument("--see-also", action="append", default=[], help="journal-write, a new entry: a reference "
                                                                        "(item, mail, repo:...); repeat for more.")
    command.add_argument("--root", default="", help="journal-write: the journal's path when the project has several.")
    command.add_argument("--path", default="", help="journal-write, an edit: the entry's path, from journal.")
    command.add_argument("--version", default="", help="journal-write, an edit: the version journal-read printed.")
    command.add_argument("--edits", default="", help="journal-write, an edit: a JSON file, a list of {old, new}.")

    command = worker_commands.add_parser(
        "commands",
        help=(
            "List the project's own commands: its utility records with a command block, read through the "
            "serving machine. Each runs as `pb do <name>`; a name pb can't run as listed is shown refused, with why."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="")
    command.add_argument("--wait-seconds", type=float, default=None,
                         help="How long to wait for each of the serving machine's answers (default 30).")

    command = worker_commands.add_parser(
        "waits",
        help=(
            "List your own requests that wait on a person in the project: a utility's secrets approval, "
            "each with its state, reminders and answer. An answer also comes to you as a message; nothing waits here."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="")

    command = worker_commands.add_parser(
        "context",
        help=(
            "The project's team across hosts (--routing: roles and one row per teammate; "
            "--member W: one teammate's holds, usage and info), plus this project's local "
            "source and journal paths."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument(
        "--member",
        default="",
        help=(
            "Show one teammate in full, by stable worker name or alias. "
            "Without it every teammate has one compact scheduling row."
        ),
    )
    command.add_argument(
        "--routing",
        action="store_true",
        help=(
            "The routing view: coordinator, roles and one row per teammate, without "
            "the workspace, journal and project-file coordinates a start or resume reads."
        ),
    )

    command = worker_commands.add_parser(
        "diagnose",
        help=(
            "What happened to a teammate and the one thing to do: the board's own diagnosis of it in this "
            "project (one sentence, at most one action), the same one its card shows."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("member", help="The teammate, by stable worker name or alias.")
    command.add_argument("--project-ref", required=True)

    command = worker_commands.add_parser(
        "send", help="Send mail as this session-bound worker."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument(
        "--project-ref",
        default="",
        help="The project the message belongs to. Mail that names a plan item (--work-ref) always carries it; only direct operator mail that names no item leaves it out.",
    )
    command.add_argument(
        "--recipient",
        required=True,
        help="A project teammate, operator for this worker's owner, or a role address for whoever holds that role now: coordinator, or knowledge-keeper where the project declares it (needs --project-ref).",
    )
    command.add_argument("--kind", required=True)
    command.add_argument("--subject", required=True)
    body = command.add_mutually_exclusive_group()
    body.add_argument("--body")
    body.add_argument("--body-file")
    command.add_argument("--payload-file")
    command.add_argument("--work-ref", default="")
    command.add_argument("--correlation-id", default="")
    command.add_argument("--reply-to", default="")
    command.add_argument("--attach", action="append", default=[], help="File to send through the board to any mailbox (repeatable). Executable binaries are refused; scripts and text are allowed.")
    command.add_argument("--idempotency-key", required=True)
    command.add_argument("--route", choices=("auto", "local", "remote"), default="auto")

    command = worker_commands.add_parser("forward", help="Forward one leased message with all its attachments and original-message provenance; does not settle it.")
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="")
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    command.add_argument("--recipient", required=True)
    command.add_argument("--kind", default="", help="Optional destination mail kind; otherwise preserves the original kind. Use an operator mail kind when forwarding a request to the operator.")
    command.add_argument("--idempotency-key", required=True)

    command = worker_commands.add_parser(
        "deliveries",
        help="Page this worker's durable outbound mail delivery outcomes.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", default="")
    command.add_argument(
        "--state",
        action="append",
        choices=("pending", "leased", "sent", "ignored", "refused"),
        default=[],
    )
    command.add_argument("--cursor", default="")
    command.add_argument("--limit", type=int, default=20)

    command = worker_commands.add_parser(
        "outbox-status",
        help="Read one worker-owned outbox result by exact id, including plan validation.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--outbox-id", required=True)

    command = worker_commands.add_parser(
        "replay-delivery",
        help="Replay one retained refused mail payload to a stable recipient.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--outbox-id", required=True)
    command.add_argument("--recipient", required=True)
    command.add_argument(
        "--kind",
        default="",
        help="Correct the retained mail kind without changing the original record.",
    )

    command = worker_commands.add_parser(
        "settle", help="Acknowledge, refuse or mark obsolete one leased message."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument(
        "--project-ref",
        default="",
        help="The project ref returned with the message; omit for direct mail.",
    )
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    command.add_argument("--outcome", choices=("acknowledged", "refused", "obsolete"), required=True)
    command.add_argument("--summary", default="")

    command = worker_commands.add_parser(
        "report", help="Report work with the assignment's exact ownership version."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--assignment-ref", required=True)
    command.add_argument("--ownership-version", required=True, type=int)
    command.add_argument(
        "--state", choices=("working", "blocked", "completed", "refused"), required=True
    )
    summary_source = command.add_mutually_exclusive_group(required=True)
    summary_source.add_argument("--summary", help="One line. Longer text goes through --summary-file.")
    summary_source.add_argument("--summary-file", help="UTF-8 summary file, or - for stdin.")
    command.add_argument("--result-ref", default="")
    command.add_argument("--source-event-ref", required=True)
    command.add_argument("--review-look-at", help="How to check a completed result.")
    command.add_argument("--review-could-not-verify", help="Remaining gaps, or None explicitly.")
    command.add_argument(
        "--reviewer",
        help=(
            "Who reviews a completed result: an agent's stable worker name, or operator. "
            "Without it the acting coordinator reviews and routes it."
        ),
    )
    command.add_argument(
        "--merged",
        help="Merge commit or commits, comma-separated. Required, with --deploy or --nothing-to-deploy, for --reviewer operator.",
    )
    deploy_evidence = command.add_mutually_exclusive_group()
    deploy_evidence.add_argument("--deploy", help='One line: "<window>: <check>", where it was deployed and how it was verified.')
    deploy_evidence.add_argument("--nothing-to-deploy", action="store_true", help="The merged change needs no deploy.")
    command.add_argument(
        "--scope",
        default="",
        help=(
            "One line naming the module, path prefixes or runtime surface this work will change. "
            "Set it with the first working report, again only when the boundary grows."
        ),
    )
    command.add_argument(
        "--wait-seconds",
        type=float,
        default=DEFAULT_REPORT_WAIT_SECONDS,
        help=(
            "How long to wait for the service's terminal answer. A deadline "
            "returns an outcome-unknown error because the report may have applied."
        ),
    )

    project_report = worker_commands.add_parser(
        "project-report",
        help="Publish or fail the exact project report request leased by this session.",
    )
    project_report_commands = project_report.add_subparsers(
        dest="project_report_command", required=True
    )
    command = project_report_commands.add_parser(
        "publish", help="Queue one immutable report document and its attachments."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    report_summary = command.add_mutually_exclusive_group(required=True)
    report_summary.add_argument(
        "--summary", help="Human-readable account of where the project stands."
    )
    report_summary.add_argument(
        "--summary-file", help="UTF-8 report summary file, or - for stdin."
    )
    command.add_argument(
        "--attach",
        action="append",
        default=[],
        help="File to preserve with the report; repeat for each file.",
    )
    command.add_argument(
        "--not-seen",
        action="append",
        default=[],
        help="Something you could not see or reach while answering; repeat for each.",
    )
    command.add_argument(
        "--wait-seconds",
        type=float,
        default=DEFAULT_REPORT_WAIT_SECONDS,
        help=(
            "How long to wait for the service's answer before returning. A queued "
            "report is intent, not a receipt. 0 returns at once and says so."
        ),
    )
    command = project_report_commands.add_parser(
        "preview",
        help=(
            "Compose the report on the service and store nothing: the delta since "
            "the predecessor, capped, with the reason each item is in it."
        ),
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    preview_summary = command.add_mutually_exclusive_group()
    preview_summary.add_argument("--summary")
    preview_summary.add_argument("--summary-file")
    command.add_argument("--not-seen", action="append", default=[])
    command = project_report_commands.add_parser(
        "status", help="Read the terminal outcome of one queued report publication."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    command.add_argument("--outbox-id", required=True)
    command = project_report_commands.add_parser(
        "fail", help="Queue the reason this report request could not be completed."
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    command.add_argument("--error-code", required=True)
    command.add_argument("--error-summary", required=True)

    command = worker_commands.add_parser(
        "journal-index",
        help="Index one Git journal file already authored by this worker.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument(
        "--repository-journal-ref",
        default="",
        help="repo:<alias>/<path to the entry>, for example repo:applications/<journal home>/journal/<file>.md.",
    )
    command.add_argument(
        "--update",
        action="store_true",
        help="Deliberately index an amended entry under the same entry_ref; "
        "without it a changed entry is refused as before.",
    )

    command = worker_commands.add_parser(
        "journal-index-resume",
        help="Resume the first incomplete step of a journal-index operation.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--operation-id", required=True)

    command = worker_commands.add_parser(
        "journal-index-status",
        help="Read journal-index step outcomes without changing any authority.",
    )
    _host_config(command)
    _agent_identity(command)
    command.add_argument("--project-ref", required=True)
    selector = command.add_mutually_exclusive_group(required=True)
    selector.add_argument("--operation-id")
    selector.add_argument("--outbox-id")
    command.add_argument(
        "--repository-journal-ref",
        default="",
        help="Required only for an outbox created before the operation ledger existed.",
    )

    command = sub.add_parser("field-init", help="Initialize a shared field.")
    _field(command)
    command.add_argument("--field-id")
    command.add_argument("--title", default="Shared work field")

    command = sub.add_parser("project-create", help="Create the canonical local project record.")
    _field(command)
    command.add_argument("--project-id")
    command.add_argument("--title", required=True)
    command.add_argument("--goal", required=True)
    command.add_argument("--owner", required=True)

    command = sub.add_parser("project-list", help="List local projects.")
    _field(command)

    command = sub.add_parser(
        "contested-add",
        help="Record one resolved disagreement: who claimed what, and what settled it.",
    )
    _project(command)
    _actor(command)
    command.add_argument("--call-file", required=True, help="JSON file or - for stdin.")

    command = sub.add_parser(
        "contested-list",
        help="Show the workers matrix: counts, and every call behind them.",
    )
    _project(command)
    command.add_argument(
        "--who",
        default="",
        help=(
            "Show only this participant's record: their counts, their calls, "
            "and what the other side claimed in each."
        ),
    )

    command = sub.add_parser(
        "assignment-report",
        help="Queue progress or a result carrying the exact assignment ownership version.",
    )
    _project(command)
    _worker(command)
    command.add_argument("--assignment-ref", required=True)
    command.add_argument("--ownership-version", required=True, type=int)
    command.add_argument(
        "--state", choices=("working", "blocked", "completed", "refused"), required=True
    )
    command.add_argument("--summary", required=True)
    command.add_argument("--result-ref", default="")
    command.add_argument("--source-event-ref", required=True)
    command.add_argument("--review-look-at", help="How to check a completed result.")
    command.add_argument("--review-could-not-verify", help="Remaining gaps, or None explicitly.")
    command.add_argument(
        "--reviewer",
        help=(
            "Who reviews a completed result: an agent's stable worker name, or operator. "
            "Without it the acting coordinator reviews and routes it."
        ),
    )
    command.add_argument(
        "--merged",
        help="Merge commit or commits, comma-separated. Required, with --deploy or --nothing-to-deploy, for --reviewer operator.",
    )
    deploy_evidence = command.add_mutually_exclusive_group()
    deploy_evidence.add_argument("--deploy", help='One line: "<window>: <check>", where it was deployed and how it was verified.')
    deploy_evidence.add_argument("--nothing-to-deploy", action="store_true", help="The merged change needs no deploy.")
    command.add_argument(
        "--scope",
        default="",
        help=(
            "One line naming the module, path prefixes or runtime surface this work will change. "
            "Set it with the first working report, again only when the boundary grows."
        ),
    )
    command.add_argument(
        "--wait-seconds",
        type=float,
        default=DEFAULT_REPORT_WAIT_SECONDS,
        help=(
            "How long to wait for the service's terminal answer. A deadline "
            "returns an outcome-unknown error because the report may have applied."
        ),
    )

    command = sub.add_parser("worker-register", help="Register a local worker and logical host.")
    _field(command)
    _worker(command)
    command.add_argument(
        "--runtime-kind",
        choices=("codex", "claude-code", "resident", "relay"),
        required=True,
    )
    command.add_argument("--capability", action="append", default=[])
    command.add_argument("--authority-label", default="local-only")
    command.add_argument("--host-id", required=True)
    command.add_argument("--host-label", required=True)
    command.add_argument("--host-kind", choices=("local", "hosted", "remote"), default="local")
    command.add_argument("--relay-id", default="")
    command.add_argument(
        "--reconcile-ceiling",
        "--poll-interval",
        dest="poll_interval",
        type=int,
        default=60,
        help=(
            "Longest the relay may go without a reconciliation cycle when no "
            "push arrives."
        ),
    )

    command = sub.add_parser("worker-list", help="List registered local workers.")
    _field(command)

    command = sub.add_parser("worker-status", help="Move a local worker to active or limbo.")
    _field(command)
    _worker(command)
    _actor(command)
    command.add_argument("--status", choices=("active", "limbo"), required=True)
    command.add_argument("--reason", default="")

    command = sub.add_parser(
        "journal-workspace-init",
        help="Initialize the LOCAL all-project journal aggregate.",
    )
    _journal_workspace(command)

    command = sub.add_parser(
        "journal-bind",
        help="Resolve one portable project journal home, link it locally, and rebuild the index.",
    )
    _journal_workspace(command)
    command.add_argument("--project-ref", required=True)
    command.add_argument("--journal-home-ref", required=True)
    command.add_argument("--project-artifact-ref", default="")
    command.add_argument("--revision", type=int, default=0)
    command.add_argument("--create-home", action="store_true")

    command = sub.add_parser(
        "journal-refresh",
        help="Rebuild the disposable LOCAL journal index from every bound Git home.",
    )
    _journal_workspace(command)

    command = sub.add_parser(
        "project-context",
        help="Resolve a project's portable LOCAL journal and working-directory context.",
    )
    _journal_workspace(command)
    command.add_argument("--project-ref", required=True)

    command = sub.add_parser(
        "journal-search",
        help="Search canonical LOCAL journal files with lexical SQLite FTS.",
    )
    _journal_workspace(command)
    command.add_argument("--query", default="")
    command.add_argument("--project-ref", default="")
    command.add_argument("--work-ref", default="")
    command.add_argument("--worker", default="")
    command.add_argument("--status", default="")
    command.add_argument("--limit", type=int, default=20)

    command = sub.add_parser(
        "journal-read", help="Read one canonical journal entry by portable repo ref."
    )
    _journal_workspace(command)
    command.add_argument("--repository-journal-ref", required=True)

    command = sub.add_parser(
        "mail-send",
        help="Send addressed worker mail locally or through the configured relay.",
    )
    _project(command)
    command.add_argument("--sender", required=True)
    command.add_argument("--recipient", required=True, help="A worker name, a role address (coordinator for the project's acting coordinator, knowledge-keeper for its knowledge keeper), or operator for the project owner's board inbox (kinds question, blocked, decision, progress, reply, update, result). Without --project-ref, a worker name reaches only an agent that attends no project, by its exact stable name (kinds request, reply, ping).")
    command.add_argument("--kind", required=True)
    command.add_argument("--subject", required=True)
    body = command.add_mutually_exclusive_group(required=True)
    body.add_argument("--body")
    body.add_argument("--body-file")
    command.add_argument("--payload-file")
    command.add_argument("--work-ref", default="")
    command.add_argument("--correlation-id", default="")
    command.add_argument("--reply-to", default="")
    command.add_argument("--attach", action="append", default=[], help="File to send with the message (repeatable); only to the operator inbox.")
    command.add_argument("--idempotency-key", required=True)
    command.add_argument(
        "--route",
        choices=("auto", "local", "remote"),
        default="auto",
        help="auto writes to a locally registered recipient or queues the remote relay.",
    )

    command = sub.add_parser("mail-pull", help="Lease mail from one worker shard.")
    _project(command)
    _worker(command)
    command.add_argument("--lease-owner", required=True)
    command.add_argument("--limit", type=int, default=10)
    command.add_argument("--lease-seconds", type=int, default=300)

    command = sub.add_parser(
        "mail-renew",
        help="Say this worker is still working, and keep its claim on a message.",
    )
    _project(command)
    _worker(command)
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    command.add_argument("--lease-owner", required=True)
    command.add_argument("--lease-seconds", type=int, default=300)
    command.add_argument("--note", default="")

    command = sub.add_parser("mail-settle", help="Acknowledge or refuse leased local mail.")
    _project(command)
    _worker(command)
    command.add_argument("--message-ref", required=True)
    command.add_argument("--lease-id", required=True)
    command.add_argument("--lease-owner", required=True)
    command.add_argument("--outcome", choices=("acknowledged", "refused", "obsolete"), required=True)
    command.add_argument("--summary", default="")

    command = sub.add_parser(
        "journal-index",
        help="Index an agent-authored Git journal file and record a local receipt.",
    )
    _project(command)
    _worker(command)
    _journal_workspace(command)
    command.add_argument("--repository-journal-ref", default="")
    command.add_argument("--update", action="store_true")

    command = sub.add_parser(
        "journal-index-resume",
        help="Resume the first incomplete step of a journal-index operation.",
    )
    _project(command)
    _worker(command)
    _journal_workspace(command)
    command.add_argument("--operation-id", required=True)

    command = sub.add_parser(
        "journal-index-status",
        help="Read journal-index step outcomes without changing any authority.",
    )
    _project(command)
    _journal_workspace(command)
    selector = command.add_mutually_exclusive_group(required=True)
    selector.add_argument("--operation-id")
    selector.add_argument("--outbox-id")
    command.add_argument("--repository-journal-ref", default="")

    command = sub.add_parser("scope-acquire", help="Lease relative source paths before editing.")
    _project(command)
    _worker(command)
    command.add_argument("--scope", action="append", required=True)
    command.add_argument("--ttl-seconds", type=int, default=1800)
    command.add_argument("--base-revision", default="")

    command = sub.add_parser("scope-release", help="Settle a source-path lease.")
    _project(command)
    _worker(command)
    command.add_argument("--lease-ref", required=True)
    command.add_argument("--outcome", default="released")

    command = sub.add_parser("event-queue", help="Queue a short service event for the relay.")
    _project(command)
    _worker(command)
    command.add_argument("--kind", required=True)
    command.add_argument("--summary", required=True)
    command.add_argument("--source-event-ref", required=True)
    command.add_argument("--work-ref", default="")
    command.add_argument("--metadata-file")
    command.add_argument("--content-hash", default="")

    command = sub.add_parser(
        "relay",
        help="Run the Card-authorized Data Bus relay and reconcile the local field.",
    )
    _host_config(command)
    command.add_argument("--once", action="store_true")

    # W1177, the relay's idle cost: ask the running relay to sample itself (relay_profiler); off unless asked.
    relay_profile = sub.add_parser(
        "relay-profile",
        help="Ask this machine's running relay to sample where its time goes, then print the busiest functions.",
    )
    _host_config(relay_profile)
    relay_profile.add_argument("--seconds", type=float, default=60.0)

    keyring_parser = sub.add_parser(
        "keyring", help="This machine's password store, where agents' credentials are kept."
    )
    keyring_commands = keyring_parser.add_subparsers(dest="keyring_command", required=True)
    command = keyring_commands.add_parser(
        "unlock",
        help=(
            "After a restart of a headless Linux machine: ask for the password store's password (never shown), "
            "unlock the store so it stays open after this terminal closes, and restart this machine's relay. "
            "It never resets a store."
        ),
    )
    _host_config(command)

    relay_service = sub.add_parser(
        "relay-service", help="Manage the persistent per-machine relay user service."
    )
    relay_service_commands = relay_service.add_subparsers(
        dest="relay_service_command", required=True
    )
    for name in ("install", "status", "start", "stop", "restart", "uninstall"):
        command = relay_service_commands.add_parser(
            name, help=f"{name.capitalize()} the selected relay user service."
        )
        _host_config(command)

    source = sub.add_parser(
        "source",
        help="Inspect or explicitly select the immutable source used by pb and its relay.",
    )
    source_commands = source.add_subparsers(dest="source_command", required=True)
    command = source_commands.add_parser(
        "status", help="Show the active release environment, target receipt, launcher, and running relay source."
    )
    _host_config(command)
    command = source_commands.add_parser(
        "versions",
        help=(
            "List the published project-board versions, mark the installed and the "
            "active one, and print the use-release line for the newest or a chosen one."
        ),
    )
    _host_config(command)
    command.add_argument("--version", dest="choose", default="", help="The version to print the use-release line for.")
    command.add_argument("--index-url", default=None, help="Package index (default: PIP_INDEX_URL, else PyPI).")
    command = source_commands.add_parser(
        "use-code",
        help=(
            "Export the approved App Ecosystem commit as one client source, "
            "select it for pb and the relay, and restart the relay."
        ),
    )
    _host_config(command)
    command.add_argument(
        "--repository",
        "--app-ecosystem-repository",
        dest="repository",
        required=True,
    )
    command.add_argument(
        "--ref", "--app-ecosystem-ref", dest="ref", required=True
    )
    command.add_argument(
        "--expect",
        "--expect-app-ecosystem",
        dest="expect",
        required=True,
        help=(
            "The full approved App Ecosystem commit; selection refuses when "
            "its ref resolves elsewhere."
        ),
    )
    # Retired by W322 Step 1: the client needs no KDCube source. Kept hidden so
    # an older procedure that still passes them is told why, not just refused.
    for retired in ("--kdcube-repository", "--kdcube-ref", "--expect-kdcube"):
        command.add_argument(retired, dest=f"retired_{retired[2:].replace('-', '_')}", help=argparse.SUPPRESS)
    command.add_argument("--wait-seconds", type=float, default=None)
    command = source_commands.add_parser(
        "use-release",
        help="Install and select an exact project-board release for pb and the relay, and restart the relay.",
    )
    _host_config(command)
    command.add_argument(
        "--expect-version",
        required=True,
        help="The exact installed version approved for this target.",
    )
    command.add_argument("--wait-seconds", type=float, default=None)

    command = sub.add_parser(
        "render",
        help=(
            "Render saved pb output as readable text: delivery and receipts stay "
            "complete, read-heavy results are bounded, displayed refs stay whole, "
            "and errors or unreadable input stay visible. Reads stdin unless "
            "--file is given."
        ),
    )
    command.add_argument("--file", default="", help="Saved pb output; stdin when omitted.")
    command.add_argument(
        "--runtime-kind",
        choices=("codex", "claude-code"),
        default="",
        help="Put this runtime identity into the rendered follow-up commands.",
    )
    command.add_argument(
        "--runtime-session-id",
        "--session-id",
        dest="runtime_session_id",
        default="",
        help="Put this session id into the rendered follow-up commands.",
    )
    return parser


def _identity(args: Any):
    return resolve_agent_session(
        runtime_kind=getattr(args, "runtime_kind", "") or "",
        runtime_session_id=getattr(args, "runtime_session_id", "") or "",
    )


def _reference_migration_lease_owner(args: Any) -> str:
    """Return the invoking agent session when this is an agent-run migration."""

    explicit_identity = bool(
        str(getattr(args, "runtime_kind", "") or "").strip()
        or str(getattr(args, "runtime_session_id", "") or "").strip()
    )
    try:
        return _identity(args).runtime_session_id
    except DomainError as exc:
        if explicit_identity or exc.code != "field_agent_session_identity_required":
            raise
        return ""


def _prose_from(inline: str | None, path: str | None) -> str:
    """The text of a prose argument: the file when one was named, else the inline value."""

    if path:
        return sys.stdin.read() if path == "-" else Path(path).expanduser().read_text(encoding="utf-8")
    return inline or ""


def _json_object(path: str, *, field: str) -> dict[str, Any]:
    try:
        raw = sys.stdin.read() if path == "-" else Path(path).expanduser().read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise DomainError(
            "problem_board_json_invalid",
            f"{field} must name a readable JSON object.",
            details={"field": field, "path": path},
        ) from exc
    if not isinstance(value, Mapping):
        raise DomainError(
            "problem_board_json_invalid",
            f"{field} must be a JSON object.",
            details={"field": field, "path": path},
        )
    return dict(value)


def _worker_tokens(identity: Any, action: str) -> list[str]:
    command = ["pb", "worker", action]
    if identity.runtime_kind == "claude-code":
        command.extend(
            [
                "--runtime-kind",
                identity.runtime_kind,
                "--runtime-session-id",
                identity.runtime_session_id,
            ]
        )
    return command


def _status_command(args: Any) -> dict[str, Any]:
    """First-run state of this machine and, when named, this session."""

    from .first_run import first_run_status

    identity = None
    if str(getattr(args, "runtime_kind", "") or "").strip() or str(
        getattr(args, "runtime_session_id", "") or ""
    ).strip():
        identity = _identity(args)
    else:
        try:
            identity = _identity(args)
        except (DomainError, ValueError):
            # No session named and none detectable (Claude Code supplies its
            # id explicitly): report the machine, and say how to name one.
            identity = None
    from .prerequisites import check_prerequisites
    from .procedures import _home_path

    status = first_run_status(
        config=getattr(args, "config", None), identity=identity, prerequisites=check_prerequisites(),
        claude_home=_home_path(getattr(args, "home", None)),
    )
    status["kdcube_profile"] = _kdcube_profile_view(args)
    from .project_folders import report as project_folders_report

    status["project_folders"] = project_folders_report()   # W1245: each project's tools and scratch on this machine
    return status


def _setup_endpoint_check(args: Any) -> dict[str, Any]:
    from .endpoint_check import verify_board_endpoint
    from .host_config import _endpoint

    endpoint = _endpoint(args.endpoint)
    if getattr(args, "no_verify_endpoint", False):
        return {"state": "skipped", "endpoint": endpoint}
    return verify_board_endpoint(endpoint)


def _setup(args: Any) -> dict[str, Any]:
    repositories = parse_source_repositories(args.source_repo)
    # Validate mappings before writing the selected default configuration.
    repository_map = RepositoryMap.from_mapping(repositories)
    for raw in args.allow_root:
        root = Path(raw).expanduser().resolve()
        if not root.is_dir():
            raise DomainError(
                "work_allowed_root_missing",
                "Every approved coding root must already exist.",
                details={"root": str(root)},
            )
    config = initialize_host_config(
        target_id=args.target_id,
        endpoint=args.endpoint,
        tenant=args.tenant,
        platform_project=args.platform_project,
        host_id=args.host_id,
        host_label=args.host_label,
        allowed_roots=args.allow_root,
        source_repositories=repositories,
        source_repository_urls=parse_source_repositories(getattr(args, "source_repo_url", []) or []),
        config_path=args.config,
        state_root=args.state_root,
        connection_hub_state_root=args.connection_hub_state_root,
        idle_reconcile_ceiling_seconds=args.idle_poll_interval,
        make_default=bool(getattr(args, "make_default", False)),
    )
    state_root = Path(args.state_root).expanduser().resolve() if args.state_root else None
    default_config = str(
        read_json(default_pointer_path(state_root=state_root), required=False).get("config") or ""
    ).strip()
    is_default = bool(default_config) and Path(default_config).resolve() == config.path
    field = SharedFieldStore(config.field_root)
    manifest = field.initialize(title=f"Project Board field on {config.host_label}")
    journals = JournalWorkspace(config.journal_workspace_root, repository_map).initialize()
    return {
        "config": str(config.path),
        "field_root": str(config.field_root),
        "journal_workspace": str(config.journal_workspace_root),
        "field": manifest,
        "journals": journals,
        # W909: the profile this setup wrote, and whether it is the machine default.
        "profile": config.target_id,
        "is_default": is_default,
        "default_config": default_config,
        "next": {
            "relay_debug": ["pb", "relay", "--once"] + ([] if is_default else ["--profile", config.target_id]),
            "relay_install": ["pb", "relay-service", "install"] + ([] if is_default else ["--profile", config.target_id]),
            "selected_agent_session": ["pb", "worker", "listen"],
            "agent_session_env": {} if is_default else {"PB_PROFILE": config.target_id},
            "session_authority": {
                "allowed_roots": list(config.allowed_roots),
                "rule": (
                    "Before enrollment, the selected coding-agent session verifies that "
                    "its own harness can read and write every required approved root. "
                    "Project Board receiver policy does not grant filesystem access."
                ),
            },
            "authorization": (
                "Each selected session receives its own Connection Hub profile. "
                "worker listen returns the exact authorization command when needed."
            ),
        },
    }


def _host_view(config: HostRelayConfig) -> dict[str, Any]:
    diagnostics = host_relay_diagnostics(config)
    return {
        "schema": HOST_CONFIG_SCHEMA,
        "config": str(config.path or ""),
        "target": {
            "id": config.target_id,
            "endpoint": config.endpoint,
            "tenant": config.tenant,
            "project": config.platform_project,
            "bundle_id": config.bundle_id,
        },
        "field_root": str(config.field_root),
        "allowed_roots": list(config.allowed_roots),
        "host": {
            "id": config.host_id,
            "label": config.host_label,
            "kind": config.host_kind,
        },
        "relay": {
            "id": config.relay_id,
            "reconcile_ceiling_seconds": config.reconcile_ceiling_seconds,
            "idle_reconcile_ceiling_seconds": config.idle_reconcile_ceiling_seconds,
            # Pre-rename aliases, kept for one transition so an operator script
            # or widget reading the old key still sees the real value.
            "poll_interval_seconds": config.reconcile_ceiling_seconds,
            "idle_poll_interval_seconds": config.idle_reconcile_ceiling_seconds,
            "diagnostics": diagnostics,
            "message_timing": {"enabled": config.message_timing.enabled, "expires_at": config.message_timing.expires_at},
        },
        "connection_hub": {
            "state_root": str(config.connection_hub_state_root or ""),
        },
        "receiver_policy": {
            "allowed_control_kinds": list(config.allowed_control_kinds),
            "allowed_peer_workers": list(config.allowed_peer_workers),
            "max_control_bytes": config.max_control_bytes,
            "allow_session_resume_view": config.allow_session_resume_view,
        },
        "journal_workspace": {
            "root": str(config.journal_workspace_root or ""),
            "source_repositories": dict(config.source_repositories),
            "source_repository_urls": dict(config.source_repository_urls),
            "create_missing_home": config.create_missing_journal_home,
        },
        "workspace_sweep": {
            "auto_apply": config.workspace_sweep_auto_apply,
            "protected_paths": list(config.workspace_sweep_protected),
        },
        "backups": {"root": config.backup_root},
        "transcription": {"enabled": config.transcribe},
        "workers": [worker.to_mapping() for worker in config.workers],
    }


def _host_command(args: Any) -> dict[str, Any]:
    path = resolve_host_config_path(args.config)
    if args.host_command == "inspect":
        return _host_view(HostRelayConfig.load(path))
    if args.host_command == "probe-worker":
        config = HostRelayConfig.load(path)
        field = SharedFieldStore(config.field_root)
        worker_name = str(args.worker or "").strip().lower()
        worker = field.read_worker(worker_name)
        listener = field.worker_listener_session(worker_name)
        if listener is None or listener.get("state") == "detached":
            raise DomainError(
                "field_delivery_probe_worker_not_listening",
                "The delivery probe requires an attached worker listener.",
                status=409,
                details={"worker_name": worker_name},
            )
        probe_id = new_id("probe")
        sent = field.send_mail(
            "",
            sender="control-plane",
            recipient=worker_name,
            kind="ping",
            subject="Project Board end-to-end delivery probe",
            body=(
                f"Delivery probe {probe_id}. Acknowledge and settle this message; "
                "no other action is required."
            ),
            payload={"delivery_probe_id": probe_id},
            correlation_id=probe_id,
            idempotency_key=f"delivery-probe:{probe_id}",
            sender_identity={
                "kind": "system",
                "label": "Project Board delivery probe",
            },
        )
        message_ref = str(sent.get("message_ref") or "")
        deadline = time.monotonic() + max(1.0, float(args.timeout_seconds))
        poll_seconds = max(0.05, min(float(args.poll_seconds), 10.0))
        record: dict[str, Any] = {}
        observed_listener = listener
        while time.monotonic() < deadline:
            record = field.inspect_mail_delivery(
                "", worker_name=worker_name, message_ref=message_ref
            )
            observed_listener = field.worker_listener_session(worker_name) or {}
            if record.get("mailbox_state") == "processed":
                break
            if record.get("mailbox_state") in {"quarantine", "ignored"}:
                break
            time.sleep(poll_seconds)
        subscription = dict(observed_listener.get("subscription") or {})
        acknowledgements = [
            dict(value)
            for value in list(subscription.get("wake_acknowledgements") or [])
            if isinstance(value, Mapping)
        ]
        matching_acknowledgement = next(
            (
                value
                for value in reversed(acknowledgements)
                if message_ref in list(value.get("message_refs") or [])
            ),
            None,
        )
        if matching_acknowledgement is None and message_ref in list(
            subscription.get("last_acknowledged_wake_message_refs") or []
        ):
            matching_acknowledgement = {
                "wake_id": str(
                    subscription.get("last_acknowledged_wake_id") or ""
                ),
                "acknowledged_at": str(
                    subscription.get("last_wake_acknowledged_at") or ""
                ),
            }
        phases = {
            "local_inbox": bool(record),
            "wake": {
                "acknowledged": matching_acknowledgement is not None,
                "wake_id": str(
                    (matching_acknowledgement or {}).get("wake_id") or ""
                ),
                "acknowledged_at": str(
                    (matching_acknowledgement or {}).get("acknowledged_at") or ""
                ),
            },
            "receive": {
                "observed_at": str(
                    observed_listener.get("last_inbox_result_at") or ""
                ),
            },
            "settlement": {
                "state": str(record.get("state") or ""),
                "settled_at": str(record.get("settled_at") or ""),
                "summary": str(record.get("settlement_summary") or ""),
            },
        }
        passed = (
            record.get("mailbox_state") == "processed"
            and record.get("state") == "acknowledged"
            and phases["wake"]["acknowledged"]
            and bool(phases["receive"]["observed_at"])
            and bool(phases["settlement"]["settled_at"])
        )
        result = {
            "schema": "problem-board.delivery-probe.v1",
            "probe_id": probe_id,
            "message_ref": message_ref,
            "worker_name": str(worker.get("worker_name") or worker_name),
            "passed": passed,
            "mailbox_state": str(record.get("mailbox_state") or "missing"),
            "phases": phases,
        }
        if not passed:
            raise DomainError(
                "field_delivery_probe_failed",
                "The worker delivery probe did not complete inbox, wake, receive, "
                "and acknowledged settlement before its deadline.",
                status=504,
                details=result,
            )
        return result
    if args.host_command == "configure":
        repositories = parse_source_repositories(args.set_source_repo)
        peer_workers = [] if args.deny_all_peers else args.allow_peer_worker
        before = {
            channel.worker_name for channel in HostRelayConfig.load(path).workers
        }
        updated = update_host_config(
            path,
            endpoint=args.endpoint,
            connection_hub_state_root=args.connection_hub_state_root,
            host_label=args.host_label,
            add_allowed_roots=args.add_allow_root,
            source_repositories=repositories,
            source_repository_urls=parse_source_repositories(args.set_source_repo_url),
            allowed_control_kinds=args.allow_control_kind,
            add_control_kinds=args.add_control_kind,
            remove_control_kinds=args.remove_control_kind,
            allowed_peer_workers=peer_workers,
            max_control_bytes=args.max_control_bytes,
            allow_session_resume_view=args.allow_session_resume_view,
            reconcile_ceiling_seconds=args.poll_interval,
            idle_reconcile_ceiling_seconds=args.idle_poll_interval,
            create_missing_journal_home=args.create_missing_journal_home,
            agent_workspace_root=args.agent_workspace_root,
            workspace_sweep_auto_apply=getattr(args, "workspace_sweep_auto_apply", None),
            workspace_sweep_protected=getattr(args, "workspace_sweep_protect", None),
            backup_root=getattr(args, "backup_root", None),
            message_timing_until=getattr(args, "message_timing_until", None),
            message_timing_off=bool(getattr(args, "message_timing_off", False)),
            remove_disabled_channels=bool(getattr(args, "remove_disabled_channels", False)),
            transcribe=(None if getattr(args, "transcribe", None) is None else args.transcribe == "on"),
            agent_line=(tuple(args.agent_line) if getattr(args, "agent_line", None) else None),
        )
        view = _host_view(updated)
        if getattr(args, "remove_disabled_channels", False):
            view["removed_channels"] = sorted(
                before - {channel.worker_name for channel in updated.workers}
            )
        return view
    if args.host_command == "resident":
        from . import relay_resident
        from .authorization import authorize_resident_profile

        if args.resident_command == "authorize":
            return asyncio.run(authorize_resident_profile(
                path, project_ref=args.project_ref, wait_seconds=args.wait_seconds, no_open=args.no_open,
                callback_port=args.callback_port, device=args.device, replace_card=args.replace_card))
        if args.resident_command == "results-home":
            return relay_resident.results_home(path, HostRelayConfig.load(path).field_root, args.project_ref)
        if args.resident_command == "forget":
            removed = relay_resident.remove_resident(path, project_ref=args.project_ref)
            return {"project_ref": args.project_ref, "forgotten": removed,
                    "rule": "The relay stops serving it on its next cycle; revoke the Card in Connection Hub."
                    if removed else "This machine served no resident for that project; nothing changed."}
        return {"schema": "problem-board.residents.v1",
                "residents": [{"project_ref": row.project_ref, "profile": row.profile}
                              for row in relay_resident.load_residents(path)]}
    if args.host_command == "relay-fault":
        config = HostRelayConfig.load(path)
        selected_worker = str(getattr(args, "worker", "") or "").strip().lower()
        if args.relay_fault_command == "status":
            selected = [selected_worker] if selected_worker else None
            return {
                "schema": "problem-board.relay-fault-status.v1",
                "faults": pending_relay_faults(path, worker_names=selected),
            }
        channel = next(
            (
                worker
                for worker in config.workers
                if worker.worker_name == selected_worker
            ),
            None,
        )
        if channel is None:
            raise DomainError(
                "work_relay_fault_worker_not_found",
                "Relay fault injection requires one exact enrolled worker name.",
                status=404,
                details={"worker_name": selected_worker},
            )
        if args.relay_fault_command == "clear":
            return {
                "schema": "problem-board.relay-fault-status.v1",
                "worker_name": selected_worker,
                "cleared": clear_relay_fault(path, worker_name=selected_worker),
            }
        if not args.confirm_live_interruption:
            raise DomainError(
                "work_relay_fault_confirmation_required",
                "Confirm the coordinated live interruption with --confirm-live-interruption.",
                details={"worker_name": selected_worker},
            )
        if channel.state != "active":
            raise DomainError(
                "work_relay_fault_worker_not_active",
                "Relay fault injection requires an active worker channel.",
                status=409,
                details={
                    "worker_name": selected_worker,
                    "channel_state": channel.state,
                },
            )
        return {
            "schema": "problem-board.relay-fault-status.v1",
            "fault": inject_relay_fault(
                path,
                worker_name=selected_worker,
                code=args.code,
                ttl_seconds=args.ttl_seconds,
                mode=str(getattr(args, "mode", "channel-open")).replace("-", "_"),
            ),
            "inspect": [
                ["pb", "host", "inspect"],
                ["pb", "relay-service", "status"],
                ["pb", "worker", "list"],
            ],
        }
    raise ValueError(f"unsupported host command: {args.host_command}")


@asynccontextmanager
async def _direct_client(*, config: HostRelayConfig, channel: Any) -> AsyncIterator[Any]:
    """The direct governed MCP client for ``channel``'s Card, open for the context's lifetime.

    One call opens and closes it (``_coordinate_direct``); a machine's resident keeps one open across its answers
    (``kept_session``)."""

    from connection_hub.caller.paths import StatePaths
    from connection_hub.caller.profile_connection import connect_profile_tools
    from connection_hub.caller.services import build_caller_services

    from .mcp_client import ProblemBoardMcpClient, governed_endpoint_identity

    paths = (
        StatePaths(config.connection_hub_state_root)
        if config.connection_hub_state_root is not None
        else StatePaths.default()
    )
    services = build_caller_services(paths=paths)
    profile = services.profiles.require(channel.profile)
    async with connect_profile_tools(
        profile_name=channel.profile,
        profiles=services.profiles,
        credentials=services.credentials,
        oauth_sessions=services.oauth_profile_sessions,
    ) as (remote, _client):
        endpoint = str(getattr(profile, "endpoint", "") or "")
        governed_endpoint_identity(endpoint)
        yield ProblemBoardMcpClient(remote)


async def _coordinate_direct(
    *,
    config: HostRelayConfig,
    channel: Any,
    action: str,
    object_ref: str,
    payload: Mapping[str, Any],
    transport_request_id: str = "",
) -> dict[str, Any]:
    """Use the original in-process path where native credentials are readable.

    With ``transport_request_id`` the call keeps one Data Bus identity across attempts, so a resend after an
    unknown outcome replays the board's stored answer instead of acting again (W1083 review).
    """

    async with _direct_client(config=config, channel=channel) as client:
        # The MCP client has no transport identity (only the Data Bus client does): W1083 live, 2 Dec, every card link
        # report raised AttributeError here before any tool call. Use it only where the client offers it.
        with_identity = getattr(client, "action_with_transport_identity", None)
        if transport_request_id and callable(with_identity):
            return await with_identity(
                object_ref=object_ref, action=action, payload=payload, transport_request_id=transport_request_id)
        return await client.action(
            object_ref=object_ref,
            action=action,
            payload=payload,
        )


def _coordinate_response(
    response: Mapping[str, Any], *, expected_action: str = "",
) -> dict[str, Any]:
    if bool(response.get("ok")):
        result = response.get("result")
        if not isinstance(result, Mapping):
            raise DomainError(
                "work_coordinate_response_invalid",
                "The worker relay returned no governed operation result.",
                status=502,
            )
        if expected_action and str(result.get("operation") or "") != expected_action:
            raise DomainError(
                "work_coordinate_response_invalid",
                "The recovered receipt does not name the original governed operation.",
                status=502,
            )
        require_successful_operation_envelope(
            str(result.get("operation") or ""),
            result,
        )
        return dict(result)
    error = response.get("error")
    error = dict(error) if isinstance(error, Mapping) else {}
    raise DomainError(
        str(error.get("code") or "work_coordinate_relay_failed"),
        str(error.get("message") or "The worker relay could not run the operation."),
        status=int(error.get("status") or 502),
        details=(
            dict(error.get("details"))
            if isinstance(error.get("details"), Mapping)
            else {}
        ),
    )


# A channel the relay is reconnecting failed on transport, metadata, a lock or
# an outcome it could not confirm. None of these is evidence about the grant,
# and none proves it is alive either: the agent is told only that this error
# does not call for re-authorization (W457).
_NO_REAUTHORIZATION_INDICATED = (
    "This error does not indicate that re-authorization is needed: do not ask "
    "the operator to re-authorize because of it."
)


def _channel_not_usable_error(
    config_path: Any,
    channel: WorkerChannelConfig,
    *,
    sending: bool = False,
    idempotency_key: str = "",
) -> DomainError | None:
    """Why this session's channel cannot carry board work, and who acts.

    Read from what the relay recorded: the channel state in the host config and,
    for a parked channel, the refusal in the relay's pacing file. Only the
    relay's own credential predicate (``credential_refused``) turns a parked
    channel into ``work_worker_reauthorization_required``; a parked channel
    without that proof keeps ``work_worker_channel_not_active``. Local work
    (receive, settle, leases, status) does not call this.
    """

    if channel.state == "active":
        return None
    authorize = " ".join(authorization_command(channel.profile))
    base = {
        "worker_name": channel.worker_name,
        "profile": channel.profile,
        "channel_state": channel.state,
    }
    if sending:
        base["delivered"] = False
        base["idempotency_key"] = str(idempotency_key or "")
    if channel.state == "disabled":
        return DomainError(
            "work_worker_channel_not_active",
            "This session's worker channel was disabled by the operator on this "
            "machine. Retrying will not help: ask the operator whether it should "
            "be enabled again.",
            status=409,
            details={**base, "who_acts": "operator", "retryable": False},
        )
    refusal = channel_pending_refusal(config_path, channel.worker_name)
    if refusal is not None and not refusal["permanent"]:
        # The relay is still retrying a transient failure on this channel (an
        # unreachable endpoint, a lock timeout, a transport fault): the
        # outcome stays retryable and says nothing about the grant.
        retry = dict(refusal.get("retry") or {})
        reconnect = {
            "reason": refusal["reason"],
            "attempts": retry.get("attempts") or 0,
            "schedule": retry.get("schedule") or "backoff",
            "next_attempt_at": retry.get("next_attempt_at") or "",
            "attempt_in_progress": retry.get("attempt_in_progress") is True,
            "attempt_started_at": retry.get("attempt_started_at") or "",
        }
        error = (
            _send_channel_reconnecting_error(
                channel.worker_name, reconnect, idempotency_key=idempotency_key
            )
            if sending
            else _channel_reconnecting_error(channel.worker_name, reconnect)
        )
        error.details["channel_state"] = channel.state
        error.details["retryable"] = True
        return error
    if refusal is not None and refusal["credential"]:
        reason = refusal["reason"] or "the credential was refused"
        when = f" at {refusal['refused_at']}" if refusal["refused_at"] else ""
        return DomainError(
            "work_worker_reauthorization_required",
            (
                f"The server refused this agent's Card credential ({reason}{when}). "
                "Retrying will not help, and nothing this agent sends reaches the "
                "board until the credential is replaced. Ask the operator to "
                f"re-authorize this agent: `{authorize}`, run in this agent's "
                "session; they open the printed link on their own device and "
                "enter the code."
            ),
            status=401,
            details={
                **base,
                "reason": refusal["reason"],
                "refused_at": refusal["refused_at"],
                "credential_refused": True,
                "who_acts": "operator",
                "required_action": authorize,
                "retryable": False,
            },
        )
    profile_present = False
    if refusal is not None and refusal.get("connection_hub_error"):
        try:
            profile_present = inspect_profile_metadata(HostRelayConfig.load(config_path), channel.profile).get(
                "state") == "relay_observation_pending"
        except Exception:
            pass  # No current profile evidence: retain the original authorization guidance.
    if refusal is not None and refusal.get("connection_hub_error") and profile_present:
        reason = refusal.get("connection_hub_error") or refusal.get("reason") or "channel refusal"
        return DomainError(
            "work_worker_channel_not_active",
            f"The relay recorded {reason}. Report this code to the project coordinator. "
            "The relay retries on its schedule; this refusal does not indicate that authorization is needed.",
            status=409,
            details={**base, "reason": refusal.get("reason") or "",
                     "connection_hub_error": refusal.get("connection_hub_error") or "",
                     "credential_refused": False, "who_acts": "coordinator",
                     "retryable": False},
        )
    reason = (refusal or {}).get("reason") or ""
    recorded = f" The relay recorded {reason}, which does not prove the grant was refused." if reason else ""
    return DomainError(
        "work_worker_channel_not_active",
        (
            "This session's worker channel is waiting for authorization." + recorded
            + " Read `pb worker inspect`; if it reports this profile unauthorized, "
            f"ask the operator to run `{authorize}` in this agent's session."
        ),
        status=409,
        details={
            **base,
            "reason": reason,
            "credential_refused": False,
            "who_acts": "operator",
            "required_action": authorize,
            "retryable": False,
        },
    )


def _raise_if_channel_not_usable(
    config_path: Any,
    channel: WorkerChannelConfig,
    *,
    sending: bool = False,
    idempotency_key: str = "",
) -> None:
    error = _channel_not_usable_error(
        config_path, channel, sending=sending, idempotency_key=idempotency_key
    )
    if error is not None:
        raise error


def _reconnect_timing(reconnect: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """When the relay tries this channel next, said truthfully.

    While an attempt runs, its scheduled time has passed and the channel is
    still not open: say the attempt is running instead (W461).
    """

    attempts = reconnect.get("attempts") or 0
    details: dict[str, Any] = {
        "next_attempt_at": str(reconnect.get("next_attempt_at") or ""),
        "attempt_in_progress": reconnect.get("attempt_in_progress") is True,
    }
    if details["attempt_in_progress"]:
        started = str(reconnect.get("attempt_started_at") or "")
        details["attempt_started_at"] = started
        return (
            f"attempt {attempts} has been running since {started or 'just now'}",
            "Retry in a minute",
            details,
        )
    return (
        f"attempt {attempts}, next attempt {details['next_attempt_at'] or 'unknown'}",
        "Retry after that time",
        details,
    )


def _channel_reconnecting_error(
    worker_name: str, reconnect: Mapping[str, Any]
) -> DomainError:
    when, retry, timing = _reconnect_timing(reconnect)
    return DomainError(
        "work_coordinate_channel_reconnecting",
        (
            "This worker's channel is not open: the relay is reconnecting it "
            f"after {reconnect.get('reason') or 'a failure'} "
            f"({when}). {retry}. "
            + _NO_REAUTHORIZATION_INDICATED
        ),
        status=503,
        details={
            "worker_name": worker_name,
            "channel_state": "reconnecting",
            "last_error": str(reconnect.get("reason") or ""),
            "attempts": int(reconnect.get("attempts") or 0),
            "retry_schedule": str(reconnect.get("schedule") or ""),
            **timing,
            "reauthorization_indicated": False,
            "inspect": ["pb", "status"],
        },
    )


def _raise_if_channel_reconnecting(config_path: Any, worker_name: str) -> None:
    reconnect = channel_reconnect_state(config_path, worker_name)
    if reconnect is not None and reconnect.get("state") != "degraded":
        raise _channel_reconnecting_error(worker_name, reconnect)


# ``pb worker receive`` exits with this when its channel can't carry new mail: the inbox it printed may be empty only
# because nothing can arrive (W1423). 1 is a refusal; 3 keeps "the channel is down" apart from both.
RECEIVE_EXIT_CHANNEL_DOWN = 3


def _receive_diagnostic(step: str, read: Callable[[], Any]) -> Any:
    """``read()``, or ``None`` when it fails: receive has already leased its mail, and only prints it if it returns."""

    try:
        return read()
    except Exception as exc:  # noqa: BLE001 - a channel description must not cost the leased mail
        logging.getLogger(__name__).warning("pb worker receive step=%s code=receive_diagnostic_failed error=%s", step, type(exc).__name__)
        return None


def channel_down_view(config_path: Any, channel: WorkerChannelConfig | None) -> dict[str, Any] | None:
    """Why this session's channel can't carry new board mail now, or ``None`` while it can (W1423).

    The same refusal ``pb coordinate`` and ``pb worker send`` would give, so receive and watch name the same code,
    reason and next attempt: a channel the operator disabled, a parked or unauthorized one, or one the relay is
    reconnecting. A ``degraded`` channel (a retained socket with a failure on record) is not down.
    """

    if channel is None:
        return None
    error = _channel_not_usable_error(config_path, channel)
    if error is None:
        reconnect = channel_reconnect_state(config_path, channel.worker_name)
        if reconnect is None or reconnect.get("state") == "degraded":
            return None
        error = _channel_reconnecting_error(channel.worker_name, reconnect)
    details = error.details
    view: dict[str, Any] = {
        "state": str(details.get("channel_state") or channel.state),
        "code": error.code,
        "reason": str(details.get("last_error") or details.get("reason") or ""),
        "message": str(error),
    }
    for key in ("attempts", "next_attempt_at", "attempt_in_progress", "attempt_started_at", "who_acts", "retryable"):
        if key in details and details[key] not in ("", None):
            view[key] = details[key]
    return view


def _send_channel_reconnecting_error(
    worker_name: str, reconnect: Mapping[str, Any], *, idempotency_key: str
) -> DomainError:
    when, retry, timing = _reconnect_timing(reconnect)
    return DomainError(
        "work_send_channel_reconnecting",
        (
            "This worker's channel is not open: the relay is reconnecting it "
            f"after {reconnect.get('reason') or 'a failure'} "
            f"({when}). The message was "
            f"not delivered. {retry} with the same idempotency key: "
            "a delivered message replays, a lost one goes through. "
            + _NO_REAUTHORIZATION_INDICATED
        ),
        status=503,
        details={
            "worker_name": worker_name,
            "channel_state": "reconnecting",
            "last_error": str(reconnect.get("reason") or ""),
            "attempts": int(reconnect.get("attempts") or 0),
            "retry_schedule": str(reconnect.get("schedule") or ""),
            **timing,
            "reauthorization_indicated": False,
            "delivered": False,
            "idempotency_key": str(idempotency_key or ""),
        },
    )


def _raise_if_send_channel_reconnecting(
    config_path: Any, worker_name: str, *, idempotency_key: str
) -> None:
    """Remote mail rides the worker's channel: a channel the relay is
    reconnecting cannot carry it, and the sender hears so at once instead of
    reading a queued message as a delivered one."""

    reconnect = channel_reconnect_state(config_path, worker_name)
    if reconnect is not None and reconnect.get("state") != "degraded":
        raise _send_channel_reconnecting_error(
            worker_name, reconnect, idempotency_key=idempotency_key
        )


def _coordinate_payload(args: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if getattr(args, "payload_file", "") and getattr(args, "payload_json", ""):
        raise ValueError("pass only one of --payload-file and --payload-json")
    if getattr(args, "payload_file", ""):
        payload = load_json(args.payload_file)
        refuse_unresolved_payload_slots(payload, argument="--payload-file")
    elif getattr(args, "payload_json", ""):
        value = json.loads(args.payload_json)
        if isinstance(value, Mapping):
            guard_inline_payload_prose(value, argument="--payload-json", file_argument="--payload-file")
            refuse_unresolved_payload_slots(value, argument="--payload-json")
        if not isinstance(value, dict):
            raise ValueError("--payload-json must be a JSON object")
        payload = value
    return payload


def _coordinate_command(args: Any) -> dict[str, Any]:
    """Call any canonical operation through this exact worker's Card channel."""

    action = str(args.action or "")
    if bool(getattr(args, "contract", False)):
        return coordinate_contract(action)
    payload = _coordinate_payload(args)
    # A banner or work-item field is read by people on the board (W563).
    refuse_unreadable_board_text(
        action, payload, argument="--payload-file" if getattr(args, "payload_file", "") else "--payload-json",
    )
    if action == "project.knowledge.set":
        _knowledge_set_preflight(args, str(args.object_ref or ""), payload)
    return _coordinate_invoke(args, action=action, object_ref=str(args.object_ref or ""), payload=payload)


def _knowledge_set_preflight(args: Any, object_ref: str, payload: Mapping[str, Any]) -> None:
    """Refuse a knowledge location pb can already tell is wrong, before the board is called (W1062, W1063).

    The board checks the form only: it cannot read the project's hosts index,
    which lives in the project's files. So a ``host:`` id is checked here
    against ``hosts/hosts.yaml`` in this agent's clone, and nothing is sent
    when it is not listed.
    """

    # The board takes the section nested: {"knowledge": {"location", "release"}, "expected_revision", ...}.
    section = payload.get("knowledge") if isinstance(payload.get("knowledge"), Mapping) else {}
    location = str(section.get("location") or "").strip()
    keeper_host = str(section.get("keeper_host") or "").strip()
    parsed_location = parse_location(location) if location else None
    # Host ids pb can check against the project's hosts index: the location's host, and the keeper's (W1064).
    host_ids = [h for h in ((parsed_location.host_id if parsed_location and parsed_location.kind == "host" else ""),
                            keeper_host) if h]
    if not host_ids:
        return
    parsed = parse_ref(object_ref)
    if parsed.kind != "project":
        return  # require_coordinate_shape names the wrong object
    identity = _identity(args)
    config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
    channel = config.worker(identity)
    field = SharedFieldStore(config.field_root)
    workspace, _, _ = agent_workspace(
        config,
        recorded=str(getattr(channel, "working_directory", "") or ""),
        alias=str(getattr(channel, "worker_alias", "") or ""),
        worker_name=str(getattr(channel, "worker_name", "") or ""),
    )
    # W1060: the hosts index is read from the project's own clone, in its own folder when it has one.
    workspace = _project_folder(workspace, channel, object_ref)
    files = field.read_project_files(parsed.object_id) if field._project_path(parsed.object_id).exists() else {}
    for host_id in dict.fromkeys(host_ids):
        require_known_host(workspace, {"files": files.get("files") or [],
                                       "knowledge": field.read_project_knowledge(parsed.object_id)}, host_id)


def _knowledge_read(args: Any, config: Any, field: Any, identity: Any, project_ref: str) -> dict[str, Any]:
    """W1218: one search or read of PM Center through the project's serving machine, answered on this agent's Card."""

    from . import knowledge_reads

    project_ref = project_ref or _attended_project_ref(field, identity.worker_name)
    if str(args.action) == "journal-write":
        tool, value = "journal_write", _journal_write_input(args)
    else:
        tool, value = knowledge_reads.tool_input(str(args.action), list(args.terms or []), node=str(args.node or ""),
                                                 limit=int(args.limit or knowledge_reads.SEARCH_LIMIT),
                                                 entity=str(getattr(args, "entity", "") or "item"))
    started = time.monotonic()
    try:
        receipt = _coordinate_invoke(args, action="project.core.view.request", object_ref=project_ref,
                                     payload={"tool": tool, "input": value})
    except DomainError as exc:
        # The board's own refusal (no serving machine, a board that doesn't take agents' reads yet): its code, in
        # plain words.
        raise DomainError(exc.code, knowledge_reads.refusal(exc.code, str(exc)), status=exc.status,
                          details=dict(exc.details or {})) from exc
    # The relay call answers {operation, object}: the board's own answer is the object (live check, 8 Dec 02:44Z: the
    # receipt was read one level too high, so every read said the board named no request).
    result = next((receipt[key] for key in ("object", "result") if isinstance(receipt.get(key), Mapping)), receipt)
    request_id = str(result.get("request_id") or "")
    if not request_id:
        raise DomainError("knowledge_request_unanswered", "The board didn't name the read it passed on; try again.",
                          status=502)
    writing = tool == "journal_write"
    wait = getattr(args, "wait_seconds", None)
    try:
        answer = knowledge_reads.wait_for_answer(config.field_root, request_id,
                                                 timeout=float(wait or (300.0 if writing else 30.0)))
    except DomainError as exc:
        if writing and exc.code == "knowledge_answer_timeout":
            # A write that is only slow still lands; writing again would add a second entry (claude-test's review).
            raise DomainError("knowledge_write_unconfirmed",
                              "No answer came in time, but the entry may still be written. Check with pb worker "
                              "knowledge journal <words from its title> before you write it again.",
                              status=409, details={"request_id": request_id}) from exc
        raise
    elapsed_ms = int((time.monotonic() - started) * 1000)
    mcp = answer.get("answer") if isinstance(answer.get("answer"), Mapping) else {}
    content = mcp.get("structuredContent") if isinstance(mcp.get("structuredContent"), Mapping) else {}
    meta = mcp.get("_meta") if isinstance(mcp.get("_meta"), Mapping) else {}
    # journal-read: the version to edit against; journal-write: the entry's new version.
    version = str(meta.get("pb_entry_version") or (content.get("version") if tool == "journal_write" else "") or "")
    handoff = ""
    if tool == "journal_write":
        handoff = _journal_handoff(args, project_ref, request_id, mcp, field=field, identity=identity)
    return {
        "schema": "problem-board.knowledge-read.v1",
        "version": version,
        "keeper_handoff": handoff,
        "action": str(args.action),
        "tool": tool,
        "project_ref": project_ref,
        "request_id": request_id,
        "served_by": str(result.get("relay_worker_name") or answer.get("relay_worker_name") or ""),
        "source_commit": str(answer.get("source_commit") or ""),
        "elapsed_ms": elapsed_ms,
        "text": knowledge_reads.render_brief(str(args.action), answer),
        "searched": _knowledge_sources(meta),
        "answer": answer.get("answer"),
    }


def _knowledge_sources(meta: Mapping[str, Any]) -> list[str]:
    """W1264: every source the serving machine searched, each in one phrase: the project's knowledge at its pinned
    commit, and where the built-in branch came from (``builtins_origin``: the project's own setting, the board's copy
    on that machine by digest, the data's own copies, or none). A serving machine that names no origin is said to,
    not guessed; an unknown value is printed as it came."""

    pins = meta.get("source_pins") if isinstance(meta.get("source_pins"), Mapping) else {}
    core = pins.get("core") if isinstance(pins.get("core"), Mapping) else {}
    sources = []
    if core.get("repository"):
        sources.append("project knowledge {}/{} @{}".format(
            core.get("repository"), core.get("path") or "", str(core.get("commit") or "")[:12]))
    origin = str(meta.get("builtins_origin") or "")
    kind, _, digest = origin.partition(":")
    if kind == "machine_copy":
        sources.append(f"built-ins: the board's copy on the serving machine ({digest[:12]})")
    elif origin == "project":
        sources.append("built-ins: the origin the project's settings name")
    elif origin == "copies":
        sources.append("built-ins: the project's own copies")
    elif origin == "none":
        sources.append("built-ins: none")
    elif origin:
        sources.append(f"built-ins: {origin}")
    else:
        sources.append("built-ins: the serving machine does not name their origin")
    return sources


def _core_view_ask(args: Any, config: Any, project_ref: str, tool: str,
                   value: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    """One read through the project's serving machine: (the held answer, who served it). Refusals as _knowledge_read
    gives them: the board's code, in plain words."""
    from . import knowledge_reads
    try:
        receipt = _coordinate_invoke(args, action="project.core.view.request", object_ref=project_ref,
                                     payload={"tool": tool, "input": dict(value)})
    except DomainError as exc:
        raise DomainError(exc.code, knowledge_reads.refusal(exc.code, str(exc)), status=exc.status,
                          details=dict(exc.details or {})) from exc
    result = next((receipt[key] for key in ("object", "result") if isinstance(receipt.get(key), Mapping)), receipt)
    request_id = str(result.get("request_id") or "")
    if not request_id:
        raise DomainError("knowledge_request_unanswered", "The board didn't name the read it passed on; try again.",
                          status=502)
    wait = getattr(args, "wait_seconds", None)
    answer = knowledge_reads.wait_for_answer(config.field_root, request_id, timeout=float(wait or 30.0))
    return dict(answer), str(result.get("relay_worker_name") or answer.get("relay_worker_name") or "")


def _team_commands(args: Any, config: Any, field: Any, identity: Any, project_ref: str) -> dict[str, Any]:
    """W1250: the project's own commands, from its utility records' command blocks, read through the serving machine:
    one flat browse of the utility records (a few pages at most), then one read of each."""
    from . import team_commands as tc
    project_ref = project_ref or _attended_project_ref(field, identity.worker_name)
    started = time.monotonic()
    ids: list[str] = []
    cursor, served_by, source_commit = "", "", ""
    log = logging.getLogger(__name__)
    for _page in range(tc.MAX_PAGES):
        answer, served_by = _core_view_ask(args, config, project_ref, "knowledge_browse", tc.browse_input(cursor))
        source_commit = str(answer.get("source_commit") or source_commit)
        try:
            page, cursor = tc.browse_page(tc.structured(answer))
        except DomainError as exc:
            # A refused browse is no list at all: said with its code, never as "no commands".
            log.warning("pb commands refused worker_name=%s project=%s step=browse code=%s",
                        identity.worker_name, project_ref, exc.code)
            raise
        ids.extend(page)
        if not cursor:
            break
    records = []
    unread: list[dict[str, Any]] = []
    for record_id in ids:
        answer, _ = _core_view_ask(args, config, project_ref, "knowledge_read", tc.read_input(record_id))
        try:
            fm = tc.front_matter(tc.structured(answer))
        except DomainError as exc:
            # One refused read keeps the others: that record is listed refused with the code, never dropped.
            log.warning("pb commands refused worker_name=%s project=%s step=read utility=%s code=%s",
                        identity.worker_name, project_ref, record_id, exc.code)
            unread.append({"utility_id": record_id, "name": "", "code": "command_read_failed",
                           "reason": f"its record couldn't be read: {exc} ({exc.code})."})
            continue
        if fm is None:
            unread.append({"utility_id": record_id, "name": "", "code": "command_read_failed",
                           "reason": "the read of its record found nothing."})
            continue
        records.append((record_id, fm))
    listed = tc.command_list(records, tc.reserved_names(build_parser()))
    listed["refused"] = sorted([*listed["refused"], *unread], key=lambda r: (r["name"], r["utility_id"]))
    log.info(
        "pb commands listed worker_name=%s project=%s utilities=%d commands=%d refused=%d codes=%s",
        identity.worker_name, project_ref, len(ids), len(listed["commands"]), len(listed["refused"]),
        ",".join(sorted({r["code"] for r in listed["refused"]})) or "-")
    return {
        "schema": "problem-board.team-commands.v1",
        "project_ref": project_ref,
        "served_by": served_by,
        "source_commit": source_commit,
        "utilities_read": len(ids),
        "more": bool(cursor),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        **listed,
        "text": tc.render_brief(listed),
    }


def _person_waits(args: Any, field: Any, identity: Any, project_ref: str) -> dict[str, Any]:
    """W1254: this agent's requests that wait on a person in the project, read from the board (newest first)."""

    project_ref = project_ref or _attended_project_ref(field, identity.worker_name)
    receipt = _coordinate_invoke(args, action="project.person_waits.list", object_ref=project_ref, payload={})
    result = next((receipt[key] for key in ("object", "result") if isinstance(receipt.get(key), Mapping)), receipt)
    waits = [dict(w) for w in result.get("waits") or [] if isinstance(w, Mapping)]
    logging.getLogger(__name__).info("pb waits listed worker_name=%s project=%s waits=%d open=%d", identity.worker_name,
                                     project_ref, len(waits), sum(1 for w in waits if w.get("state") == "open"))
    return {"schema": "problem-board.person-waits.v1", "project_ref": project_ref,
            "worker_name": str(result.get("worker_name") or identity.worker_name), "waits": waits,
            "text": _person_waits_text(waits)}


def _person_waits_text(waits: list[dict[str, Any]]) -> str:
    """One line per wait: its state, what it asks for, when, and the answer or the reminders so far."""

    lines = []
    for wait in waits:
        subject = dict(wait.get("subject") or {})
        what = str(subject.get("utility_id") or wait.get("kind") or "").rsplit("/", 1)[-1]
        names = ", ".join(str(n) for n in subject.get("secrets") or [])
        line = f"{wait.get('state', '?'):<10} {what}" + (f" ({names})" if names else "") + f"  asked {wait.get('created_at', '')}"
        answer = dict(wait.get("answer") or {})
        if answer:
            line += f"  {answer.get('choice')} by {answer.get('by') or '-'} at {answer.get('at') or '-'}"
        elif wait.get("state") == "open" and wait.get("reminders"):
            line += f"  reminded {wait['reminders']}x, last {wait.get('reminded_at') or '-'}"
        lines.append(line)
    return "\n".join(lines) if lines else "No requests of yours wait on a person in this project."


def _journal_write_input(args: Any) -> dict[str, Any]:
    """W1218 part 2: a journal write's input, a new entry (--node, --title, --file) or edits (--path, --version,
    --edits); refused here when its arguments are incomplete."""

    if str(args.path or ""):
        if not str(args.version or "") or not str(args.edits or ""):
            raise DomainError("work_journal_edit_incomplete",
                              "An edit names --path, --version (from journal-read) and --edits (a JSON file).",
                              status=400)
        try:
            edits = json.loads(Path(args.edits).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DomainError("work_journal_edits_unreadable", "--edits must be a JSON file: a list of {old, new}.",
                              status=400) from exc
        if not isinstance(edits, list):
            raise DomainError("work_journal_edits_unreadable", "--edits must be a JSON list of {old, new}.",
                              status=400)
        return _journal_write_sized({"mode": "edit", "path": str(args.path), "version": str(args.version),
                                     "edits": edits})
    if not str(args.title or "") or not str(args.node or "") or not str(args.file or "") \
            or not str(getattr(args, "feature", "") or ""):
        raise DomainError("work_journal_entry_incomplete",
                          "A new entry names --node (its product-tree node), --feature (whose running entry for the "
                          "month it starts), --title and --file (its text).", status=400)
    try:
        text = Path(args.file).expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        raise DomainError("work_journal_file_unreadable", "--file could not be read.", status=400) from exc
    value = {"mode": "new", "node": str(args.node), "title": str(args.title), "text": text}
    for key in ("summary", "feature", "root"):
        if str(getattr(args, key, "") or ""):
            value[key] = str(getattr(args, key))
    words = [w.strip() for w in str(getattr(args, "keywords", "") or "").split(",") if w.strip()]
    if words:
        value["keywords"] = words
    refs = [str(r).strip() for r in (getattr(args, "see_also", None) or []) if str(r).strip()]
    if refs:
        value["see_also"] = refs
    return _journal_write_sized(value)


def _journal_write_sized(value: dict[str, Any]) -> dict[str, Any]:
    """Refuse here, with a sentence, a write the board would refuse for its size (200 KB as sent)."""

    from .relay_journal_write import WRITE_INPUT_MAX_BYTES

    sent = len(json.dumps({"tool": "journal_write", "input": value}, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8"))
    if sent > WRITE_INPUT_MAX_BYTES - 2_000:   # room for the author the board adds
        raise DomainError("work_journal_entry_too_large",
                          "The entry is larger than one write takes (about 200 KB); split it into two entries.",
                          status=400, details={"bytes": sent})
    return value


def _journal_handoff(args: Any, project_ref: str, request_id: str, answer: Mapping[str, Any], *,
                     field: Any = None, identity: Any = None) -> str:
    """After a journal write, the keeper's hand-off (the coordinator's design, 8 Dec 2026: "the keeper's hand-off
    after each write is the review"): one request mail naming the entry. Returns "sent", "own_write" when the writer
    is the knowledge keeper itself (the keeper's note on W1218: it got placement requests for its own writes), or the
    code it failed with; the write itself stands either way."""

    import tempfile

    if field is not None and identity is not None:
        try:
            holder = dict(field.read_project_roles(parse_ref(project_ref).object_id).get("knowledge-keeper") or {})
            holder = holder.get("holder") if isinstance(holder.get("holder"), Mapping) else {}
        except (DomainError, OSError, ValueError):
            holder = {}
        if holder and str(holder.get("worker_name") or "") == str(getattr(identity, "worker_name", "") or ""):
            return "own_write"

    landed = answer.get("structuredContent") if isinstance(answer.get("structuredContent"), Mapping) else {}
    where = str(landed.get("pr_url") or landed.get("commit") or landed.get("branch") or "")
    subject = f"Journal entry for placement: {str(landed.get('path') or '')[:160]}"
    body = (
        f"I wrote a journal entry through PM Center (W1218). Please place it and clarify it as needed.\n\n"
        f"- Kind: {'an edit' if landed.get('mode') == 'edit' else 'a new entry'}\n"
        f"- Title: {landed.get('title') or '-'}\n- Node: {landed.get('node') or '-'}\n"
        f"- Author: {landed.get('author') or '-'} ({landed.get('author_worker') or '-'})\n"
        f"- Path: {landed.get('path') or '-'}\n- Repository: {landed.get('repository') or landed.get('host') or '-'}\n"
        f"- Outcome: {landed.get('outcome') or '-'} {where}\n- Version: {landed.get('version') or '-'}\n"
        f"- Entry: {landed.get('entry_ref') or '-'}\n- Request: {request_id}\n"
    )
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as handle:
            handle.write(body)
            body_file = handle.name
        try:
            argv = ["worker", "send", "--project-ref", project_ref, "--recipient", "knowledge-keeper",
                    "--kind", "request", "--subject", subject, "--body-file", body_file,
                    "--idempotency-key", f"journal-handoff-{request_id}"]
            for flag, key in (("--runtime-kind", "runtime_kind"), ("--runtime-session-id", "runtime_session_id"),
                              ("--config", "config")):
                if str(getattr(args, key, "") or ""):
                    argv += [flag, str(getattr(args, key))]
            _worker_command(build_parser().parse_args(argv))
        finally:
            os.unlink(body_file)
    except DomainError as exc:
        return exc.code
    except Exception as exc:  # noqa: BLE001 - the entry is written; only the hand-off failed, and says so
        return f"journal_handoff_failed:{type(exc).__name__}"
    return "sent"


def _coordinate_invoke(args: Any, *, action: str, object_ref: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The relay call behind ``pb coordinate``, for commands that build their own payload (W1048)."""

    from ..contract.worker_operation_contract import RUN_UTILITY_ONLY_OPERATIONS, run_utility_only_error

    if action in RUN_UTILITY_ONLY_OPERATIONS:
        # The relay route keeps every answer in a file until it is read, so a secret value never takes it.
        error = run_utility_only_error(action)
        raise DomainError(error["code"], error["message"], status=error["status"], details=error["details"])
    # The catalog shows a misplaced or missing field before any relay is used.
    require_coordinate_shape(action, object_ref, payload)
    identity = _identity(args)
    path = resolve_host_config_path(getattr(args, "config", None))
    config = HostRelayConfig.load(path)
    channel = config.worker(identity)
    if channel is None:
        raise DomainError(
            "work_worker_channel_missing",
            "This session has no worker relay channel; run pb worker listen first.",
            status=409,
            details={"worker_name": identity.worker_name},
        )
    _raise_if_channel_not_usable(path, channel)
    # W1060 R4: the project a record-kind call is for, so it carries that project's Card.
    card_project_ref = str(getattr(args, "card_project_ref", "") or "").strip()
    card_project_ref = _coordinate_folder_project(config, identity, action, object_ref, payload, card_project_ref)
    if str(getattr(args, "route", "relay") or "relay") == "direct":
        named = card_project_ref or (object_ref if object_ref.startswith("work:project:") else "")
        return asyncio.run(
            _coordinate_direct(
                config=config,
                channel=channel if action == CARD_CONFIRM_ACTION else replace(
                    channel, profile=channel.profile_for(named)),
                action=action,
                object_ref=object_ref,
                payload=payload,
            )
        )

    try:
        timeout_seconds = float(
            getattr(args, "timeout_seconds", DEFAULT_COORDINATE_TIMEOUT_SECONDS)
        )
    except (TypeError, ValueError) as exc:
        raise DomainError(
            "work_coordinate_timeout_invalid",
            "timeout_seconds must be a number between 1 and 600.",
        ) from exc
    if not 1.0 <= timeout_seconds <= 600.0:
        raise DomainError(
            "work_coordinate_timeout_invalid",
            "timeout_seconds must be between 1 and 600.",
        )
    queue = CoordinateQueue(config.field_root)
    resend_note: dict[str, Any] | None = None
    # The receipt read names the original's key in its payload; it is a read,
    # not a mutation held under that key.
    key = "" if action == RECEIPT_READ_OPERATION else mutation_idempotency_key(payload)
    recovery = CoordinateRecovery(config.field_root) if key else None
    if recovery is not None:
        # A completed exact receipt is local proof, not a new channel request.
        # Never reserve a new key merely to inspect it while reconnecting.
        prior = recovery.lookup_existing(
            channel.worker_name, key, action=action, object_ref=object_ref, payload=payload,
        )
        if prior is not None:
            recovered = _recover_prior_mutation(
                queue, recovery, prior, worker_name=channel.worker_name, key=key,
            )
            if recovered is not None:
                return recovered
    # Unknown outcomes and new work still require transport admission.
    _raise_if_channel_reconnecting(path, channel.worker_name)
    if recovery is not None:
        # The key is held for this exact request before the relay can see it.
        prior, created = recovery.reserve(
            channel.worker_name,
            key,
            action=action,
            object_ref=object_ref,
            payload=payload,
        )
        if not created:
            recovered = _recover_prior_mutation(
                queue, recovery, prior, worker_name=channel.worker_name, key=key
            )
            if recovered is not None:
                return recovered
            recovered = _settle_by_remote_receipt(
                args, recovery, prior, worker_name=channel.worker_name, key=key,
            )
            if recovered is not None and "resend_reason" not in recovered:
                return recovered
            if recovered is not None:
                resend_note = recovered
    request_id = new_id("coordinate")
    if recovery is not None:
        # The attempt is registered under its queue request id before the
        # queue can expose it, so no release can happen while it may reach
        # the service. A key released because every earlier attempt had no
        # effect is reserved again here.
        recovery.begin_attempt(
            channel.worker_name,
            key,
            action=action,
            object_ref=object_ref,
            payload=payload,
            request_id=request_id,
        )
    try:
        request = queue.submit(
            worker_name=channel.worker_name,
            worker_identity=channel.worker_identity,
            runtime_kind=channel.runtime_kind,
            runtime_session_id=channel.runtime_session_id,
            action=action,
            object_ref=object_ref,
            payload=payload,
            timeout_seconds=timeout_seconds,
            request_id=request_id,
            card_project_ref=card_project_ref,
        )
    except BaseException:
        if recovery is not None:
            _settle_interrupted_publication(
                queue, recovery, channel.worker_name, key,
                action=action, object_ref=object_ref, payload=payload,
                request_id=request_id,
            )
        raise
    if recovery is not None:
        recovery.record_submission(
            channel.worker_name,
            key,
            action=action,
            object_ref=object_ref,
            payload=payload,
            request_id=request_id,
            token=request_id,
        )
    try:
        response = _await_coordinate_response(
            queue,
            path,
            worker_name=channel.worker_name,
            request_id=request_id,
            timeout_seconds=timeout_seconds,
        )
    except DomainError as exc:
        if recovery is not None:
            _record_unfinished_mutation(
                recovery, channel.worker_name, key, exc, request_id=request_id
            )
        raise
    result = _finish_coordinate_response(
        response,
        recovery=recovery,
        worker_name=channel.worker_name,
        key=key,
        request_id=request_id,
    )
    if resend_note is not None:
        result = {**result, "resent_by_caller": resend_note}
    if action in REVIEW_DECISION_ACTIONS and str(result.get("state") or "applied") == "applied":
        # W423: the reviewer's decision ends that item's review trees; the
        # sweep removes the ones that are safe to lose, never others.
        field = SharedFieldStore(config.field_root)
        ended = field.end_workspace(
            identity.worker_name,
            reason=f"review decision recorded ({action})",
            assignment_ref=str(payload.get("work_ref") or ""),
        )
        if ended:
            result = {**result, "workspace_sweep": _automatic_sweep(field, identity, args, "review_decision")}
    return result


REVIEW_DECISION_ACTIONS = frozenset({"review.accept", "review.return", "review.cancel"})


def _settle_interrupted_publication(
    queue: Any,
    recovery: CoordinateRecovery,
    worker_name: str,
    key: str,
    *,
    action: str,
    object_ref: str,
    payload: Mapping[str, Any],
    request_id: str,
) -> None:
    """Decide an attempt whose publication raised, from the queue itself.

    A request the queue holds was published and may apply, so it is recorded
    as submitted with an unknown outcome. Only a request the queue provably
    does not hold is abandoned. When the queue cannot be read, the attempt
    stays publishing, which holds the key (W404, fifth review finding).
    """

    try:
        published = queue.holds(worker_name=worker_name, request_id=request_id)
    except BaseException:  # noqa: BLE001 - unknown stays held
        return
    try:
        if published:
            recovery.record_submission(
                worker_name, key, action=action, object_ref=object_ref,
                payload=payload, request_id=request_id, token=request_id,
            )
        else:
            recovery.abandon_attempt(worker_name, key, request_id)
    except BaseException:  # noqa: BLE001 - unknown stays held
        return


def _await_coordinate_response(
    queue: Any,
    path: Any,
    *,
    worker_name: str,
    request_id: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    next_channel_check = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        response = queue.take_response(worker_name=worker_name, request_id=request_id)
        if response is not None:
            return response
        if time.monotonic() >= next_channel_check:
            next_channel_check = time.monotonic() + 1.0
            reconnect = channel_reconnect_state(path, worker_name)
            if reconnect is not None and reconnect.get("state") != "degraded":
                # Only a request no relay ever claimed is withdrawn; a claimed
                # one stays for the relay to finish or reconcile.
                withdrawn = queue.cancel_pending_if_unclaimed(
                    worker_name=worker_name,
                    request_id=request_id,
                )
                if withdrawn is not None:
                    raise _channel_reconnecting_error(worker_name, reconnect)
            hold = host_relay_hold(path)
            if hold is not None and hold["retry_after_seconds"] >= deadline - time.monotonic():
                # The host relay is paused by a rate limit past this request's
                # deadline: it claims nothing in time. Say so now, with the time,
                # instead of waiting out the deadline (overload map, gap 4). A
                # pause that ends before the deadline is simply waited out.
                withdrawn = queue.cancel_pending_if_unclaimed(
                    worker_name=worker_name,
                    request_id=request_id,
                )
                if withdrawn is not None:
                    raise _coordinate_rate_limited_error(worker_name, request_id, hold)
        time.sleep(0.05)
    hold = host_relay_hold(path)
    cancelled = queue.cancel_pending(worker_name=worker_name, request_id=request_id)
    if cancelled is not None and not bool(cancelled.get("claimed_once")):
        if hold is not None:
            raise _coordinate_rate_limited_error(worker_name, request_id, hold)
        raise DomainError(
            "work_coordinate_relay_unavailable",
            "The worker relay did not claim the governed operation before its deadline.",
            status=504,
            details={
                "worker_name": worker_name,
                "request_id": request_id,
                "timeout_seconds": timeout_seconds,
            },
        )
    if cancelled is not None:
        raise _coordinate_outcome_unknown_error(
            worker_name,
            request_id,
            hold,
            transport_attempts=int(cancelled.get("transport_attempts") or 0),
        )
    response = queue.take_response(worker_name=worker_name, request_id=request_id)
    if response is not None:
        return response
    raise _coordinate_outcome_unknown_error(worker_name, request_id, hold)


def _coordinate_rate_limited_error(worker_name: str, request_id: str, hold: Mapping[str, Any]) -> DomainError:
    """Nothing was sent: the host relay is paused by a rate limit until ``held_until``."""

    return DomainError(
        "work_coordinate_rate_limited",
        (
            f"Not sent: this machine's relay is paused by a rate limit (the board's or a governed endpoint's) until {hold['held_until']}. "
            "Run the same command again after that time."
        ),
        status=429,
        details={
            "worker_name": worker_name,
            "request_id": request_id,
            "sent": False,
            "held_until": hold["held_until"],
            "retry_after_seconds": hold["retry_after_seconds"],
        },
    )


def _coordinate_outcome_unknown_error(
    worker_name: str,
    request_id: str,
    hold: Mapping[str, Any] | None,
    *,
    transport_attempts: int | None = None,
) -> DomainError:
    """The relay claimed the operation and no result came; under a rate limit, say so and when it lifts."""

    details: dict[str, Any] = {"worker_name": worker_name, "request_id": request_id}
    if transport_attempts is not None:
        details["transport_attempts"] = transport_attempts
    message = "The relay claimed the governed operation but no result arrived before the deadline."
    if hold is not None:
        details.update(held_until=hold["held_until"], retry_after_seconds=hold["retry_after_seconds"])
        message += (
            f" This machine's relay is paused by a rate limit until {hold['held_until']}, which is likely why. "
            "It may still finish: after that time, read its state before you repeat it."
        )
    return DomainError("work_coordinate_outcome_unknown", message, status=504, details=details)


def _finish_coordinate_response(
    response: Mapping[str, Any],
    *,
    recovery: CoordinateRecovery | None,
    worker_name: str,
    key: str,
    request_id: str,
    expected_action: str = "",
    expected_request_hash: str = "",
) -> dict[str, Any]:
    """The service's answer; the ledger records it against its own attempt."""

    try:
        result = _coordinate_response(response, expected_action=expected_action)
    except DomainError as exc:
        if recovery is not None:
            _record_unfinished_mutation(
                recovery, worker_name, key, exc, request_id=request_id,
                expected_request_hash=expected_request_hash,
            )
        raise
    if recovery is not None:
        recovery.settle_attempt(
            worker_name, key, request_id, "applied", receipt=result,
            expected_request_hash=expected_request_hash,
        )
    return result


def _record_unfinished_mutation(
    recovery: CoordinateRecovery,
    worker_name: str,
    key: str,
    error: DomainError,
    *,
    request_id: str,
    expected_request_hash: str = "",
) -> None:
    """Record what this error proves about its own attempt, and say how to retry.

    A raised error and a queued error envelope reach this one decision. The
    ledger releases the key only when every attempt under it is proved to
    have had no effect, and never touches a recorded receipt.
    """

    record = recovery.settle_attempt(
        worker_name, key, request_id, error_outcome(error),
        expected_request_hash=expected_request_hash,
    )
    if record is None:
        return
    if record.get("state") == "applied":
        error.details["recovery"] = recovery_identity(record, source="local_receipt")
        error.details["retry"] = (
            "An earlier attempt of this exact request applied. Run the same "
            "command unchanged to get its receipt."
        )
        return
    error.details["recovery"] = recovery_identity(record, source="pending")
    error.details["retry"] = (
        "Run the same command unchanged. The client returns the receipt "
        "if it arrived, or resends this exact request under the same key."
    )


def _recover_prior_mutation(
    queue: Any,
    recovery: CoordinateRecovery,
    prior: Mapping[str, Any],
    *,
    worker_name: str,
    key: str,
) -> dict[str, Any] | None:
    """The earlier outcome of this exact request, when there is one to report.

    Every late response is taken and recorded against its own attempt before
    deciding, so an error for one attempt cannot hide another's receipt.
    """

    receipt = prior.get("receipt")
    if prior.get("state") == "applied":
        result = _coordinate_response(
            {"ok": True, "result": receipt}, expected_action=str(prior.get("action") or ""),
        )
        result["recovery"] = recovery_identity(prior, source="local_receipt")
        return result
    applied: dict[str, Any] | None = None
    refusal: DomainError | None = None
    for request_id in reversed([str(value) for value in prior.get("request_ids") or []]):
        late = queue.take_response(worker_name=worker_name, request_id=request_id)
        if late is None:
            continue
        try:
            result = _finish_coordinate_response(
                late, recovery=recovery, worker_name=worker_name, key=key,
                request_id=request_id, expected_action=str(prior.get("action") or ""),
                expected_request_hash=str(prior.get("request_hash") or ""),
            )
        except DomainError as exc:
            refusal = exc
            continue
        applied = applied or result
    record = recovery.lookup_existing(
        worker_name, key, action=str(prior.get("action") or ""),
        object_ref=str(prior.get("object_ref") or ""), payload=prior.get("payload") or {},
    )
    if record is not None and record.get("state") == "applied":
        result = _coordinate_response(
            {"ok": True, "result": applied or record.get("receipt")},
            expected_action=str(prior.get("action") or ""),
        )
        result["recovery"] = recovery_identity(record, source="late_relay_response")
        return result
    if record is None and refusal is not None:
        # Only settlement proving every attempt had no effect releases a key.
        # A refusal beside an earlier unknown is not a completed failure.
        raise refusal
    return None


def _settle_by_remote_receipt(
    args: Any,
    recovery: CoordinateRecovery,
    prior: Mapping[str, Any],
    *,
    worker_name: str,
    key: str,
) -> dict[str, Any] | None:
    """Settle an earlier unknown attempt by reading the board's receipt (W574).

    Applied returns the stored outcome and refused raises the stored code,
    with no mutation sent. In progress raises outcome unknown: the board holds
    the request and a resend would add nothing. No record means "not admitted
    at the time of this read", never "no effect"; running the same command
    again is the caller's choice to resend it unchanged, which admission
    deduplicates on the key. A board without the read cannot confirm the
    outcome; the rerun is likewise the caller's choice. Both return a
    ``resend_reason`` note, which the resend's result carries.
    """

    def read(action: str, object_ref: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        return _coordinate_command(
            argparse.Namespace(
                action=action,
                object_ref=object_ref,
                payload_json=json.dumps(dict(payload)),
                payload_file="",
                runtime_kind=getattr(args, "runtime_kind", ""),
                runtime_session_id=getattr(args, "runtime_session_id", ""),
                config=getattr(args, "config", None),
                timeout_seconds=getattr(args, "timeout_seconds", DEFAULT_COORDINATE_TIMEOUT_SECONDS),
            )
        )

    receipt = lookup_remote_receipt(prior, read)
    if receipt is None:
        return None
    state = str(receipt.get("state") or "")
    if state in ("unavailable", "no_record"):
        # The caller ran the command again; that is their choice to resend it
        # unchanged, and the result says so plainly (Ops, 06:46 UTC).
        return {
            "resend_reason": state,
            "message": (
                "This board cannot confirm the earlier outcome; you chose to send the same request again."
                if state == "unavailable"
                else "The board had not admitted the earlier request when it was read; "
                "you chose to send the same request again under the same key."
            ),
        }
    action = str(prior.get("action") or "")
    unknown = [
        request_id
        for request_id, outcome in (recovery.read(worker_name, key) or prior).get("attempts", {}).items()
        if outcome == "unknown"
    ] or [str(value) for value in prior.get("request_ids") or []]
    if state == "applied":
        outcome = receipt.get("outcome") if isinstance(receipt.get("outcome"), Mapping) else {}
        result = _coordinate_response({"ok": True, "result": outcome}, expected_action=action)
        record = recovery.settle_attempt(
            worker_name, key, unknown[-1], "applied", receipt=result,
            expected_request_hash=str(prior.get("request_hash") or ""),
        )
        result["recovery"] = recovery_identity(record or prior, source="remote_receipt")
        return result
    if state == "refused":
        raise DomainError(
            str(receipt.get("code") or "work_coordinate_refused"),
            str(receipt.get("message") or "The board refused the original request."),
            status=409,
            details={"receipt_read": "refused", "recovery": recovery_identity(prior, source="remote_receipt")},
        )
    if state == "in_progress":
        raise DomainError(
            "work_coordinate_outcome_unknown",
            "The board admitted the original request and has not settled it yet. "
            "It was not sent again; run the same command later to read its receipt.",
            status=504,
            details={
                "receipt_read": "in_progress",
                "admitted_at": str(receipt.get("admitted_at") or ""),
                "recovery": recovery_identity(prior, source="remote_receipt"),
            },
        )
    return None


def _project_id(project_ref: str) -> str:
    address = parse_ref(project_ref)
    if address.selector != "project":
        raise DomainError(
            "work_project_ref_invalid",
            "project_ref must be a canonical work:project URI.",
            details={"project_ref": project_ref},
        )
    return address.object_id


def _plan_index_page(args: Any, *, cursor: str) -> dict[str, Any]:
    request = argparse.Namespace(
        action="project.plan.index",
        object_ref=args.project_ref,
        payload_json=json.dumps({"limit": 200, "cursor": cursor}),
        payload_file="",
        runtime_kind=getattr(args, "runtime_kind", ""),
        runtime_session_id=getattr(args, "runtime_session_id", ""),
        config=getattr(args, "config", None),
    )
    response = _coordinate_command(request)
    page = response.get("object")
    if not isinstance(page, Mapping):
        raise DomainError(
            "plan_sync_index_response_invalid",
            "The project plan-index operation returned no index object.",
            status=502,
            details={"response_keys": sorted(str(key) for key in response)},
        )
    return dict(page)


def _plan_item(args: Any, *, work_ref: str) -> dict[str, Any]:
    request = argparse.Namespace(
        action="project.plan.item",
        object_ref=args.project_ref,
        payload_json=json.dumps({"work_ref": work_ref}),
        payload_file="",
        runtime_kind=getattr(args, "runtime_kind", ""),
        runtime_session_id=getattr(args, "runtime_session_id", ""),
        config=getattr(args, "config", None),
    )
    response = _coordinate_command(request)
    item = response.get("object")
    if not isinstance(item, Mapping):
        raise DomainError(
            "plan_sync_item_response_invalid",
            "The project plan-item operation returned no item object.",
            status=502,
            details={"work_ref": work_ref},
        )
    return dict(item)


def _plan_notes_page(args: Any, *, work_ref: str, cursor: str) -> dict[str, Any]:
    request = argparse.Namespace(
        action="plan.notes.list",
        object_ref=args.project_ref,
        payload_json=json.dumps(
            {
                "work_ref": work_ref,
                "limit": 100,
                "cursor": cursor,
                "idempotency_key": (
                    "plan-cutover-notes:"
                    + content_hash({"work_ref": work_ref, "cursor": cursor})
                ),
            }
        ),
        payload_file="",
        runtime_kind=getattr(args, "runtime_kind", ""),
        runtime_session_id=getattr(args, "runtime_session_id", ""),
        config=getattr(args, "config", None),
    )
    response = _coordinate_command(request)
    page = response.get("object")
    if not isinstance(page, Mapping):
        raise DomainError(
            "plan_cutover_notes_response_invalid",
            "The plan-notes operation returned no note page.",
            status=502,
            details={"work_ref": work_ref},
        )
    return dict(page)


def _complete_plan_index(args: Any) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    cursor = ""
    result: dict[str, Any] = {}
    for _ in range(10_000):
        page = _plan_index_page(args, cursor=cursor)
        if str(page.get("schema") or "") != "problem-board.plan-index.v2":
            raise DomainError(
                "plan_sync_index_schema_invalid",
                "The remote project must publish the canonical v2 plan index before Git sync.",
                status=409,
                details={"schema": str(page.get("schema") or "")},
            )
        if not result:
            result = dict(page)
        elif (
            int(page.get("plan_revision") or 0)
            != int(result.get("plan_revision") or 0)
            or int(page.get("item_count") or 0)
            != int(result.get("item_count") or 0)
            or str(page.get("generation_token") or "")
            != str(result.get("generation_token") or "")
        ):
            raise DomainError(
                "plan_sync_index_changed",
                "The plan changed while its pages were read; retry the sync from the first page.",
                status=409,
            )
        items.extend(
            dict(row)
            for row in page.get("items") or []
            if isinstance(row, Mapping)
        )
        cursor = str(page.get("next_cursor") or "")
        if not cursor:
            break
    else:
        raise DomainError(
            "plan_sync_index_too_large",
            "The complete plan index exceeded the bounded page count.",
            status=409,
        )
    expected = int(result.get("item_count") or 0)
    if len(items) != expected:
        raise DomainError(
            "plan_sync_index_incomplete",
            "The complete plan index did not return every published node.",
            status=409,
            details={"expected": expected, "received": len(items)},
        )
    result["items"] = items
    result["count"] = len(items)
    result["next_cursor"] = ""
    return result



def _report_publication_outcome(
    *,
    queued: Mapping[str, Any],
    row: Mapping[str, Any] | None,
    settle_command: Sequence[str],
    status_command: Sequence[str],
) -> dict[str, Any]:
    """Say what happened to one report publication, and only offer what is safe.

    The settle command is printed for a stored report and for nothing else.
    Settling closes the lease, and the lease is the only way to publish again.
    """

    state = str((row or {}).get("state") or "")
    base = {
        "outbox_id": str(queued.get("outbox_id") or ""),
        "report_ref": str(queued.get("report_ref") or ""),
        "message_ref": str(queued.get("message_ref") or ""),
        "attachment_count": int(queued.get("attachment_count") or 0),
        "replayed": bool(queued.get("replayed")),
    }
    if state == "sent":
        return {
            **base,
            "published": True,
            "delivery_status": "published",
            "settled_at": str((row or {}).get("settled_at") or ""),
            "next": {
                "settle": list(settle_command),
                "rule": (
                    "The service stored this report and the board shows it. "
                    "Settle this exact mail lease once."
                ),
            },
        }
    if state in {"refused", "ignored"}:
        remote = (row or {}).get("remote_result")
        error = dict(remote.get("error")) if isinstance(remote, Mapping) and isinstance(remote.get("error"), Mapping) else {}
        raise DomainError(
            "field_project_report_refused",
            "The service refused this report. Nothing was published.",
            status=409,
            details={
                **base,
                "published": False,
                "delivery_status": state,
                "remote_disposition": str((row or {}).get("remote_disposition") or ""),
                "error": error,
                "rule": (
                    "Do not settle. The lease is still yours and is the only way to "
                    "publish again: fix the cause and run publish once more."
                ),
            },
        )
    return {
        **base,
        "published": False,
        "delivery_status": "queued",
        "intent_not_receipt": True,
        "outbox_state": state or "unknown",
        "next": {
            "status": list(status_command),
            "rule": (
                "This is a queued intent, not a receipt. The service has not "
                "answered yet, and it can still refuse. Do not report the report "
                "as published and do not settle until status says published."
            ),
        },
    }


def _complete_remote_plan(args: Any) -> dict[str, Any]:
    """Read every authoritative item and prove one PostgreSQL generation."""

    index = _complete_plan_index(args)
    generation_token = str(index.get("generation_token") or "")
    if not generation_token:
        raise DomainError(
            "plan_sync_generation_missing",
            "The PostgreSQL plan index did not identify its generation.",
            status=409,
        )
    hydrated: list[dict[str, Any]] = []
    for compact in index.get("items") or []:
        work_ref = str(compact.get("item_ref") or "")
        item = _plan_item(args, work_ref=work_ref)
        for field in ("item_ref", "revision", "source_content_hash"):
            if item.get(field) != compact.get(field):
                raise DomainError(
                    "plan_sync_index_changed",
                    "A plan item changed while the Git export was being read; retry from the first page.",
                    status=409,
                    details={"work_ref": work_ref, "field": field},
                )
        hydrated.append(
            {
                **compact,
                **item,
                "ordinal": int(compact.get("ordinal") or 0),
                "depends_on": list(compact.get("depends_on") or []),
            }
        )

    final_page = _plan_index_page(args, cursor="")
    if (
        int(final_page.get("plan_revision") or 0)
        != int(index.get("plan_revision") or 0)
        or str(final_page.get("generation_token") or "") != generation_token
    ):
        raise DomainError(
            "plan_sync_index_changed",
            "The plan changed while the Git export was being read; retry from the first page.",
            status=409,
        )
    return {**index, "items": hydrated, "count": len(hydrated)}


def _complete_remote_plan_with_notes(
    args: Any, index: Mapping[str, Any]
) -> dict[str, Any]:
    generation_token = str(index.get("generation_token") or "")
    notes: list[dict[str, Any]] = []
    seen_note_refs: set[str] = set()
    for item in index.get("items") or []:
        work_ref = str(item.get("item_ref") or "")
        expected = int(item.get("note_count") or 0)
        if expected == 0:
            continue
        cursor = ""
        received = 0
        declared_total: int | None = None
        for _ in range(10_000):
            page = _plan_notes_page(args, work_ref=work_ref, cursor=cursor)
            if str(page.get("work_ref") or "") != work_ref:
                raise DomainError(
                    "plan_cutover_notes_response_invalid",
                    "A note page names another work item.",
                    status=502,
                    details={"work_ref": work_ref},
                )
            detail = page.get("item")
            if (
                not isinstance(detail, Mapping)
                or int(detail.get("revision") or 0) != int(item.get("revision") or 0)
            ):
                raise DomainError(
                    "plan_sync_index_changed",
                    "A plan item changed while its notes were read; retry the cutover.",
                    status=409,
                    details={"work_ref": work_ref},
                )
            total = int(page.get("total") or 0)
            if declared_total is None:
                declared_total = total
            elif declared_total != total:
                raise DomainError(
                    "plan_sync_index_changed",
                    "A note collection changed while it was read; retry the cutover.",
                    status=409,
                    details={"work_ref": work_ref},
                )
            for raw in page.get("items") or []:
                if not isinstance(raw, Mapping):
                    raise DomainError(
                        "plan_cutover_notes_response_invalid",
                        "A note page contains a non-object row.",
                        status=502,
                        details={"work_ref": work_ref},
                    )
                note = dict(raw)
                note_ref = str(note.get("note_ref") or "")
                note_identity_ref = str(
                    note.get("identity_ref") or note.get("item_ref") or ""
                )
                if (
                    plan_node_identity_ref(note_identity_ref)
                    != plan_node_identity_ref(work_ref)
                    or note_ref in seen_note_refs
                ):
                    raise DomainError(
                        "plan_cutover_notes_response_invalid",
                        "A note page contains a duplicate or mismatched note.",
                        status=502,
                        details={"work_ref": work_ref, "note_ref": note_ref},
                    )
                seen_note_refs.add(note_ref)
                notes.append(note)
                received += 1
            cursor = str(page.get("next_cursor") or "")
            if not cursor:
                break
        else:
            raise DomainError(
                "plan_cutover_notes_too_large",
                "The note collection exceeded the bounded page count.",
                status=409,
                details={"work_ref": work_ref},
            )
        if received != expected or declared_total != expected:
            raise DomainError(
                "plan_sync_index_changed",
                "A plan item's note count changed while the cutover was verified.",
                status=409,
                details={
                    "work_ref": work_ref,
                    "expected": expected,
                    "received": received,
                    "declared_total": declared_total,
                },
            )

    final_page = _plan_index_page(args, cursor="")
    if (
        int(final_page.get("plan_revision") or 0)
        != int(index.get("plan_revision") or 0)
        or str(final_page.get("generation_token") or "") != generation_token
    ):
        raise DomainError(
            "plan_sync_index_changed",
            "The plan changed while its notes were read; retry the cutover.",
            status=409,
        )
    return {**dict(index), "notes": notes}


REFERENCE_MIGRATION_PREVIEW_SCHEMA = "problem-board.reference-migration-preview.v1"
REFERENCE_MIGRATION_RECEIPT_SCHEMA = "problem-board.reference-migration-receipt.v1"


def _board_alias_view(field: Any, worker_name: str) -> dict[str, Any]:
    """The agent's latest alias request as the board answered it (W304 U6), or empty."""

    request = field.worker_alias_request(worker_name)
    if not request:
        return {}
    result = request.get("result") if isinstance(request.get("result"), Mapping) else {}
    state = str(result.get("state") or ("sent" if request.get("sent") else "requested"))
    rules = {
        "requested": "The relay carries this name to the board on its next heartbeat.",
        "sent": "A heartbeat carried it; the board's answer arrives with a later one.",
        "applied": "The board shows this name on every card of this agent.",
        "superseded": "A later rename stands on the board (the operator's pencil, or a newer request).",
        "refused": "The board refused the name; it shows the previous one.",
    }
    view = {
        "state": state,
        "alias": str(result.get("alias") or request.get("alias") or ""),
        "requested": str(request.get("alias") or ""),
        "requested_at": str(request.get("requested_at") or ""),
        "rule": rules.get(state, ""),
    }
    if result.get("reason"):
        view["reason"] = str(result["reason"])
    return view


def _reference_mapping_request(
    args: Any,
    *,
    action: str,
    object_ref: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    request = argparse.Namespace(
        action=action,
        object_ref=object_ref,
        payload_json=json.dumps(dict(payload)),
        payload_file="",
        runtime_kind=getattr(args, "runtime_kind", ""),
        runtime_session_id=getattr(args, "runtime_session_id", ""),
        config=getattr(args, "config", None),
    )
    return _coordinate_command(request)


def _worker_item(args: Any) -> dict[str, Any]:
    result = _reference_mapping_request(
        args,
        action="project.plan.item",
        object_ref=args.project_ref,
        payload={"item_key": args.item_key},
    )
    item = result.get("object")
    if not isinstance(item, Mapping):
        raise DomainError(
            "work_item_response_invalid",
            "The work-item read returned no item.",
            status=502,
        )
    return dict(item)


def _agent_service_arguments(args: Any) -> dict[str, Any]:
    text = ""
    if getattr(args, "args_file", ""):
        text = Path(args.args_file).read_text(encoding="utf-8")
    elif getattr(args, "args_json", ""):
        text = args.args_json
    if not text.strip():
        return {}
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise DomainError("agent_service_arguments_invalid", "Arguments must be a JSON object.") from exc
    if not isinstance(value, dict):
        raise DomainError("agent_service_arguments_invalid", "Arguments must be a JSON object.")
    return value


def _write_private_result(path: Path, text: str, *, replace: bool) -> None:
    """A service result may carry private data: owner-only, never a symlink, no clobber without --replace."""

    if path.is_symlink():
        raise DomainError("agent_service_output_unsafe", "The output path is a symbolic link.", status=409)
    if path.exists() and not replace:
        raise DomainError(
            "agent_service_output_exists",
            "The output file exists; pass --replace to overwrite it.",
            status=409,
            details={"output": str(path)},
        )
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _agent_services_project(args: Any, config: Any, identity: Any, channel: Any, action: str) -> str:
    """The project whose Card a service call carries (W1098 audit), or "" for the agent's own Card.

    A multi-project agent's call carries the Card of the project it names with ``--project-ref``, else of the
    project whose folder it runs in. Outside its folder, naming none, it is refused with
    ``field_project_ref_required`` and the attended projects, as ``pb coordinate`` is: it would otherwise go out
    with the first project's Card. A single-project agent keeps its own Card. Every outcome is logged.
    """

    log = logging.getLogger(__name__)
    if not getattr(channel, "project_profiles", None):
        explicit = str(getattr(args, "project_ref", "") or "").strip()
        log.info("pb project resolved worker_name=%s source=%s project=%s action=%s", identity.worker_name,
                 "flag" if explicit else "own_card", explicit or "own", action)
        return explicit
    project = _resolve_project_ref(args, config, SharedFieldStore(config.field_root), identity, required=True)
    log.info("pb project resolved worker_name=%s source=service project=%s action=%s",
             identity.worker_name, project, action)
    return project


def _worker_agent_services(args: Any) -> dict[str, Any]:
    """W918: list, describe or call a service this worker's Card allows.

    The request goes through this worker's relay channel, which holds the Card
    session and asks Connection Hub's delegated gateway with the Card's own
    bearer. The Card, its project Card and the External MCP switch decide.
    """

    from .agent_services import CALL_ACTION, DESCRIBE_ACTION, LIST_ACTION

    command = args.worker_command
    if command == "services":
        action, payload = LIST_ACTION, {}
    elif command == "service-describe":
        action, payload = DESCRIBE_ACTION, {"name": str(args.name or "")}
    else:
        invocation_id = str(getattr(args, "invocation_id", "") or "").strip() or new_id("svc")
        action = CALL_ACTION
        payload = {
            "name": str(args.name or ""),
            "arguments": _agent_service_arguments(args),
            "invocation_id": invocation_id,
        }
    identity = _identity(args)
    path = resolve_host_config_path(getattr(args, "config", None))
    config = HostRelayConfig.load(path)
    channel = config.worker(identity)
    if channel is None:
        raise DomainError(
            "work_worker_channel_missing",
            "This session has no worker relay channel; run pb worker listen first.",
            status=409,
            details={"worker_name": identity.worker_name},
        )
    _raise_if_channel_not_usable(path, channel)
    _raise_if_channel_reconnecting(path, channel.worker_name)
    queue = CoordinateQueue(config.field_root)
    request_id = new_id("agent-services")
    card_project_ref = _agent_services_project(args, config, identity, channel, action)
    queue.submit(
        worker_name=channel.worker_name,
        worker_identity=channel.worker_identity,
        runtime_kind=channel.runtime_kind,
        runtime_session_id=channel.runtime_session_id,
        action=action,
        object_ref="",
        payload=payload,
        timeout_seconds=DEFAULT_COORDINATE_TIMEOUT_SECONDS,
        request_id=request_id,
        **({"card_project_ref": card_project_ref} if card_project_ref else {}),
    )
    response = _await_coordinate_response(
        queue, path, worker_name=channel.worker_name, request_id=request_id,
        timeout_seconds=DEFAULT_COORDINATE_TIMEOUT_SECONDS,
    )
    if not bool(response.get("ok")):
        error = response.get("error") if isinstance(response.get("error"), Mapping) else {}
        details = dict(error.get("details")) if isinstance(error.get("details"), Mapping) else {}
        if action == CALL_ACTION:
            details.setdefault("invocation_id", payload["invocation_id"])
        raise DomainError(
            str(error.get("code") or "work_agent_services_failed"),
            str(error.get("message") or "The worker relay could not reach the service."),
            status=int(error.get("status") or 502),
            details=details,
        )
    result = response.get("result")
    result = dict(result) if isinstance(result, Mapping) else {}
    output = str(getattr(args, "output", "") or "")
    if action == CALL_ACTION and output:
        _write_private_result(
            Path(output),
            json.dumps(result.get("result"), ensure_ascii=False, indent=2),
            replace=bool(getattr(args, "replace", False)),
        )
        result = {**{key: value for key, value in result.items() if key != "result"}, "output": output}
    return {"operation": f"agent_services.{command}", **result}


def _worker_item_attach(args: Any) -> dict[str, Any]:
    from .relay import _http_upload

    source = Path(args.file).expanduser().resolve(strict=True)
    if not source.is_file():
        raise DomainError("work_attachment_file_invalid", "The attachment path is not a file.")
    item = _worker_item(args)
    data = source.read_bytes()
    # A text attachment is read by people too: a template slot left in it is
    # the same defect as one in a mail body, and it is refused the same way.
    try:
        refuse_unresolved_slots(data.decode("utf-8"), argument="--file")
    except UnicodeDecodeError:
        pass
    import mimetypes

    from ..contract.mail_attachments import attachment_kind, kind_limit_bytes

    mime = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
    # W475: the platform refuses a text file over 10 MiB and an SVG over
    # 2 MiB at upload; say so before a slot is taken.
    kind = attachment_kind(data, mime=mime)
    kind_limit = kind_limit_bytes(kind)
    if len(data) > kind_limit:
        raise DomainError(
            "work_attachment_too_large",
            f"The platform accepts {kind} attachments up to {kind_limit} bytes.",
            details={"maximum_bytes": kind_limit, "content_bytes": len(data), "kind": kind},
        )
    # W479: the operation belongs to the project (its declared shape); the
    # service mints the slot for this worker either way, so naming the project
    # passes the shape check without widening anything.
    slot_result = _reference_mapping_request(
        args,
        action="attachment.request_upload",
        object_ref=args.project_ref,
        payload={"filename": source.name},
    )
    slot = slot_result.get("object")
    if not isinstance(slot, Mapping):
        raise DomainError("work_attachment_upload_response_invalid", "No upload slot was returned.", status=502)
    maximum = int(slot.get("max_bytes") or 0)
    if maximum and len(data) > maximum:
        raise DomainError(
            "work_attachment_too_large",
            "The file exceeds the upload slot limit.",
            details={"maximum_bytes": maximum, "content_bytes": len(data)},
        )
    upload_url = str(slot.get("upload_url") or "")
    staged_ref = str(slot.get("staged_ref") or "")
    if not upload_url or not staged_ref:
        raise DomainError("work_attachment_upload_response_invalid", "The upload slot is incomplete.", status=502)
    asyncio.run(_http_upload(upload_url, data, mime))
    refs = [str(ref) for ref in item.get("attachment_refs") or []]
    updated = _reference_mapping_request(
        args,
        action="plan.item.update",
        object_ref=args.project_ref,
        payload={
            "work_ref": item["item_ref"],
            "expected_revision": item["revision"],
            "changes": {"attachment_refs": [*refs, staged_ref]},
            "idempotency_key": new_id("item-attach"),
        },
    )
    changed = updated.get("object")
    if not isinstance(changed, Mapping):
        raise DomainError("work_item_response_invalid", "The work-item update returned no item.", status=502)
    added = [str(ref) for ref in changed.get("attachment_refs") or [] if str(ref) not in refs]
    return {
        "project_ref": args.project_ref,
        "item_key": args.item_key,
        "item_ref": changed.get("item_ref"),
        "attachment_count": changed.get("attachment_count"),
        "file_ref": added[0] if len(added) == 1 else "",
        "content_hash": hashlib.sha256(data).hexdigest(),
        "content_bytes": len(data),
    }


def _worker_project_import(args: Any) -> dict[str, Any]:
    """Import an export archive into an empty project (W908 D3).

    Begin a chunked upload, post each part to the signed part link the board returns, seal the upload, start
    the import, and with --wait follow its state. The same --client-key resumes the same upload and import, so a
    lost reply or an interrupted upload is retried safely; without one, a key is derived from the file's hash.
    """

    source = Path(args.file).expanduser().resolve(strict=True)
    if not source.is_file():
        raise DomainError("work_import_file_invalid", "The archive path is not a file.")
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    client_key = str(args.client_key or f"pb-import-{digest[:24]}")
    begun = _reference_mapping_request(
        args, action="project.import.upload.begin", object_ref=args.project_ref,
        payload={"total_bytes": len(data), "archive_sha256": digest, "client_key": client_key},
    ).get("object")
    if not isinstance(begun, Mapping) or not begun.get("upload_id"):
        raise DomainError("work_import_upload_response_invalid", "No upload was returned.", status=502)
    upload_id = str(begun["upload_id"])
    if not begun.get("sealed"):
        part_url = str(begun.get("part_url") or "")
        if not part_url:
            raise DomainError("work_import_upload_response_invalid", "No part link was returned.", status=502)
        size = int(begun.get("part_bytes") or 0)
        count = int(begun.get("part_count") or 0)
        if size <= 0 or count != -(-len(data) // size):
            raise DomainError("work_import_upload_response_invalid", "The upload's parts do not fit the file.",
                              status=502)
        asyncio.run(_upload_import_parts(part_url, data, size, count))
        sealed = _reference_mapping_request(
            args, action="project.import.upload.seal", object_ref=args.project_ref, payload={"upload_id": upload_id},
        ).get("object")
        if not isinstance(sealed, Mapping) or not sealed.get("sealed"):
            raise DomainError("work_import_upload_response_invalid", "The upload was not sealed.", status=502)
    started = _start_import(args, upload_id, client_key)
    if not isinstance(started, Mapping) or not started.get("import_id"):
        raise DomainError("work_import_response_invalid", "The import did not start.", status=502)
    result = {"project_ref": args.project_ref, "upload_id": upload_id, "import_id": started["import_id"],
              "state": started.get("state"), "archive_sha256": digest, "archive_bytes": len(data)}
    if args.wait:
        result.update(_wait_for_import(args, str(started["import_id"])))
    return result


def _start_import(args: Any, upload_id: str, client_key: str) -> Any:
    """Start the import; while another import holds the board's import turn the board answers work_import_busy,
    and the start is retried with the same client key (the same start) until it gets its turn (10 minutes)."""

    deadline = time.monotonic() + IMPORT_BUSY_WAIT_SECONDS
    while True:
        try:
            return _reference_mapping_request(
                args, action="project.import", object_ref=args.project_ref,
                payload={"upload_id": upload_id, "client_key": client_key},
            ).get("object")
        except DomainError as exc:
            if exc.code != "work_import_busy" or time.monotonic() > deadline:
                raise
            wait = (exc.details or {}).get("retry_after_seconds") if isinstance(exc.details, Mapping) else None
            time.sleep(max(1.0, min(60.0, float(wait or 10))))


IMPORT_BUSY_WAIT_SECONDS = 600


async def _upload_import_parts(part_url: str, data: bytes, size: int, count: int) -> None:
    """Every part over one connection, each retried a few times on a transient failure."""

    import aiohttp

    separator = "&" if "?" in part_url else "?"
    async with aiohttp.ClientSession() as session:
        for index in range(count):
            chunk = data[index * size:(index + 1) * size]
            url = f"{part_url}{separator}index={index}&sha256={hashlib.sha256(chunk).hexdigest()}"
            for attempt in range(4):
                async with session.post(url, data=chunk,
                                        headers={"Content-Type": "application/octet-stream"}) as response:
                    if response.status < 300:
                        break
                    body = (await response.content.read(4096)).decode("utf-8", "replace")
                    if response.status < 500 and response.status != 429:
                        raise DomainError("work_import_part_refused", "The board refused an archive part.",
                                          status=response.status, details={"index": index, "answer": body[:500]})
                if attempt == 3:
                    raise DomainError("work_import_part_failed", "An archive part could not be uploaded.",
                                      status=503, details={"index": index})
                await asyncio.sleep(2 ** attempt)


_IMPORT_RUNNING_STATES = ("admitted", "files_written", "failing")


def _wait_for_import(args: Any, import_id: str) -> dict[str, str]:
    """Follow this import (project.import.get with its id) every five seconds until its own state is final:
    committed or failed, with the error code (30 minutes at most, then its current state)."""

    deadline = time.monotonic() + 1800
    while True:
        status = _reference_mapping_request(
            args, action="project.import.get", object_ref=args.project_ref, payload={"import_id": import_id},
        ).get("object") or {}
        own = status.get("import") if isinstance(status.get("import"), Mapping) else {}
        state = str(own.get("state") or "")
        if state and state not in _IMPORT_RUNNING_STATES:
            return {"state": state, "error": str(own.get("error") or "")}
        if time.monotonic() > deadline:
            return {"state": state or "running", "error": ""}
        time.sleep(5)


# The text an item carries for whoever works on or reviews it.
_ITEM_READ_FIELDS = ("title", "summary", "description", "acceptance", "result", "blocked_reason",
                     "cancel_reason", "review")
# Identity and ownership printed with every item read, so the text is tied to
# the exact revision it was read at.
_ITEM_READ_IDENTITY = ("item_key", "status", "identity_ref", "item_ref", "revision", "updated_at",
                       "assignee", "acting_assignee", "reviewer")
# The attachment fields an item read returns: names and identity only. Any
# other field (a download URL or path, or one added later) is never returned.
_ATTACHMENT_SAFE_FIELDS = ("filename", "file_ref", "mime", "size", "sha256")


def _worker_item_read(args: Any) -> dict[str, Any]:
    """One item's text fields whole, at one revision, safe to print (W563).

    The brief item view clips long prose, and the JSON item read can carry a
    working download link per attachment, so a reviewer whose scope was
    clipped had no safe way to read it and waited for someone to quote it
    (W459). This read returns the requested text fields complete, the item's
    identity and revision, the assignment's ownership coordinates and the
    attachment names and refs without any link. Notes and history are not
    fetched.
    """

    item = _worker_item(args)
    item = item.get("item") if isinstance(item.get("item"), Mapping) else item
    wanted = list(dict.fromkeys(args.field or _ITEM_READ_FIELDS))
    result: dict[str, Any] = {
        "schema": "problem-board.item-read.v1",
        "project_ref": args.project_ref,
        **{key: item.get(key) for key in _ITEM_READ_IDENTITY if key in item},
        "fields": {key: item.get(key) for key in wanted if key in item},
    }
    assignment = item.get("assignment")
    if isinstance(assignment, Mapping):
        result["assignment"] = {
            key: assignment.get(key)
            for key in ("assignment_ref", "ownership_version", "state", "worker_name")
            if key in assignment
        }
    entries = [entry for entry in item.get("attachments") or [] if isinstance(entry, Mapping)]
    result["attachment_count"] = len(entries)
    # A narrow read (--field) names the count; the files are paged by
    # item-attachment-list (review of e35c5800). The whole read lists them.
    result["attachments"] = [] if args.field else [
        {key: entry[key] for key in _ATTACHMENT_SAFE_FIELDS if key in entry} for entry in entries
    ]
    result["note_count"] = item.get("note_count", 0)
    return result


_INBOX_DEFAULT = 20
_INBOX_MAXIMUM = 100
# Mail that asks the receiver to act, ahead of mail that only informs.
_ACTION_MAIL_KINDS = frozenset({
    "question", "decision", "request", "blocked", "delivery_failed", "assign", "reply",
})


def _inbox_class(header: Mapping[str, Any]) -> int:
    if header.get("operator"):
        return 0
    if header.get("expected_reaction") == "acknowledge_only":
        return 2
    return 1 if header.get("kind") in _ACTION_MAIL_KINDS else 2


def _worker_inbox(field: Any, identity: Any, args: Any) -> dict[str, Any]:
    """What is waiting, as headers: operator mail, then action, then information (W563).

    Within a class the newest comes first, so a new decision thread is found
    behind any backlog. Nothing is leased or settled here; the listed ref is
    received with `pb worker receive --message-ref`, and ordinary receive still
    delivers the oldest current mail first; mail a backlog mark set aside is
    flagged and received with `--backlog`.
    """

    if getattr(args, "message_ref", ""):
        if getattr(args, "cursor", "") or args.kind or args.sender or args.since:
            raise DomainError("field_inbox_selection_invalid", "An exact inspection takes no paging or filters.")
        return {"schema": "problem-board.worker-mail-preview.v1",
                "message": field.preview_worker_mail(identity.worker_name, args.message_ref),
                "inspection_only": True}
    if not 1 <= args.limit <= _INBOX_MAXIMUM:
        raise DomainError("field_inbox_limit_invalid", f"--limit must be between 1 and {_INBOX_MAXIMUM}.")
    from .io import parse_utc

    since = parse_utc(args.since).isoformat() if args.since else ""
    headers = field.pending_mail_headers(identity.worker_name)
    from .return_reconciliation import ReturnReconciliation
    census = ReturnReconciliation(field, identity.worker_name).census_headers()
    all_headers = {h["message_ref"]: h for h in headers}
    all_headers.update({h["message_ref"]: h for h in census})
    by_kind: dict[str, int] = {}
    for header in headers:
        by_kind[header["kind"] or "-"] = by_kind.get(header["kind"] or "-", 0) + 1
    selected = [
        header for header in all_headers.values()
        if (not args.kind or header["kind"] in args.kind)
        and (not args.sender or header["sender"] == args.sender)
        and (not since or (header["created_at"] and parse_utc(header["created_at"]).isoformat() >= since))
    ]
    from ..contract.scoped_collection import ScopedKeysetCursor, CollectionError
    def key(header):
        return (_inbox_class(header), -parse_utc(header["created_at"]).timestamp(), header["message_ref"])
    selected.sort(key=key)
    cursor = ScopedKeysetCursor(scope={"worker": identity.worker_name, "session": getattr(identity, "runtime_session_id", "")},
                               query={"kind": sorted(args.kind or []), "sender": args.sender or "", "since": since},
                               key_fields=("priority", "created_at_descending", "message_ref"))
    try:
        after = cursor.decode(args.cursor) if getattr(args, "cursor", "") else None
    except CollectionError as exc:
        raise DomainError("field_inbox_cursor_invalid", str(exc)) from exc
    remaining = [h for h in selected if after is None or key(h) > after]
    page = remaining[:args.limit]
    return {
        "schema": "problem-board.worker-inbox.v1",
        "worker": identity.worker_name,
        "pending": len(headers),
        "census_count": len(census),
        "backlog": sum(1 for header in headers if header.get("backlog")),
        "pending_by_kind": dict(sorted(by_kind.items())),
        "matched": len(selected),
        "returned": len(page),
        "classes": {
            "operator": sum(1 for header in selected if _inbox_class(header) == 0),
            "action": sum(1 for header in selected if _inbox_class(header) == 1),
            "information": sum(1 for header in selected if _inbox_class(header) == 2),
        },
        "headers": page,
        "next_cursor": cursor.encode(key(page[-1])) if len(remaining) > len(page) and page else None,
    }


def _fresh_return_coordinator(args, field):
    """Use this session's governed read; stale local presence is not authority."""
    request = argparse.Namespace(**vars(args))
    request.action = "project.coordinator.get"
    request.object_ref = args.project_ref
    request.payload_json = "{}"
    request.payload_file = ""
    request.route = "relay"
    result = _coordinate_command(request)
    coordinator = result["object"]
    field.sync_project_coordinator(parse_ref(args.project_ref).object_id, coordinator)
    return coordinator



def _worker_inbox_retire(field: Any, identity: Any, args: Any) -> dict[str, Any]:
    """Retire superseded board notices from this worker's own mail (W563).

    Without --apply this is the dry run: it changes nothing, writes the full
    selection with per-message evidence and every exclusion to a file for
    review, and prints counts and the selection digest. With --apply, the
    reviewed digest and the approval ref are required; the plan is recomputed
    and, when its digest differs, nothing is settled. Coordinator decision
    2026-10-05 21:19Z: only typed board notices with supersession evidence,
    never by age or kind alone.
    """

    from .inbox_retire import plan_retirement, settlement_summary

    items: dict[tuple[str, str], Any] = {}

    def read_item(project_ref: str, identity_ref: str) -> Mapping[str, Any] | None:
        if not project_ref:
            return None
        result = _reference_mapping_request(
            args, action="project.plan.item", object_ref=project_ref, payload={"work_ref": identity_ref},
        )
        item = result.get("object")
        item = item.get("item") if isinstance(item, Mapping) and isinstance(item.get("item"), Mapping) else item
        if not isinstance(item, Mapping):
            return None
        # Only the keys the read returned: a missing key is not an empty value.
        return {key: item[key] for key in ("status", "assignee", "reviewer", "revision") if key in item}

    plan = plan_retirement(field.retirement_rows(identity.worker_name), read_item=read_item)
    worker = field.read_worker(identity.worker_name)
    stable_name = str(worker.get("worker_name") or identity.worker_name)
    folder = field.control / "inbox-retire" / stable_name
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    retirement_id = f"retire_{plan['digest'][:16]}"
    selection_path = folder / f"{retirement_id}.json"
    selection_path.write_text(json.dumps(plan, indent=1, sort_keys=True), encoding="utf-8")
    by_type: dict[str, int] = {}
    for entry in plan["selected"]:
        by_type[entry["type"]] = by_type.get(entry["type"], 0) + 1
    by_reason: dict[str, int] = {}
    for entry in plan["excluded"]:
        by_reason[entry["reason"]] = by_reason.get(entry["reason"], 0) + 1
    result: dict[str, Any] = {
        "schema": "problem-board.worker-inbox-retire.v1",
        "worker": stable_name,
        "mode": "apply" if args.apply else "dry_run",
        "digest": plan["digest"],
        "retirement_id": retirement_id,
        "selection_file": str(selection_path),
        "selected": len(plan["selected"]),
        "selected_by_type": dict(sorted(by_type.items())),
        "excluded": len(plan["excluded"]),
        "excluded_by_reason": dict(sorted(by_reason.items())),
    }
    if not args.apply:
        result["next"] = (
            "Have the selection file reviewed, then run with --apply --digest <digest> "
            "--approval-ref <the approval's ref>."
        )
        return result
    if not args.digest or not args.approval_ref:
        raise DomainError(
            "field_inbox_retire_approval_required",
            "Apply needs the reviewed dry run's --digest and the --approval-ref that approved it.",
        )
    receipt_path = folder / f"receipt_{args.digest[:16]}.json"
    if receipt_path.exists():
        return {**result, "state": "already_applied", "receipt": json.loads(receipt_path.read_text(encoding="utf-8"))}
    if args.digest != plan["digest"]:
        raise DomainError(
            "field_inbox_retire_selection_changed",
            "The selection changed after the reviewed dry run; nothing was retired. Run the dry run again.",
            status=409,
            details={"reviewed_digest": args.digest, "current_digest": plan["digest"]},
        )
    settled = field.retire_mail(
        stable_name,
        lease_owner=str(worker.get("runtime_session_id") or identity.runtime_session_id),
        approved={entry["message_ref"]: entry["content_hash"] for entry in plan["selected"]},
        summaries={
            entry["message_ref"]: settlement_summary(entry, retirement_id, args.approval_ref)
            for entry in plan["selected"]
        },
    )
    receipt = {
        "retirement_id": retirement_id,
        "digest": plan["digest"],
        "approval_ref": args.approval_ref,
        "settled": len(settled),
        "selection_file": str(selection_path),
        "applied_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    receipt_path.write_text(json.dumps(receipt, indent=1, sort_keys=True), encoding="utf-8")
    return {**result, "state": "applied", "receipt": receipt}

# Pages of 100 notes searched for one note ref before the read gives up.
_NOTE_READ_PAGES = 20


def _worker_note_read(args: Any) -> dict[str, Any]:
    """One note's text whole, found by its ref, with nothing else (W563).

    The notes brief previews each note, and the JSON notes page carries the
    item, whose attachments can hold download links; a coordinator could not
    read a clipped questions note safely and asked for it to be quoted. This
    pages the item's notes until it finds the ref and returns only that note.
    """

    cursor = ""
    for _page in range(_NOTE_READ_PAGES):
        payload: dict[str, Any] = {"item_key": args.item_key, "limit": 100}
        if cursor:
            payload["cursor"] = cursor
        response = _reference_mapping_request(
            args, action="plan.notes.list", object_ref=args.project_ref, payload=payload,
        )
        page = response.get("object") if isinstance(response.get("object"), Mapping) else {}
        for note in page.get("items") or []:
            if not isinstance(note, Mapping):
                continue
            if args.note_ref in {str(note.get("note_ref") or ""), str(note.get("note_id") or "")}:
                return {
                    "schema": "problem-board.note-read.v1",
                    "project_ref": args.project_ref,
                    "item_key": args.item_key,
                    **{key: note.get(key) for key in ("note_ref", "note_id", "ordinal", "author", "author_label",
                                                       "created_at", "available") if key in note},
                    "text": str(note.get("text") or ""),
                }
        cursor = str(page.get("next_cursor") or "")
        if not cursor:
            break
    raise DomainError(
        "work_note_not_found",
        "No note with this ref was found on the item.",
        status=404,
        details={"item_key": args.item_key, "note_ref": args.note_ref},
    )


_ATTACHMENT_LIST_DEFAULT = 20
_ATTACHMENT_LIST_MAXIMUM = 100


EXPERIMENT_PROGRAM_TIMEOUT_SECONDS = 120


def _experiment_program(root: str, by: str) -> Callable[[Sequence[str]], Any]:
    """Run the installed PM Center ``experiment`` program (pm-center) on one run's artifact root (W1067 b).

    Its output is untrusted for diagnostics: a failure is reported by command and exit status only, never by what
    the program printed.
    """

    from .knowledge_install import resolve

    install = resolve()

    def run(arguments: Sequence[str]) -> Any:
        command = str(arguments[0]) if arguments else ""
        try:
            completed = subprocess.run(
                [install.experiment, "--root", root, "--package-root", install.package_root, "--by", by, *arguments],
                capture_output=True, text=True, timeout=EXPERIMENT_PROGRAM_TIMEOUT_SECONDS, check=False,
            )
        except subprocess.TimeoutExpired:
            # The exception's text carries the argument vector, which can hold a reply's free-text reason.
            raise DomainError(
                "work_relay_experiment_program_timeout",
                f"experiment {command} did not finish within {EXPERIMENT_PROGRAM_TIMEOUT_SECONDS} seconds.",
                status=504, details={"command": command, "timeout_seconds": EXPERIMENT_PROGRAM_TIMEOUT_SECONDS},
            ) from None
        except OSError as error:
            raise DomainError(
                "work_relay_experiment_program_failed", f"experiment {command} could not be started.", status=502,
                details={"command": command, "error": type(error).__name__},
            ) from None
        if completed.returncode != 0:
            raise DomainError(
                "work_relay_experiment_program_failed",
                f"experiment {command} exited with status {completed.returncode}; run it in a terminal to see why.",
                status=502,
                details={"command": command, "exit_status": completed.returncode},
            )
        try:
            return json.loads(completed.stdout or "{}")
        except json.JSONDecodeError:
            raise DomainError(
                "work_relay_experiment_program_output", f"experiment {command} printed no JSON.", status=502,
                details={"command": command},
            ) from None

    return run


def _leased_json_attachment(
    field: SharedFieldStore, project_id: str, identity: Any, message: Mapping[str, Any], message_ref: str,
    lease_id: str, *, what: str,
) -> Any:
    from .mail_attachments import stored_attachment_manifest

    files = [a for a in stored_attachment_manifest(message) if str(a.get("filename") or "").endswith(".json")]
    if len(files) != 1:
        raise DomainError(
            "work_relay_experiment_reply_invalid" if what == "reply" else "work_relay_experiment_request_invalid",
            f"An experiment {what} mail attaches exactly one JSON file.", status=422,
            details={"json_attachments": len(files)},
        )
    read = field.read_worker_mail_attachment(
        project_id, worker_name=identity.worker_name, message_ref=message_ref, lease_id=lease_id,
        lease_owner=identity.runtime_session_id, file_ref=str(files[0].get("file_ref") or ""),
    )
    try:
        return json.loads(Path(read["attachment"]["local_path"]).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise DomainError(
            "work_relay_experiment_reply_invalid" if what == "reply" else "work_relay_experiment_request_invalid",
            f"The attached {what} is not JSON.", status=422,
        ) from None


def _application_payload(message: Mapping[str, Any]) -> Mapping[str, Any]:
    """The sender's own payload of a delivered mail: ``materialize_control`` keeps it under ``payload.payload``."""

    envelope = message.get("payload") if isinstance(message.get("payload"), Mapping) else {}
    inner = envelope.get("payload")
    return inner if isinstance(inner, Mapping) else {}


def _source_ref(message: Mapping[str, Any]) -> str:
    payload = message.get("payload") if isinstance(message.get("payload"), Mapping) else {}
    route = message.get("admitted_mail_route") if isinstance(message.get("admitted_mail_route"), Mapping) else {}
    return str(payload.get("source_message_ref") or route.get("source_message_ref") or "")


EXPERIMENT_RELAY_LOG_FILENAME = "experiment-relay.log"
_EXPERIMENT_LOGGERS = (__name__, "project_board.client.experiment_relay")


_SAFE_MESSAGE_REF = re.compile(r"^work:mail:[A-Za-z0-9][A-Za-z0-9:._-]{0,250}$")


def _safe_message_ref(value: Any) -> str:
    """A message ref fit for a log line: itself when it has the board's shape, else a fixed placeholder."""

    text = str(value or "").strip()
    if not text:
        return ""
    return text if _SAFE_MESSAGE_REF.match(text) else "(invalid)"


def _experiment_reason(error: DomainError) -> str:
    """The fixed sentence logged for a refusal: the experiment module's own fixed message, else a generic one."""

    if str(error.code or "").startswith("work_relay_experiment_"):
        return str(error)
    return "The command was refused; nothing was written."


def _worker_experiment_relay(
    args: Any, *, path: Any, channel: Any, field: SharedFieldStore, identity: Any, project_id: str,
    program: Callable[[Sequence[str]], Any] | None = None,
) -> dict[str, Any]:
    """W1067 (b): the send pass, or the write-back of one leased reply. See ``experiment_relay``.

    Every decision is logged by the command itself, to ``logs/experiment-relay.log`` beside the host config (bounded
    and rotated like the relay's own log, which only the relay process writes), whatever the caller configured. A
    refusal that leaves the command is logged here with its code, step and safe ids unless its path logged it.
    """

    from . import relay_logging

    handler = None
    loggers = [logging.getLogger(name) for name in _EXPERIMENT_LOGGERS]
    levels = [logger.level for logger in loggers]
    if path:
        handler = relay_logging.rotating_relay_handler(
            relay_logging.relay_log_path(path).with_name(EXPERIMENT_RELAY_LOG_FILENAME))
        for logger in loggers:
            logger.addHandler(handler)
            if logger.getEffectiveLevel() > logging.INFO:
                logger.setLevel(logging.INFO)
    message_ref = str(getattr(args, "message_ref", "") or "").strip()
    try:
        return _experiment_relay_command(args, path=path, channel=channel, field=field, identity=identity,
                                         project_id=project_id, program=program)
    except DomainError as refused:
        if not getattr(refused, "experiment_logged", False):
            logging.getLogger(__name__).info(
                'experiment %s refused code=%s step=%s project=%s worker=%s message=%s reason="%s"',
                "write-back" if message_ref else "send pass", refused.code,
                "experiment.write_back" if message_ref else "experiment.send", project_id,
                identity.worker_name, _safe_message_ref(message_ref), _experiment_reason(refused))
        raise
    finally:
        if handler is not None:
            for logger, level in zip(loggers, levels):
                logger.removeHandler(handler)
                logger.setLevel(level)
            handler.close()


def _experiment_relay_command(
    args: Any, *, path: Any, channel: Any, field: SharedFieldStore, identity: Any, project_id: str,
    program: Callable[[Sequence[str]], Any] | None = None,
) -> dict[str, Any]:

    import hashlib
    import tempfile

    from . import experiment_relay as relay

    if not project_id:
        raise DomainError("work_relay_experiment_project_required", "experiment-relay needs --project-ref.")
    root = str(Path(args.root).expanduser().resolve())
    program = program or _experiment_program(root, identity.worker_name)
    me = identity.worker_name

    def admission(request: Mapping[str, Any]) -> dict[str, Any]:
        return field.mail_admission(project_id, sender=me, idempotency_key=relay.idempotency_key(request)) or {}

    message_ref = str(args.message_ref or "").strip()
    if not message_ref:
        # The channel is checked once for the pass: a channel or host failure stops the pass, while a refusal of
        # one request (its recipient, its admission) is reported for that request and the pass goes on.
        if channel is not None:
            _raise_if_channel_not_usable(path, channel, sending=True, idempotency_key="experiment-relay")
            _raise_if_send_channel_reconnecting(path, me, idempotency_key="experiment-relay")
        sends = _ExperimentSends(field, project_id, me)

        def send(request, subject, body, key, attachment):
            recipient = str(field.resolve_mail_recipient(project_id, str(request["to"]))["worker_name"])
            with tempfile.TemporaryDirectory(prefix="pb-exp-") as folder:
                file = Path(folder) / f"{request['kind']}-{request['correlation']}.json"
                file.write_text(attachment, encoding="utf-8")
                queued = field.enqueue_remote_mail(
                    project_id, sender=me, recipient=recipient, kind="request",
                    subject=subject, body=body, payload={}, correlation_id=str(request["correlation"]),
                    idempotency_key=key, attachments=[{"path": str(file)}],
                )
            sends.record(key, str(queued.get("outbox_id") or ""))
            return queued

        admitted = lambda key: field.mail_admission(project_id, sender=me, idempotency_key=key) is not None  # noqa: E731
        return {"schema": "problem-board.worker.experiment-relay.v1", "pass": "send",
                **relay.send_pass(program, send, admitted=admitted, held=sends.held,
                                  context={"project": project_id, "worker": me})}
    if not str(args.lease_id or "").strip():
        raise DomainError("work_relay_experiment_lease_required", "--message-ref needs its --lease-id.")
    message = field.read_worker_mail_lease(
        project_id, worker_name=me, message_ref=message_ref, lease_id=args.lease_id,
        lease_owner=identity.runtime_session_id,
    )
    envelope = {"kind": message.get("kind"), "sender": message.get("sender"),
                "correlation_id": message.get("correlation_id"),
                "request_ref": _application_payload(message).get(relay.REQUEST_REF_FIELD)}
    # The envelope binds the reply to the request this agent sent before its attachment is read.
    request = relay.bind_reply(program, envelope, sent_ref=lambda r: str(admission(r).get("message_ref") or ""))
    log = logging.getLogger(__name__)

    def decided(outcome: str, code: str, correlation: str, reason: str, *, step: str = "experiment.write_back") -> None:
        # Every write-back decision logs its code, step, safe ids and the fixed reason the answer shows; never
        # receipt fields, reply text or the package's output.
        log.info('experiment write-back %s code=%s step=%s project=%s worker=%s message=%s correlation=%s reason="%s"',
                 outcome, code, step, project_id, me, _safe_message_ref(message_ref), correlation, reason)

    if request is None:
        code = "work_relay_experiment_reply_without_open_request"
        reason = "no open request with this correlation: the run holds its reply already"
        decided("skipped", code, relay.safe_correlation(envelope.get("correlation_id")), reason)
        return {"schema": "problem-board.worker.experiment-relay.v1", "pass": "write-back",
                "message_ref": message_ref, "state": "skipped", "code": code,
                "reason": reason,
                "instruction": "Settle this lease; nothing was written."}
    reply = _leased_json_attachment(field, project_id, identity, message, message_ref, args.lease_id, what="reply")
    with tempfile.TemporaryDirectory(prefix="pb-exp-") as folder:
        def write_receipt(receipt):
            file = Path(folder) / "receipt.json"
            file.write_text(json.dumps(receipt), encoding="utf-8")
            return str(file)

        try:
            result = relay.apply_reply(program, request, reply, write_receipt=write_receipt)
        except DomainError as refused:
            if refused.code.startswith("work_relay_experiment_program_"):
                # The package failed, timed out or could not start: no proof it refused the reply, nor that it did
                # not store it. Reconcile before saying anything: written if the request is no longer open;
                # otherwise the failure stands, the ops agent is not told to correct anything, and this lease stays
                # for a later try.
                # The request leaving the open list is not proof: another valid reply may have won. Only the
                # package's stored reply decides: this reply (written), another one (already answered), or none
                # readable (the original error stands).
                stored = _stored_ops_reply(root, request)
                if stored is None:
                    decided("left for a later try", refused.code, str(request["correlation"]),
                            _experiment_reason(refused), step="experiment.write_back.reconcile")
                    refused.experiment_logged = True
                    raise refused from None
                clean = relay.checked_reply(request, reply)
                same = stored.get("kind") == clean["kind"] and all(
                    stored.get(name) == clean[name] for name in ("receipt", "reason") if name in clean)
                code = ("work_relay_experiment_reply_reconciled_written" if same
                        else "work_relay_experiment_reply_already_answered")
                reason = ("The package stored this reply before it failed." if same else
                          "The package holds another reply for this request.")
                decided("reconciled", code, str(request["correlation"]), reason,
                        step="experiment.write_back.reconcile")
                return {"schema": "problem-board.worker.experiment-relay.v1", "pass": "write-back",
                        "message_ref": message_ref, "state": "written" if same else "already_answered",
                        "code": code, "reason": reason,
                        "reconciled": True, "correlation": str(request["correlation"]),
                        "request_kind": str(request["kind"]),
                        **({} if same else {"stored_kind": str(stored.get("kind") or "")}),
                        "instruction": ("Settle this lease now; the run holds this reply." if same else
                                        "Settle this lease; the run holds another reply for this request.")}
            # The bound ops agent is told why (a fixed code, and sanitized paths for a secret), once per reply mail.
            # The request stays open, so a corrected reply (a new send, by its content) can still be written.
            fields = list((refused.details or {}).get("fields") or []) if refused.code == relay.SECRET_CODE else []
            what = (
                "these fields carry or name a secret: " + ", ".join(fields)
                + ". A receipt names references only (the host, the instance id, URLs, the path of a secret file "
                "you keep, secret names)"
                if fields else f"it was refused with {refused.code}"
            )
            told = field.enqueue_remote_mail(
                project_id, sender=me, recipient=str(request["to"]).lower(), kind="reply",
                subject=f"Refused: {relay.reply_subject(request, 'reply')}",
                body=(
                    f"Your reply was not written to the run: {what}. Send a corrected reply with "
                    "pb worker experiment-reply; the request is still open."
                ),
                payload={}, correlation_id=str(request["correlation"]), reply_to=message_ref,
                idempotency_key="exp-refused-" + hashlib.sha256(message_ref.encode("utf-8")).hexdigest()[:32],
            )
            decided("refused, sender told", refused.code, str(request["correlation"]), _experiment_reason(refused))
            told_error = DomainError(
                refused.code, str(refused), status=422,
                details={**(refused.details or {}), "told": str(told.get("message_ref") or "")},
            )
            told_error.experiment_logged = True
            raise told_error from None
    code, reason = "work_relay_experiment_reply_written", "The run holds this reply."
    decided("written", code, str(request["correlation"]), reason)
    return {"schema": "problem-board.worker.experiment-relay.v1", "pass": "write-back",
            "message_ref": message_ref, **result, "code": code, "reason": reason,
            "instruction": "Settle this lease now; the run holds the reply."}


def _stored_ops_reply(root: str, request: Mapping[str, Any]) -> dict[str, Any] | None:
    """The reply the package stored for this request, validated as the package itself would, or None.

    Read only to reconcile an uncertain package write. Only the exact scoped record counts: the runner keeps a
    request's reply at ``asks/<its experiment, the plan scope>/provision/<correlation>.reply.json``
    (runner/opsagent.go, ``StoreRelay.Reply``). Every path part must be a real folder or file (no symlink), the file
    regular and at most 1 MiB, the record of schema ``project-mgmt.provision-reply/v1`` with this exact correlation,
    and a kind and body valid for this request. Anything else is no proof (None), so the original error stands.
    """

    import stat as stat_module

    from . import experiment_relay as relay

    scope = str(request.get("experiment") or "")
    correlation = str(request.get("correlation") or "")
    if not relay._SAFE_ID.match(scope) or not relay._SAFE_ID.match(correlation):
        return None
    limit = 1024 * 1024
    # Opened part by part, each relative to the folder opened before it and never through a link, so the file
    # checked is the file read; the read itself is capped on that same handle.
    folders: list[int] = []
    try:
        folders.append(os.open(root, os.O_RDONLY | os.O_DIRECTORY))
        for part in ("asks", scope, "provision"):
            folders.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folders[-1]))
        # Non-blocking, so a named pipe in its place cannot hold the open before the regular-file check; for a
        # regular file the flag changes nothing about the read.
        handle = os.open(f"{correlation}.reply.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=folders[-1])
        try:
            if not stat_module.S_ISREG(os.fstat(handle).st_mode):
                return None
            data = b""
            while len(data) <= limit:
                chunk = os.read(handle, limit + 1 - len(data))
                if not chunk:
                    break
                data += chunk
        finally:
            os.close(handle)
    except OSError:
        return None
    finally:
        for folder in reversed(folders):
            os.close(folder)
    if len(data) > limit:
        return None
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("schema") != relay.REPLY_SCHEMA:
        return None
    if str(value.get("correlation") or "") != correlation:
        return None
    try:
        return relay.checked_reply(request, value)  # the kind and its body, as this request allows them
    except DomainError:
        return None


class _ExperimentSends:
    """W1067 (b): which experiment requests this agent mailed, and which the board refused, per project.

    A refusal releases the key, so the next pass would mail the same request again at once and, refused every time,
    it would take the pass's budget forever. A request whose last mail the board refused is held back with a
    growing wait (15 min, doubling, at most 6 h). Kept beside the field's other local state.
    """

    FIRST_WAIT_SECONDS = 15 * 60
    MAX_WAIT_SECONDS = 6 * 3600

    def __init__(self, field: SharedFieldStore, project_id: str, sender: str) -> None:
        from .io import component

        self.field, self.project_id, self.sender = field, project_id, sender
        # Scoped like admission: per project and per sender (several agents share a host's field, and two running
        # the same plan make the same correlations). Every update is a locked read and write of this one file.
        self.path = (Path(field.control) / "experiment-relay" / component(project_id, field="project_id")
                     / f"{component(sender, field='sender').lower()}.json")
        self.lock = self.path.with_suffix(".lock")

    def _load(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _save(self, value: Mapping[str, Any]) -> None:
        from .io import atomic_write_json

        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write_json(self.path, dict(value))

    def record(self, key: str, outbox_id: str) -> None:
        from .io import exclusive_lock

        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive_lock(self.lock):
            state = self._load()
            entry = dict(state.get(key) or {})
            entry.update(outbox_id=outbox_id, sent_at=utc_now())
            state[key] = entry
            self._save(state)

    def held(self, key: str) -> str:
        from .io import exclusive_lock

        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive_lock(self.lock):
            return self._held(key)

    def _held(self, key: str) -> str:
        from ..contract.refs import make_ref
        from .io import parse_utc

        state = self._load()
        entry = dict(state.get(key) or {})
        outbox_id = str(entry.get("outbox_id") or "")
        if not outbox_id:
            return ""
        if entry.get("refused_outbox_id") != outbox_id:
            settled = self.field._outbox.find_settled(
                outbox_id, worker_name=self.sender, project_ref=make_ref("project", self.project_id))
            if settled is None or settled[1] not in {"refused", "ignored"}:
                return ""
            entry.update(refused_outbox_id=outbox_id, refusals=int(entry.get("refusals") or 0) + 1,
                         refused_at=utc_now())
            state[key] = entry
            self._save(state)
        wait = min(self.FIRST_WAIT_SECONDS * 2 ** (int(entry.get("refusals") or 1) - 1), self.MAX_WAIT_SECONDS)
        if (datetime.now(timezone.utc) - parse_utc(str(entry.get("refused_at") or utc_now()))).total_seconds() < wait:
            return "work_relay_experiment_request_refused_by_board"
        return ""


def _worker_experiment_reply(
    args: Any, *, path: Any, channel: Any, field: SharedFieldStore, identity: Any, project_id: str,
) -> dict[str, Any]:
    """W1067 (b), the ops agent's side: answer one leased experiment request, checked before it is queued."""

    import tempfile

    from . import experiment_relay as relay

    if not project_id:
        raise DomainError("work_relay_experiment_project_required", "experiment-reply needs --project-ref.")
    me = identity.worker_name
    message_ref = str(args.message_ref or "").strip()
    message = field.read_worker_mail_lease(
        project_id, worker_name=me, message_ref=message_ref, lease_id=args.lease_id,
        lease_owner=identity.runtime_session_id,
    )
    if str(message.get("kind") or "") != "request":
        raise DomainError("work_relay_experiment_request_invalid", "Only a request mail is answered this way.",
                          status=409, details={"field": "kind"})
    request = _leased_json_attachment(field, project_id, identity, message, message_ref, args.lease_id,
                                      what="request")
    bad = relay.request_problem(request) if isinstance(request, Mapping) else "schema"
    if bad:
        raise DomainError("work_relay_experiment_request_invalid", "The attached request is malformed.",
                          status=422, details={"field": bad})
    if str(request["to"]).strip().lower() != me.lower():
        raise DomainError("work_relay_experiment_request_invalid", "The request is addressed to another ops agent.",
                          status=409, details={"field": "to"})
    if str(message.get("correlation_id") or "") != str(request["correlation"]):
        raise DomainError("work_relay_experiment_request_invalid",
                          "The mail's correlation differs from its request's.", status=409,
                          details={"field": "correlation"})
    source_ref = _source_ref(message)
    if not source_ref:
        raise DomainError("work_relay_experiment_request_invalid", "The request mail names no source ref.",
                          status=409, details={"field": "source_message_ref"})
    try:
        reply = json.loads(Path(args.reply_file).expanduser().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise DomainError("work_relay_experiment_reply_invalid", "--reply-file is not a JSON file.",
                          status=422) from None
    clean = relay.checked_reply(request, reply)  # secrets and bad receipts are refused here, before queueing
    key = relay.reply_key(request, source_ref, clean)
    if channel is not None:
        _raise_if_channel_not_usable(path, channel, sending=True, idempotency_key=key)
        _raise_if_send_channel_reconnecting(path, me, idempotency_key=key)
    with tempfile.TemporaryDirectory(prefix="pb-exp-") as folder:
        file = Path(folder) / f"{clean['kind']}-{request['correlation']}.json"
        file.write_text(json.dumps(clean, indent=2, sort_keys=True), encoding="utf-8")
        queued = field.enqueue_remote_mail(
            project_id, sender=me, recipient=str(message.get("sender") or ""), kind="reply",
            subject=relay.reply_subject(request, clean["kind"]),
            body=f"{clean['kind'].upper()} for {relay.reply_subject(request, clean['kind']).split(' ', 1)[1]}; "
                 "the checked reply is attached.",
            payload={relay.REQUEST_REF_FIELD: source_ref}, correlation_id=str(request["correlation"]),
            reply_to=message_ref, idempotency_key=key, attachments=[{"path": str(file)}],
        )
    return {"schema": "problem-board.worker.experiment-reply.v1", "correlation": str(request["correlation"]),
            "kind": clean["kind"], "message_ref": str(queued.get("message_ref") or ""),
            "instruction": "Settle the request's lease once its instance is provisioned, extended or released."}



def _worker_item_attachment_list(args: Any) -> dict[str, Any]:
    """One page of an item's files by name and file ref.

    The item brief shows a few files and points here, so a reader can find the
    one it needs without the JSON item read, whose attachment entries may carry
    a working download link (W563). Each entry is exactly what
    `item-attachment-read --file-ref` takes.
    """

    if args.offset < 0 or not 1 <= args.limit <= _ATTACHMENT_LIST_MAXIMUM:
        raise DomainError(
            "work_item_attachment_page_invalid",
            f"--offset must be 0 or more and --limit between 1 and {_ATTACHMENT_LIST_MAXIMUM}.",
        )
    item = _worker_item(args)
    entries = [
        entry for entry in item.get("attachments") or []
        if isinstance(entry, Mapping) and entry.get("file_ref")
    ]
    page = entries[args.offset : args.offset + args.limit]
    following = args.offset + len(page)
    return {
        "project_ref": args.project_ref,
        "item_key": args.item_key,
        "attachment_count": len(entries),
        "offset": args.offset,
        "returned": len(page),
        "next_offset": following if following < len(entries) else None,
        "attachments": [
            {"filename": str(entry.get("filename") or ""), "file_ref": str(entry["file_ref"])}
            for entry in page
        ],
    }


def _worker_item_attachment_read(args: Any) -> dict[str, Any]:
    from .relay import _http_download

    item = _worker_item(args)
    descriptor = next(
        (
            entry for entry in item.get("attachments") or []
            if isinstance(entry, Mapping) and entry.get("file_ref") == args.file_ref
        ),
        None,
    )
    if descriptor is None:
        raise DomainError(
            "work_item_attachment_not_found",
            "The file is not attached to this item.",
            status=404,
        )
    # W485: a board that keeps item reads link-free issues one link per
    # download through work.attachment.link; an older board still puts the
    # link in the read. The link is used once here and never printed.
    download_url = str(descriptor.get("download_url") or "")
    if not download_url:
        linked = _reference_mapping_request(
            args,
            action="work.attachment.link",
            object_ref=args.project_ref,
            payload={"item_key": args.item_key, "file_ref": args.file_ref},
        )
        issued = linked.get("object") if isinstance(linked.get("object"), Mapping) else {}
        download_url = str(issued.get("download_url") or "") if issued.get("file_ref") == args.file_ref else ""
    if not download_url:
        raise DomainError(
            "work_item_attachment_unavailable",
            "This item file has no available governed download link.",
            status=409,
        )
    destination = Path(args.output).expanduser().absolute()
    if destination.exists():
        raise DomainError(
            "work_attachment_output_exists",
            "The output path already exists; choose a new path.",
            status=409,
        )
    data = asyncio.run(_http_download(download_url))
    with destination.open("xb") as handle:
        handle.write(data)
    return {
        "project_ref": args.project_ref,
        "item_key": args.item_key,
        "file_ref": args.file_ref,
        "local_path": str(destination),
        "content_hash": hashlib.sha256(data).hexdigest(),
        "content_bytes": len(data),
    }


def _project_mail_files(args: Any, *, file_ref: str = "") -> dict[str, Any]:
    """W1282: the board's project.mail.files answer for one mail of the project."""

    payload: dict[str, Any] = {"message_ref": args.message_ref}
    if file_ref:
        payload["file_ref"] = file_ref
    answer = _reference_mapping_request(
        args, action="project.mail.files", object_ref=args.project_ref, payload=payload,
    )
    found = answer.get("object") if isinstance(answer.get("object"), Mapping) else {}
    if found.get("message_ref") != args.message_ref:
        raise DomainError("work_mail_files_answer_invalid", "The board answered for another mail.", status=502)
    return dict(found)


def _worker_mail_attachment_list(args: Any) -> dict[str, Any]:
    """W1282: a project mail's files by name and file ref, whoever it was sent to; never a link.

    The operator, 9 Dec 2026: "all must belong to project". A file sent with a mail was readable only through the
    recipient's lease; any member now lists it by the mail's message ref, and each entry is what
    `mail-attachment-read --file-ref` takes.
    """

    found = _project_mail_files(args)
    files = [entry for entry in found.get("files") or [] if isinstance(entry, Mapping) and entry.get("file_ref")]
    return {
        "project_ref": args.project_ref,
        "message_ref": args.message_ref,
        "sender": str(found.get("sender") or ""),
        "recipient": str(found.get("recipient") or ""),
        "subject": str(found.get("subject") or ""),
        "work_ref": str(found.get("work_ref") or ""),
        "sent_at": str(found.get("sent_at") or ""),
        "archived": bool(found.get("archived")),
        "attachments": [
            {"filename": str(entry.get("filename") or ""), "file_ref": str(entry["file_ref"]),
             "size": int(entry.get("size") or 0), "state": str(entry.get("state") or "")}
            for entry in files
        ],
    }


def _worker_mail_attachment_read(args: Any) -> dict[str, Any]:
    """W1282: download one file of a project mail; the board's one link is used once here and never printed."""

    from .relay import _http_download

    destination = Path(args.output).expanduser().absolute()
    if destination.exists():
        raise DomainError(
            "work_attachment_output_exists",
            "The output path already exists; choose a new path.",
            status=409,
        )
    found = _project_mail_files(args, file_ref=args.file_ref)
    issued = found.get("file") if isinstance(found.get("file"), Mapping) else {}
    download_url = str(issued.get("download_url") or "") if issued.get("file_ref") == args.file_ref else ""
    if not download_url:
        raise DomainError(
            "work_mail_file_unavailable",
            "This mail file has no available governed download link.",
            status=409,
        )
    data = asyncio.run(_http_download(download_url))
    content_hash = hashlib.sha256(data).hexdigest()
    expected = str(issued.get("sha256") or "")
    if expected and content_hash != expected:
        raise DomainError(
            "work_attachment_integrity_mismatch",
            "The downloaded bytes do not match the file the mail recorded.",
            status=409,
        )
    with destination.open("xb") as handle:
        handle.write(data)
    return {
        "project_ref": args.project_ref,
        "message_ref": args.message_ref,
        "file_ref": args.file_ref,
        "filename": str(issued.get("filename") or ""),
        "local_path": str(destination),
        "content_hash": content_hash,
        "content_bytes": len(data),
    }


def _upload_reference_mapping(
    args: Any,
    *,
    project_ref: str,
    reference_mapping: Mapping[str, Any],
) -> dict[str, Any]:
    from .relay import _http_upload

    mapping = normalize_reference_mapping(reference_mapping)
    encoded = encode_reference_mapping_document(
        project_ref=project_ref,
        reference_mapping=mapping,
    )
    response = _reference_mapping_request(
        args,
        action="attachment.request_upload",
        object_ref=project_ref,
        payload={"filename": "reference-mapping.json"},
    )
    slot = response.get("object")
    if not isinstance(slot, Mapping):
        raise DomainError(
            "work_reference_mapping_upload_response_invalid",
            "The reference mapping upload request returned no upload slot.",
            status=502,
        )
    try:
        maximum = int(slot.get("max_bytes") or 0)
    except (TypeError, ValueError) as exc:
        raise DomainError(
            "work_reference_mapping_upload_response_invalid",
            "The reference mapping upload slot has an invalid byte limit.",
            status=502,
        ) from exc
    if maximum and len(encoded) > maximum:
        raise DomainError(
            "work_reference_mapping_document_too_large",
            "The reference mapping document exceeds the upload slot limit.",
            status=409,
            details={"document_bytes": len(encoded), "maximum_bytes": maximum},
        )
    upload_url = str(slot.get("upload_url") or "").strip()
    staged_ref = str(slot.get("staged_ref") or "").strip()
    if not upload_url or not staged_ref:
        raise DomainError(
            "work_reference_mapping_upload_response_invalid",
            "The reference mapping upload slot is incomplete.",
            status=502,
        )
    asyncio.run(_http_upload(upload_url, encoded, "application/json"))
    return {
        "staged_ref": staged_ref,
        "content_hash": hashlib.sha256(encoded).hexdigest(),
        "content_bytes": len(encoded),
        "reference_mapping_hash": content_hash(mapping),
        "reference_mapping_count": len(mapping),
    }


def _download_reference_mapping(
    remote: Mapping[str, Any],
    *,
    project_ref: str,
) -> tuple[dict[str, str], dict[str, Any]]:
    from .relay import _http_download

    artifact = remote.get("reference_mapping_artifact")
    if not isinstance(artifact, Mapping):
        mapping = normalize_reference_mapping(remote.get("reference_mapping"))
        return mapping, dict(remote)
    descriptor = dict(artifact)
    if descriptor.get("schema") != REFERENCE_MAPPING_ARTIFACT_SCHEMA:
        raise DomainError(
            "work_reference_mapping_artifact_invalid",
            "The reference preview returned an unsupported mapping artifact.",
            status=502,
        )
    if str(descriptor.get("project_ref") or "") != project_ref:
        raise DomainError(
            "work_reference_mapping_artifact_identity_mismatch",
            "The reference preview returned a mapping artifact for another project.",
            status=502,
        )
    for field in (
        "file_ref",
        "content_hash",
        "content_bytes",
        "reference_mapping_hash",
        "reference_mapping_count",
    ):
        field_value = descriptor.get(field)
        if field not in descriptor or field_value is None or field_value == "":
            raise DomainError(
                "work_reference_mapping_artifact_invalid",
                f"The reference preview mapping artifact requires {field}.",
                status=502,
                details={"field": field},
            )
    download_url = str(descriptor.pop("download_url", "") or "").strip()
    if not download_url:
        raise DomainError(
            "work_reference_mapping_artifact_invalid",
            "The reference preview returned no mapping artifact download link.",
            status=502,
        )
    encoded = asyncio.run(_http_download(download_url))
    mapping = decode_reference_mapping_document(
        encoded,
        project_ref=project_ref,
        expected_content_hash=str(descriptor.get("content_hash") or ""),
        expected_content_bytes=descriptor.get("content_bytes"),
        expected_mapping_hash=str(
            descriptor.get("reference_mapping_hash") or ""
        ),
        expected_mapping_count=descriptor.get("reference_mapping_count"),
    )
    sanitized_remote = dict(remote)
    sanitized_remote["reference_mapping_artifact"] = descriptor
    sanitized_remote.pop("reference_mapping", None)
    return mapping, sanitized_remote


def _reference_migration_preview_hash(value: Mapping[str, Any]) -> str:
    remote = value.get("postgresql") if isinstance(value.get("postgresql"), Mapping) else {}
    local = value.get("local_field") if isinstance(value.get("local_field"), Mapping) else {}
    git = value.get("git") if isinstance(value.get("git"), Mapping) else {}
    return content_hash(
        {
            "schema": REFERENCE_MIGRATION_PREVIEW_SCHEMA,
            "project_ref": str(value.get("project_ref") or ""),
            "reference_mapping_hash": str(
                value.get("reference_mapping_hash") or ""
            ),
            "postgresql_migration_hash": str(remote.get("migration_hash") or ""),
            "postgresql_plan_revision": int(remote.get("plan_revision") or 0),
            "local_migration_hash": str(local.get("local_migration_hash") or ""),
            "git_files": list(git.get("files") or []),
        }
    )


def _reference_migration_preview(args: Any) -> dict[str, Any]:
    from .plan_sync import preview_tracked_reference_rewrites
    from .reference_migration import (
        discover_local_reference_mapping,
        preview_local_reference_migration,
    )

    config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
    lease_owner = _reference_migration_lease_owner(args)
    project_id = _project_id(args.project_ref)
    field = SharedFieldStore(config.field_root)
    local_mapping = discover_local_reference_mapping(field, project_id)
    uploaded_mapping = _upload_reference_mapping(
        args,
        project_ref=args.project_ref,
        reference_mapping=local_mapping,
    )
    response = _reference_mapping_request(
        args,
        action="project.references.preview",
        object_ref=args.project_ref,
        payload={"reference_mapping_upload": uploaded_mapping},
    )
    remote = response.get("object")
    if not isinstance(remote, Mapping):
        raise DomainError(
            "work_reference_migration_preview_response_invalid",
            "The reference preview operation returned no PostgreSQL inventory.",
            status=502,
        )
    reference_mapping, remote = _download_reference_mapping(
        remote,
        project_ref=args.project_ref,
    )
    local = preview_local_reference_migration(
        field,
        project_id,
        reference_mapping=reference_mapping,
        lease_owner=lease_owner,
    )
    workspace = _worker_journals(config, args)
    context = workspace.context(args.project_ref)
    journal_home = Path(str(context["local_journal_home"]))
    git_files = list(
        preview_tracked_reference_rewrites(
            journal_home,
            reference_mapping,
        )
    )
    result = {
        "schema": REFERENCE_MIGRATION_PREVIEW_SCHEMA,
        "project_ref": args.project_ref,
        "reference_mapping": reference_mapping,
        "reference_mapping_hash": content_hash(reference_mapping),
        "reference_mapping_count": len(reference_mapping),
        "postgresql": dict(remote),
        "local_field": local,
        "git": {
            "journal_home_ref": str(context.get("journal_home_ref") or ""),
            "rewritten_file_count": len(git_files),
            "files": git_files,
        },
        "unresolved_reference_count": 0,
        "unresolved_references": [],
    }
    result["preview_hash"] = _reference_migration_preview_hash(result)
    return result


def _references_command(args: Any) -> dict[str, Any]:
    from .plan_sync import sync_plan
    from .reference_migration import (
        REFERENCE_MIGRATION_RECEIPT_SCHEMA as LOCAL_RECEIPT_SCHEMA,
        apply_local_reference_migration,
        reference_migration_receipt_path,
    )

    if args.references_command == "preview":
        return _reference_migration_preview(args)

    config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
    lease_owner = _reference_migration_lease_owner(args)
    project_id = _project_id(args.project_ref)
    field = SharedFieldStore(config.field_root)
    reviewed = load_json(args.reviewed_preview)
    if reviewed.get("ok") is True and isinstance(reviewed.get("result"), Mapping):
        reviewed = dict(reviewed["result"])
    if (
        reviewed.get("schema") != REFERENCE_MIGRATION_PREVIEW_SCHEMA
        or reviewed.get("project_ref") != args.project_ref
    ):
        raise DomainError(
            "work_reference_migration_preview_invalid",
            "The reviewed preview belongs to another project or schema.",
            status=409,
        )
    expected_hash = str(args.expected_preview_hash or "").strip()
    if (
        not expected_hash
        or str(reviewed.get("preview_hash") or "") != expected_hash
        or _reference_migration_preview_hash(reviewed) != expected_hash
    ):
        raise DomainError(
            "work_reference_migration_preview_invalid",
            "The supplied preview hash does not match the reviewed preview file.",
            status=409,
        )
    migration_id = str(args.idempotency_key or "").strip()
    receipt_path = reference_migration_receipt_path(
        field,
        project_id,
        migration_id,
    )
    receipt = read_json(receipt_path, required=False)
    if receipt:
        if (
            receipt.get("schema") != REFERENCE_MIGRATION_RECEIPT_SCHEMA
            or receipt.get("project_ref") != args.project_ref
            or receipt.get("preview_hash") != expected_hash
            or receipt.get("migration_id") != migration_id
        ):
            raise DomainError(
                "work_reference_migration_replay_conflict",
                "The migration ID already belongs to another reviewed preview.",
                status=409,
            )
        if receipt.get("state") == "completed":
            return {**receipt, "replayed": True}
    else:
        current = _reference_migration_preview(args)
        if str(current.get("preview_hash") or "") != expected_hash:
            raise DomainError(
                "work_reference_migration_preview_changed",
                "Project references changed after this migration was reviewed.",
                status=409,
                details={
                    "expected_preview_hash": expected_hash,
                    "current_preview_hash": str(current.get("preview_hash") or ""),
                },
            )
        busy_refs = list(
            (current.get("local_field") or {}).get("busy_refs") or []
        )
        if busy_refs:
            raise DomainError(
                "field_reference_migration_busy",
                "A local record that must be rewritten is currently leased.",
                status=409,
                details={"retryable": True, "leased_refs": busy_refs},
            )
        receipt = {
            "schema": REFERENCE_MIGRATION_RECEIPT_SCHEMA,
            "migration_id": migration_id,
            "project_ref": args.project_ref,
            "preview_hash": expected_hash,
            "state": "prepared",
            "reviewed_preview": reviewed,
            "prepared_at": utc_now(),
        }
        atomic_write_json(receipt_path, receipt)

    reference_mapping = normalize_reference_mapping(
        reviewed.get("reference_mapping")
    )
    remote_preview = dict(reviewed.get("postgresql") or {})
    if not isinstance(receipt.get("postgresql"), Mapping):
        payload = {
            "expected_plan_revision": int(
                remote_preview.get("plan_revision") or 0
            ),
            "expected_migration_hash": str(
                remote_preview.get("migration_hash") or ""
            ),
            "idempotency_key": migration_id,
        }
        mapping_artifact = remote_preview.get("reference_mapping_artifact")
        if isinstance(mapping_artifact, Mapping):
            payload["reference_mapping_artifact"] = dict(mapping_artifact)
        else:
            payload["reference_mapping"] = reference_mapping
        response = _reference_mapping_request(
            args,
            action="project.references.migrate",
            object_ref=args.project_ref,
            payload=payload,
        )
        remote_result = response.get("object")
        if not isinstance(remote_result, Mapping):
            raise DomainError(
                "work_reference_migration_response_invalid",
                "The reference migration operation returned no PostgreSQL receipt.",
                status=502,
            )
        receipt["postgresql"] = dict(remote_result)
        receipt["state"] = "postgresql_applied"
        atomic_write_json(receipt_path, receipt)

    if not isinstance(receipt.get("local_field"), Mapping):
        local_result = apply_local_reference_migration(
            field,
            project_id,
            reviewed_preview=dict(reviewed.get("local_field") or {}),
            lease_owner=lease_owner,
            allow_reference_catch_up=True,
        )
        if local_result.get("schema") != LOCAL_RECEIPT_SCHEMA:
            raise DomainError(
                "field_reference_migration_receipt_invalid",
                "The local reference migration returned an invalid receipt.",
                status=500,
            )
        receipt["local_field"] = local_result
        receipt["state"] = "local_field_applied"
        atomic_write_json(receipt_path, receipt)

    if not isinstance(receipt.get("git"), Mapping):
        index = _complete_remote_plan(args)
        workspace = _worker_journals(config, args)
        context = workspace.context(args.project_ref)
        git_result = sync_plan(
            Path(str(context["local_journal_home"])),
            index,
            reference_mapping=reference_mapping,
            reviewed_reference_files=list(
                (reviewed.get("git") or {}).get("files") or []
            ),
        ).as_dict()
        receipt["git"] = git_result
        receipt["state"] = "completed"
        receipt["completed_at"] = utc_now()
        atomic_write_json(receipt_path, receipt)
    return receipt


def _plan_command(args: Any) -> dict[str, Any]:
    from .plan_cutover import (
        local_plan_cutover_preview,
        prepared_local_plan_from_preview,
        prepare_local_plan_cutover,
        require_local_plan_cutover_ready,
        resume_local_plan_retirement,
        retire_local_plan,
        verify_remote_plan,
    )
    from .plan_migration import migrate_project_plan_storage
    from .plan_storage import BucketedPlanStore
    from .plan_sync import plan_drift, read_plan_export, sync_plan

    config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
    project_id = _project_id(args.project_ref)
    if args.plan_command == "migrate":
        field = SharedFieldStore(config.field_root)
        if not args.confirm_cutover:
            raise DomainError(
                "field_plan_migration_confirmation_required",
                "Pause plan writes, coordinate the PostgreSQL publisher, then pass --confirm-cutover.",
                status=409,
            )
        restorations: dict[str, str] = {}
        for raw in args.restore_ref:
            source, separator, target = str(raw or "").partition("=")
            source = source.strip()
            target = target.strip()
            if not separator or not source or not target:
                raise DomainError(
                    "field_plan_migration_restore_argument_invalid",
                    "Use --restore-ref CURRENT=ESTABLISHED with two complete URIs.",
                )
            previous = restorations.get(source)
            if previous is not None and previous != target:
                raise DomainError(
                    "field_plan_migration_restore_argument_conflict",
                    "One current URI cannot be restored to two different URIs.",
                    status=409,
                    details={"source_ref": source},
                )
            restorations[source] = target
        return migrate_project_plan_storage(
            field,
            project_id,
            migration_id=args.migration_id,
            reference_restorations=restorations,
            expected_project_revision=args.expected_project_revision,
        ).as_dict()

    if args.plan_command == "cutover-local":
        field = SharedFieldStore(config.field_root)
        if args.preview:
            prepared = prepare_local_plan_cutover(field, project_id)
            readiness = require_local_plan_cutover_ready(field, prepared)
            return local_plan_cutover_preview(prepared, readiness=readiness)
        if not args.confirm_cutover:
            raise DomainError(
                "field_plan_cutover_confirmation_required",
                "Run with --preview, inspect every rewrite and recovered outcome, then pass --confirm-cutover.",
                status=409,
            )
        expected_cutover_hash = str(args.expected_cutover_hash or "").strip()
        if not expected_cutover_hash:
            raise DomainError(
                "field_plan_cutover_preview_required",
                "Pass the cutover_content_hash returned by --preview as --expected-cutover-hash.",
                status=409,
            )
        if args.expected_plan_revision is None:
            raise DomainError(
                "field_plan_cutover_revision_required",
                "Pass the current PostgreSQL plan revision as --expected-plan-revision.",
                status=409,
            )
        idempotency_key = str(args.idempotency_key or "").strip()
        if not idempotency_key:
            raise DomainError(
                "field_plan_cutover_idempotency_key_required",
                "Pass one stable --idempotency-key and reuse it for every retry.",
                status=409,
            )
        reviewed_preview_path = str(args.reviewed_preview or "").strip()
        if not reviewed_preview_path:
            raise DomainError(
                "field_plan_cutover_reviewed_artifact_required",
                "Pass the JSON file produced by the exact reviewed --preview invocation.",
                status=409,
            )
        resumed = resume_local_plan_retirement(
            field,
            project_id,
            expected_cutover_content_hash=expected_cutover_hash,
            expected_idempotency_key=idempotency_key,
        )
        if resumed is not None:
            return resumed
        preview_document = load_json(reviewed_preview_path)
        if preview_document.get("ok") is True and isinstance(
            preview_document.get("result"), Mapping
        ):
            preview_document = dict(preview_document["result"])
        reviewed = prepared_local_plan_from_preview(
            preview_document,
            project_id=project_id,
        )
        if reviewed.project_ref != args.project_ref:
            raise DomainError(
                "field_plan_cutover_preview_project_mismatch",
                "The reviewed preview belongs to a different project.",
                status=409,
                details={
                    "expected_project_ref": args.project_ref,
                    "reviewed_project_ref": reviewed.project_ref,
                },
            )
        if reviewed.cutover_content_hash != expected_cutover_hash:
            raise DomainError(
                "field_plan_cutover_preview_changed",
                "The supplied cutover hash differs from the reviewed preview file.",
                status=409,
                details={
                    "expected_cutover_hash": expected_cutover_hash,
                    "observed_cutover_hash": reviewed.cutover_content_hash,
                },
            )
        current = prepare_local_plan_cutover(field, project_id)
        require_local_plan_cutover_ready(field, current)
        if current.cutover_content_hash != reviewed.cutover_content_hash:
            raise DomainError(
                "field_plan_cutover_preview_changed",
                "The local cutover source differs from the operator-reviewed preview.",
                status=409,
                details={
                    "expected_cutover_hash": reviewed.cutover_content_hash,
                    "observed_cutover_hash": current.cutover_content_hash,
                },
            )
        request = argparse.Namespace(
            action="project.plan.import",
            object_ref=args.project_ref,
            payload_json=json.dumps(
                {
                    "package": reviewed.package,
                    "reference_mapping": reviewed.reference_mapping,
                    "assignment_outcomes": reviewed.assignment_outcomes,
                    "source_project_ref": reviewed.project_ref,
                    "expected_plan_revision": args.expected_plan_revision,
                    "idempotency_key": idempotency_key,
                }
            ),
            payload_file="",
            runtime_kind=getattr(args, "runtime_kind", ""),
            runtime_session_id=getattr(args, "runtime_session_id", ""),
            config=getattr(args, "config", None),
        )
        response = _coordinate_command(request)
        imported = response.get("object")
        if not isinstance(imported, Mapping):
            raise DomainError(
                "plan_cutover_import_response_invalid",
                "The plan import operation returned no PostgreSQL generation.",
                status=502,
            )
        remote = _complete_remote_plan(args)
        remote = _complete_remote_plan_with_notes(args, remote)
        verification = verify_remote_plan(reviewed, imported, remote)
        result = retire_local_plan(
            field,
            reviewed,
            import_result=imported,
            remote_verification=verification,
            idempotency_key=idempotency_key,
        )
        return result

    if args.plan_command == "import":
        if args.source:
            journal_home = Path(str(args.source))
        else:
            workspace = _worker_journals(config, args)
            context = workspace.context(args.project_ref)
            journal_home = Path(str(context["local_journal_home"]))
        package = read_plan_export(
            journal_home,
            target_project_ref=args.project_ref,
        )
        source_project_ref = str(package["source_project_ref"])
        if source_project_ref != args.project_ref and not args.rebind_project:
            raise DomainError(
                "plan_import_project_mismatch",
                "The export belongs to another project; pass --rebind-project to choose this target explicitly.",
                status=409,
                details={
                    "source_project_ref": source_project_ref,
                    "target_project_ref": args.project_ref,
                },
            )
        publication = dict(package["publication"])
        request = argparse.Namespace(
            action="project.plan.import",
            object_ref=args.project_ref,
            payload_json=json.dumps(
                {
                    "package": publication,
                    "source_project_ref": source_project_ref,
                    "expected_plan_revision": args.expected_plan_revision,
                    "idempotency_key": args.idempotency_key,
                }
            ),
            payload_file="",
            runtime_kind=getattr(args, "runtime_kind", ""),
            runtime_session_id=getattr(args, "runtime_session_id", ""),
            config=getattr(args, "config", None),
        )
        response = _coordinate_command(request)
        imported = response.get("object")
        if not isinstance(imported, Mapping):
            raise DomainError(
                "plan_import_response_invalid",
                "The plan import operation returned no PostgreSQL generation.",
                status=502,
            )
        return {
            "schema": "problem-board.plan-import.v1",
            "source_project_ref": source_project_ref,
            "target_project_ref": args.project_ref,
            "plan_revision": int(publication.get("plan_revision") or 0),
            "item_count": int(publication.get("item_count") or 0),
            "journal_home": str(journal_home.resolve()),
            "generation": dict(imported),
        }

    index = _complete_remote_plan(args)
    workspace = _worker_journals(config, args)
    context = workspace.context(args.project_ref)
    journal_home = Path(str(context["local_journal_home"]))
    if args.plan_command == "drift":
        return {
            **plan_drift(journal_home, index),
            "project_ref": args.project_ref,
            "journal_home_ref": str(context.get("journal_home_ref") or ""),
        }
    if args.plan_command == "sync":
        field = SharedFieldStore(config.field_root)
        storage = BucketedPlanStore(field._project_dir(project_id) / "plans")
        return {
            **sync_plan(
                journal_home,
                index,
                author=args.author,
                reference_mapping=storage.completed_reference_mapping(),
            ).as_dict(),
            "project_ref": args.project_ref,
            "journal_home_ref": str(context.get("journal_home_ref") or ""),
        }
    raise ValueError(f"unsupported plan command: {args.plan_command}")


def _project_workspace(args: Any, config: Any, field: Any, identity: Any) -> tuple[str, Any, dict[str, Any], str, str, str]:
    """(project ref, parsed ref, repository record, workspace, agent alias, commit email) of an attended project."""

    # W1098 audit: connect-project and workspace-report take the folder's project when none is named.
    project_ref = _resolve_project_ref(args, config, field, identity, required=True)
    parsed = parse_ref(project_ref)
    if parsed.kind != "project":
        raise DomainError("field_project_ref_invalid", "Expected a work:project reference.")
    record = field.read_project_repositories(parsed.object_id)
    if int(record.get("revision") or 0) <= 0:
        raise DomainError(
            "field_project_record_missing",
            "This host holds no repository list for the project yet: the relay writes it on its next poll.",
            details={"project_ref": project_ref},
        )
    recorded = config.worker(identity)
    workspace, _source, _note = agent_workspace(
        config,
        recorded=str(getattr(recorded, "working_directory", "") or ""),
        alias=str(getattr(recorded, "worker_alias", "") or ""),
        worker_name=identity.worker_name,
    )
    if not workspace:
        raise DomainError(
            "field_workspace_unknown",
            "The host approves no work root, so this agent has no workspace: ask the operator to add one "
            "(`pb host configure --add-allow-root <path>`).",
        )
    workspace = _project_folder(workspace, recorded, project_ref)
    # W368: the project's commit identity, the agent's alias and the project's email.
    # W371: the owner's My Card email when their GitHub key has answered; the
    # project's email stays the deploy-key fallback.
    alias = str(getattr(recorded, "worker_alias", "") or "").strip()
    email = _commit_email(field, identity.worker_name, parsed.object_id, record)[0]
    return project_ref, parsed, record, workspace, alias, email


def _context_commit_identity(
    field: Any, channel: Any, project_id: str, repositories: Mapping[str, Any], workspace: str
) -> dict[str, Any]:
    """What this agent commits as (W368), from the owner's My Card when the GitHub key answered (W371)."""

    email, source = _commit_email(field, str(getattr(channel, "worker_name", "") or ""), project_id, repositories)
    identity = commit_identity(
        str(getattr(channel, "worker_alias", "") or ""), email, workspace, repositories.get("repositories") or []
    )
    if not identity:
        return identity
    identity["source"] = source
    identity["source_note"] = (
        "Your owner's commit email on their My Card, as their GitHub key gave it."
        if source == "owner_github_key"
        else "The project's email, for pushes by deploy key. Once your owner's GitHub key answers "
        "(`pb worker connect-project`), commits carry their My Card email instead."
    )
    return identity


def _commit_email(field: Any, worker_name: str, project_id: str, record: Mapping[str, Any]) -> tuple[str, str]:
    """(email, source): the owner's My Card email when the GitHub key answered, else the project's."""

    reader = getattr(field, "read_github_identity", None)
    recorded = reader(worker_name, project_id) if callable(reader) and worker_name else {}
    owner = str((recorded or {}).get("commit_email") or "").strip()
    if owner:
        return owner, "owner_github_key"
    project = str(record.get("commit_identity_email") or "").strip()
    return project, ("project" if project else "")


def _workspace_report_command(
    args: Any,
    config: Any,
    field: Any,
    identity: Any,
    *,
    reasons: Mapping[str, str] | None = None,
    commit_email: str = "",
    account: str = "",
    card_checked: bool = False,
) -> dict[str, Any]:
    """pb worker workspace-report: inspect the project workspace for the relay's next heartbeat (W337)."""

    project_ref, parsed, record, workspace, alias, email = _project_workspace(args, config, field, identity)
    # W371: the owner's commit email (My Card) over the project's, when the GitHub key gave one.
    email = str(commit_email or "").strip() or email
    account = str(account or "").strip()
    set_identity = bool(args.set_identity)
    if set_identity and not (commit_email and account):
        # W762: a Card-managed clone takes its identity only from a fresh answer of
        # the Card's key, never from the last recorded one or the project's email.
        # A project whose Card has no GitHub key route keeps the project's email
        # (W368), and only while none of its clones carries a Card stamp.
        stamped = any(
            _git_text(str(Path(workspace) / str(row.get("alias") or "")), "config", "--local", "--get",
                      STAMP_PROJECT_KEY)
            for row in record.get("repositories") or [] if str(row.get("alias") or "")
        )
        try:
            if card_checked:
                raise GitHubKeyRefused("github_key_unavailable", "connect-project got no answer from the Card's key.")
            email, account = _fresh_card_identity(args, project_ref)
        except (DomainError, GitHubKeyRefused) as exc:
            code = str(getattr(exc, "code", "") or "")
            if card_checked and stamped:
                set_identity = False
            elif card_checked or (code in _NO_CARD_KEY_ROUTE and not stamped):
                email, account = str(record.get("commit_identity_email") or "").strip(), ""
            else:
                raise
    if set_identity and not (alias and email):
        raise DomainError(
            "field_commit_identity_unset",
            "There is no commit identity to set: "
            + ("the project sets no commit email" if not email else "this agent has no alias")
            + ".",
            details={"project_ref": project_ref},
        )
    report = build_workspace_report(
        Path(workspace),
        record.get("repositories") or [],
        revision=int(record.get("revision") or 0),
        reported_at=utc_now(),
        verify=not args.no_verify,
        timeout=max(1.0, float(args.timeout_seconds)),
        identity=(alias, email) if alias and email else None,
        set_identity=set_identity,
        stamp={STAMP_ACCOUNT_KEY: account, STAMP_PROJECT_KEY: project_ref} if account else None,
        reasons=reasons,
    )
    signature = report_signature(report)
    entry = field.set_workspace_report(identity.worker_name, parsed.object_id, report, signature=signature)
    return {
        "worker": identity.worker_name,
        "project_ref": project_ref,
        "workspace": workspace,
        **({"commit_identity": {"name": alias, "email": email}} if alias and email else {}),
        **report,
        "on_board": entry.get("published_signature") == signature,
        "rule": "The relay carries this report on its next heartbeat; the project card shows it.",
    }


# Refusals meaning the Card has no GitHub key route at all (not a failure of one).
# A 404 from the key route is an availability failure (a platform restart), retried, never one of these.
_NO_CARD_KEY_ROUTE = frozenset({"github_not_linked", "commit_email_not_set", "repository_not_on_card"})


def _fresh_card_identity(args: Any, project_ref: str) -> tuple[str, str]:
    """(commit email, GitHub account) from a fresh issue of the Card's key, or a named refusal (W762)."""

    try:
        session = _GitHubKeySession(argparse.Namespace(**{**vars(args), "project_ref": project_ref}))
        repositories = sorted(session.on_card)
        if not repositories:
            raise GitHubKeyRefused("repository_not_on_card", "The project card lists no GitHub repository.")
        token = session.token(repositories[0])
    except Exception as exc:  # noqa: BLE001 - refused by name; nothing is written
        code, availability = classify_failure(exc)
        raise DomainError(
            "identity_refresh_unavailable" if availability else code,
            "The Card's GitHub identity could not be read fresh from Connection Hub, so no clone identity was "
            f"written ({code}). Retry when it answers; a recorded identity is never reapplied.",
            details={"project_ref": project_ref},
        ) from exc
    if not (token.commit_email and token.login):
        raise DomainError(
            "github_key_account_missing",
            "Connection Hub's answer named no GitHub account or commit email; no clone identity was written.",
            details={"project_ref": project_ref},
        )
    return token.commit_email, token.login


def _git_text(folder: str, *command: str) -> str:
    try:
        found = subprocess.run(["git", "-C", folder, *command], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return found.stdout.strip() if found.returncode == 0 else ""


def _active_github_helpers(folder: str) -> list[str]:
    """The credential helpers git would ask for github.com here: those after the last reset."""

    try:
        found = subprocess.run(["git", "-C", folder, "config", "--get-all", "credential.https://github.com.helper"],
                               capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    values = found.stdout.split("\n")[:-1] if found.returncode == 0 else []
    if "" in values:
        values = values[len(values) - values[::-1].index(""):]
    return [value for value in values if value]


def _refresh_clone_stamp(project_ref: str, token: GitHubToken, folder: str = ".", *, helper: str = "") -> None:
    """Bring the clone the command runs in up to the Card's fresh identity (W762).

    Only this worker's clone of this project: git there asks exactly this
    session's helper (so another worker's or inviter's clone is never
    rewritten), and it is stamped with this project, or unstamped with an
    origin that is the repository the key was issued for.
    """

    if not (token.login and token.commit_email and helper):
        return
    top = _git_text(folder, "rev-parse", "--show-toplevel")
    if not top or _active_github_helpers(top) != [helper]:
        return
    stamped = _git_text(top, "config", "--local", "--get", STAMP_PROJECT_KEY)
    if stamped and stamped != project_ref:
        return
    if not stamped and repository_name(_git_text(top, "remote", "get-url", "origin")).lower() != token.repository.lower():
        return
    if _git_text(top, "config", "--get", "extensions.worktreeConfig").lower() == "true" and _git_text(
        folder, "config", "--worktree", "--get", "user.email"
    ):
        raise GitHubKeyRefused(
            "clone_identity_overridden",
            "This worktree overrides user.email in its own config; remove that override so the Card's identity applies.",
        )
    wanted = {"user.email": token.commit_email, STAMP_ACCOUNT_KEY: token.login, STAMP_PROJECT_KEY: project_ref}
    current = {key: _git_text(top, "config", "--local", "--get", key) for key in wanted}
    if current == wanted:
        return
    for key, value in wanted.items():
        subprocess.run(["git", "-C", top, "config", "--local", key, value], capture_output=True, timeout=10, check=False)
    print(f"pb GitHub key: this clone now acts as {token.login} <{token.commit_email}> (the Card's identity)",
          file=sys.stderr)


class _GitHubKeySession:
    """This session's way to its owner's GitHub key (W371): the channel, project and card."""

    def __init__(self, args: Any) -> None:
        self.identity = _identity(args)
        self.config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
        self.channel = self.config.worker(self.identity)
        if self.channel is None:
            raise DomainError(
                "work_worker_channel_missing",
                "This session has no worker channel on this host: run pb worker listen first.",
            )
        field = SharedFieldStore(self.config.field_root)
        self.field = field
        # W1098: the clone's folder names the project (git runs the helper in the clone), else --project-ref,
        # else the one attended project.
        self.project_ref = _resolve_project_ref(args, self.config, field, self.identity, required=True)
        record = field.read_project_repositories(parse_ref(self.project_ref).object_id)
        self.on_card = card_repositories(record.get("repositories") or [])

    def helper(self) -> str:
        return helper_command(self.identity.runtime_kind, self.identity.runtime_session_id)

    async def _issue(self, repository: str) -> GitHubToken:
        from connection_hub.caller.paths import StatePaths
        from connection_hub.caller.profile_connection import resolve_profile_bearer
        from connection_hub.caller.services import build_caller_services

        paths = (
            StatePaths(self.config.connection_hub_state_root)
            if self.config.connection_hub_state_root is not None
            else StatePaths.default()
        )
        services = build_caller_services(paths=paths)
        bearer = await resolve_profile_bearer(
            # W1098: the key is asked for with the Card of the project it is for.
            profile_name=self.channel.profile_for(self.project_ref),
            profiles=services.profiles,
            credentials=services.credentials,
            oauth_sessions=services.oauth_profile_sessions,
        )
        return await issue_token(
            post=_post_json,
            url=issue_url(self.config.endpoint, self.config.tenant, self.config.platform_project),
            bearer=bearer,
            project_ref=self.project_ref,
            repository=repository,
        )

    def token(self, repository: str) -> GitHubToken:
        if repository.lower() not in self.on_card:
            raise GitHubKeyRefused(
                "repository_not_on_card",
                f"{repository} is not on the project card; the GitHub key serves only those.",
            )
        project_id = parse_ref(self.project_ref).object_id
        try:
            token = asyncio.run(self._issue(repository))
        except Exception as exc:
            # Kept for `pb worker push`: only an availability failure falls back.
            code, availability = classify_failure(exc)
            self.field.record_github_key_outcome(
                self.identity.worker_name, project_id, repository, code=code, availability=availability
            )
            raise
        self.field.record_github_key_outcome(self.identity.worker_name, project_id, repository)
        if token.commit_email:
            # Who this agent commits as while the key answers: context and the
            # workspace report read it (W371 review, line 4). Never the token.
            self.field.record_github_identity(
                self.identity.worker_name,
                parse_ref(self.project_ref).object_id,
                login=token.login,
                commit_email=token.commit_email,
            )
            # W762: the clone this command runs in follows the Card's fresh identity.
            _refresh_clone_stamp(self.project_ref, token, helper=self.helper())
        return token


async def _post_json(url: str, body: Mapping[str, Any], bearer: str) -> tuple[int, Any]:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=30)
    headers = {CARD_BEARER_HEADER: bearer, "Accept": "application/json"}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=dict(body), headers=headers) as reply:
            try:
                parsed = await reply.json(content_type=None)
            except (aiohttp.ContentTypeError, ValueError):
                parsed = {}
            return reply.status, parsed


def _key_failure(exc: BaseException) -> str:
    """One line naming why the key was not issued, never a traceback.

    Connection Hub's caller errors carry a safe code and message (a Card login
    that could not be refreshed, 2026-09-28 16:14Z, raised from its token
    endpoint call); anything else is named by its type only, so no token or
    URL detail reaches the terminal.
    """

    from connection_hub.caller.errors import ConnectionHubClientError

    if isinstance(exc, ConnectionHubClientError):
        return f"{exc.message} ({exc.code})"
    if isinstance(exc, (DomainError, ValueError, OSError)):
        return str(exc)
    return f"the key could not be issued ({type(exc).__name__}); try again, and tell the coordinator if it repeats"


def _git_credential_command(args: Any, *, stdin: Any = None, stdout: Any = None) -> int:
    """git's credential helper (W371). A refusal prints nothing to stdout, so git asks no one else."""

    source = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    request = source.read()
    if args.action != "get":
        return 0
    try:
        session = _GitHubKeySession(args)
        repository = credential_repository(parse_credential_request(request), session.on_card)
        out.write(credential_answer(session.token(repository)))
    except Exception as exc:  # noqa: BLE001 - git gets no answer, and the reason by name, never a traceback
        code, availability = classify_failure(exc)
        if availability:
            detail = str(getattr(exc, "message", "") or "")
            print(
                f"pb GitHub key: owner key unavailable ({code}{': ' + detail if detail else ''}): "
                "retry when Connection Hub answers, or report it; no other credential is used",
                file=sys.stderr,
            )
        elif isinstance(exc, GitHubKeyRefused):
            print(f"pb GitHub key: {refusal_lines(exc.code, _refusal_owner(args), exc.message)}", file=sys.stderr)
        else:
            print(f"pb GitHub key: {_key_failure(exc)}", file=sys.stderr)
    return 0


def _run_utility_command(args: Any) -> int:
    """pb's own direct call for the approved secrets (never the relay queue), then the masked run."""

    from . import team_commands as tc
    from .go_utility import go_record
    from .run_utility import run_utility

    command = list(args.command_args or [])
    try:
        identity = _identity(args)
        config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
        channel = config.worker(identity)
        if channel is None:
            raise DomainError("work_worker_channel_missing",
                              "This session has no worker channel on this host: run pb worker listen first.")
        project_ref = _resolve_project_ref(args, config, SharedFieldStore(config.field_root), identity,
                                           required=True)
        utility_id = str(args.utility_id or "")
        code = str(args.code or "")
        secret_names = [name.strip() for name in str(args.secrets or "").split(",") if name.strip()]
        go = None
        if not code:
            if args.secrets is not None:
                raise DomainError("run_utility_go_record_invalid", "Go utilities use the secret names in their Utility record.")
            if not utility_id.startswith("knowledge:record-utility:"):
                raise DomainError("run_utility_go_unrecorded", "Name a recorded Go utility by its Utility record ID.")
            answer, _ = _core_view_ask(args, config, project_ref, "knowledge_read", tc.read_input(utility_id))
            record = tc.front_matter(tc.structured(answer))
            go = go_record(record)
            code = str(record.get("code") or "")
            secret_names = record.get("secrets") or []
            if not isinstance(secret_names, list) or not all(isinstance(name, str) for name in secret_names):
                raise DomainError("run_utility_go_record_invalid", "Record utility secret names as a list of strings.")
        elif args.secrets is None:
            raise DomainError("run_utility_script_secrets_required", "With --code, pass --secrets with the recorded names or an empty value.")
    except DomainError as exc:
        print(f"pb run-utility: {exc} ({exc.code})", file=sys.stderr)
        return 1
    project_channel = replace(channel, profile=channel.profile_for(project_ref))

    def call(action: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        envelope = asyncio.run(_coordinate_direct(config=config, channel=project_channel, action=action,
                                                  object_ref=project_ref, payload=dict(payload)))
        result = envelope.get("object") if isinstance(envelope, Mapping) else None
        return result if isinstance(result, Mapping) else {}

    cwd = Path.cwd()
    return run_utility(
        utility_id=utility_id, code=code, secrets=secret_names, go=go,
        command=command, call=call, clone=Path(args.clone).expanduser() if args.clone else cwd, cwd=cwd,
        host_id=str(getattr(config, "host_id", "") or ""), environ=os.environ,
        stdout=sys.stdout.buffer, stderr=sys.stderr.buffer)


def _do_command(args: Any) -> int:
    """W1250: run one of the project's own commands. The name is looked up in the project's command list, read through
    the serving machine; who may run it is checked; then run-utility runs the utility's pinned code with its approved
    secrets and pb do's own variables (PB_PROJECT_REF, PB_WORKER_NAME, PB_ITEM_KEY, PB_OUTPUT_DIR), and shows the
    command's result.json, masked like its output. Every run is logged; with --item, one note on that item."""

    import shutil
    import tempfile

    from . import team_commands as tc
    from .go_utility import go_record
    from .run_utility import run_utility

    log = logging.getLogger(__name__)
    name = str(args.name or "")
    started = time.monotonic()
    try:
        command_args = _do_split_options(args)
        identity = _identity(args)
        config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
        channel = config.worker(identity)
        if channel is None:
            raise DomainError("work_worker_channel_missing",
                              "This session has no worker channel on this host: run pb worker listen first.")
        field = SharedFieldStore(config.field_root)
        project_ref = _resolve_project_ref(args, config, field, identity, required=True)
        listed = _team_commands(args, config, field, identity, project_ref)
        command = tc.find(listed, name)
        if list(command["who"]) != list(tc.DEFAULT_WHO):
            context = _worker_project_context(config, field, project_ref, channel=channel, args=args)
            allowed, why = tc.may_run(command["who"], identity.worker_name, context)
            if not allowed:
                raise DomainError("command_not_allowed", f"{name}: {why}.", status=403)
        clone = Path(args.clone).expanduser() if args.clone else Path.cwd()
        top = subprocess.run(["git", "-C", str(clone), "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, check=False).stdout.strip() or str(clone)
        go = go_record(command) if "go" in command else None
        program = [] if go is not None else tc.program(command["code"], top)
    except DomainError as exc:
        log.warning("pb do refused command=%s code=%s", name, exc.code)
        print(f"pb do: {exc} ({exc.code})", file=sys.stderr)
        return 1
    project_channel = replace(channel, profile=channel.profile_for(project_ref))

    def call(action: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        envelope = asyncio.run(_coordinate_direct(config=config, channel=project_channel, action=action,
                                                  object_ref=project_ref, payload=dict(payload)))
        result = envelope.get("object") if isinstance(envelope, Mapping) else None
        return result if isinstance(result, Mapping) else {}

    output = Path(tempfile.mkdtemp(prefix="pb-do-"))
    output.chmod(0o700)
    item = str(args.item or "").strip()
    extra = {"PB_PROJECT_REF": project_ref, "PB_WORKER_NAME": identity.worker_name, "PB_OUTPUT_DIR": str(output),
             "PB_COMMAND": name, "PB_EXTENSION_CONTRACT": tc.CONTRACT}
    if item:
        extra["PB_ITEM_KEY"] = item
    log.info("pb do started worker_name=%s project=%s command=%s utility=%s code=%s item=%s",
             identity.worker_name, project_ref, name, command["utility_id"], command["code"], item or "-")
    try:
        code = run_utility(
            utility_id=command["utility_id"], code=command["code"], secrets=command["secrets"],
            command=[*program, *command_args], call=call, clone=clone, cwd=Path.cwd(), go=go,
            host_id=str(getattr(config, "host_id", "") or ""), environ=os.environ,
            stdout=sys.stdout.buffer, stderr=sys.stderr.buffer, extra_env=extra,
            result_path=output / "result.json", label="pb do")
    finally:
        shutil.rmtree(output, ignore_errors=True)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    outcome = {0: "done", 3: "waiting for approval"}.get(code, f"failed (exit {code})")
    log.info("pb do finished worker_name=%s project=%s command=%s utility=%s exit=%s outcome=%s ms=%d",
             identity.worker_name, project_ref, name, command["utility_id"], code, outcome, elapsed_ms)
    if item:
        _do_item_note(args, project_ref, item, f"ran `pb do {name}`: {outcome} ({elapsed_ms} ms), "
                                               f"by {identity.worker_name}.")
    return code


def _do_split_options(args: Any) -> list[str]:
    """pb do's own options written after the name (``pb do tasks.x --item W12 -- --since 1``), set on ``args``; the
    command's arguments are what follows the ``--``. Anything else before it is refused, so a typo never reaches the
    command as an argument."""

    rest = list(args.command_args or [])
    before, after = (rest[:rest.index("--")], rest[rest.index("--") + 1:]) if "--" in rest else (rest, [])
    options = {"--item": "item", "--clone": "clone", "--project-ref": "project_ref", "--wait-seconds": "wait_seconds"}
    i = 0
    while i < len(before):
        flag, _, inline = before[i].partition("=")
        if flag not in options or (not inline and i + 1 >= len(before)):
            raise DomainError("command_arguments_invalid",
                              f"{before[i]!r} isn't one of pb do's options (--item, --clone, --project-ref, "
                              "--wait-seconds); the command's own arguments go after --.", status=400)
        value = inline or before[i + 1]
        if flag == "--wait-seconds":
            try:
                value = float(value)
            except ValueError:
                raise DomainError("command_arguments_invalid",
                                  f"--wait-seconds takes a number of seconds, not {value!r}.", status=400) from None
        setattr(args, options[flag], value)
        i += 1 if inline else 2
    return after


def _do_item_note(args: Any, project_ref: str, item: str, text: str) -> None:
    """One note on the item a pb do run named; a note that can't be written is said, never a failed run."""

    try:
        found = _coordinate_invoke(args, action="project.plan.item", object_ref=project_ref,
                                   payload={"item_key": item})
        obj = found.get("object") if isinstance(found.get("object"), Mapping) else found
        work_ref = str(obj.get("identity_ref") or obj.get("work_ref") or "")
        revision = int(obj.get("revision") or 0)
        if not work_ref or not revision:
            raise DomainError("command_item_unknown", f"{item} wasn't found in the plan.")
        _coordinate_invoke(args, action="plan.note.append", object_ref=project_ref,
                           payload={"work_ref": work_ref, "text": text, "expected_revision": revision,
                                    "idempotency_key": f"pb-do-{new_id('note')}"})
    except DomainError as exc:
        logging.getLogger(__name__).warning("pb do item note not written item=%s code=%s", item, exc.code)
        print(f"pb do: the note on {item} wasn't written ({exc.code}).", file=sys.stderr)


def _gh_command(args: Any) -> int:
    """gh with the owner's GitHub key for one command (W371); the token lives in its environment only."""

    gh_args = list(args.gh_args or [])
    if gh_args[:1] == ["--"]:
        gh_args = gh_args[1:]
    origin = ""
    try:
        found = subprocess.run(
            ["git", "remote", "get-url", "origin"], capture_output=True, text=True, timeout=10, check=False
        )
        origin = found.stdout.strip() if found.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        origin = ""
    repository = gh_repository(gh_args, origin)
    if not repository:
        print("pb GitHub key: name the repository with -R owner/name, or run inside a clone of it.", file=sys.stderr)
        return 2
    try:
        token = _GitHubKeySession(args).token(repository)
    except Exception as exc:  # noqa: BLE001 - gh does not run, and the reason is named
        code, availability = classify_failure(exc)
        if availability:
            # A deploy key opens no pull request: gh has no fallback.
            detail = str(getattr(exc, "message", "") or "")
            print(
                f"pb GitHub key: owner key unavailable ({code}{': ' + detail if detail else ''}): "
                "run it again when Connection Hub is back, "
                "or push with `pb worker push ...` and ask the coordinator to open the pull request",
                file=sys.stderr,
            )
        elif isinstance(exc, GitHubKeyRefused):
            print(f"pb GitHub key: {refusal_lines(exc.code, _refusal_owner(args), exc.message)}", file=sys.stderr)
        else:
            print(f"pb GitHub key: {_key_failure(exc)}", file=sys.stderr)
        return 1
    try:
        # W762: the token must act as the Card's account before gh may use it.
        asyncio.run(verified_login(token))
    except GitHubKeyRefused as exc:
        print(f"pb GitHub key: {exc.message} ({exc.code}); gh was not run", file=sys.stderr)
        return 1
    # W762: the real gh binary, never a PATH wrapper that could swap the token.
    gh = find_gh()
    if not gh:
        print("pb GitHub key: no gh binary found in its install locations (gh_executable_unusable); "
              "a gh script or PATH wrapper is never used.", file=sys.stderr)
        return 127
    env = dict(os.environ)
    for name in ("GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        env.pop(name, None)
    env["GH_TOKEN"] = token.token
    try:
        return subprocess.call([gh, *gh_forwarded_args(gh_args)], env=env)
    except FileNotFoundError:
        print("pb GitHub key: gh is not installed on this machine.", file=sys.stderr)
        return 127


def _refusal_owner(args: Any) -> str:
    """The agent owner's name for a refusal sentence (W1393), or "" when this host cannot read it."""

    try:
        config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
        return owner_name(SharedFieldStore(config.field_root), _identity(args).worker_name)
    except Exception:  # noqa: BLE001 - the sentence then says "this agent's owner"
        return ""


def _push_refusal_text(args: Any, exc: BaseException, code: str) -> str:
    """Why the push did not run: the owner-named sentence for a GitHub key refusal, the code under details."""

    message = str(getattr(exc, "message", "") or code)
    if isinstance(exc, GitHubKeyRefused):
        return refusal_lines(code, _refusal_owner(args), message)
    return f"{message} ({code})"


def _card_push_refusal(
    args: Any, remote: str, url: str, push_args: list[str], git_out: Callable[..., str]
) -> str:
    """Why an owner-key push must not run, or "" when the Card's account and identity hold (W762).

    The clone must be stamped; the key must act as the Card's account; the
    stamp and user.email must be the Card's; only pb's helper may answer for
    github.com; and every commit this push adds must carry the Card's email.
    """

    if not git_out("config", "--get", STAMP_ACCOUNT_KEY):
        return ("this clone carries no Card account (clone_unstamped): run "
                "`pb worker workspace-report --set-identity`, or ask the coordinator")
    try:
        session = _GitHubKeySession(args)
    except Exception as exc:  # noqa: BLE001 - refused by name
        code, _availability = classify_failure(exc)
        return _push_refusal_text(args, exc, code)
    # Exactly this session's helper, so the key proven here is the one git uses.
    extra = git_out("config", "--get-regexp", r"^http\..*extraheader$")
    if _active_github_helpers(".") != [session.helper()] or extra:
        return ("another credential, or another session's helper, can answer for github.com in this clone "
                "(clone_credential_override)")
    try:
        token = session.token(repository_name(url))
        asyncio.run(verified_login(token))
    except Exception as exc:  # noqa: BLE001 - refused by name, never the token
        code, _availability = classify_failure(exc)
        return _push_refusal_text(args, exc, code)
    stamp, email = git_out("config", "--get", STAMP_ACCOUNT_KEY), git_out("config", "--get", "user.email")
    if stamp.lower() != token.login.lower() or email != token.commit_email:
        return (f"this clone acts as {stamp or '-'} <{email or '-'}> but the Card names "
                f"{token.login} <{token.commit_email}> (card_account_mismatch)")
    selections = _push_selections(remote, push_args, git_out)
    if isinstance(selections, str):
        return selections
    wrong: list[str] = []
    for selection in selections:
        try:
            found = subprocess.run(
                ["git", "log", "--format=%h %ae %ce", *selection, "--not", f"--remotes={remote}"],
                capture_output=True, text=True, timeout=30, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            found = None
        # A log that could not be read is never "no new commits" (Root's review of 1ee2b202).
        if found is None or found.returncode != 0:
            return (f"the commits this push sends could not be read ({' '.join(selection)}); "
                    "nothing was pushed (push_selection_unverified)")
        for line in found.stdout.splitlines():
            short, author, committer = (line.split(" ") + ["", "", ""])[:3]
            if author != token.commit_email or committer != token.commit_email:
                wrong.append(f"{short} {author}/{committer}")
    if wrong:
        return ("new commits are not authored and committed as the Card's email "
                f"{token.commit_email}: {', '.join(wrong[:10])} (push_commit_identity_mismatch)")
    return ""


def _push_selections(remote: str, push_args: list[str], git_out: Callable[..., str]) -> list[list[str]] | str:
    """The `git log` revision selections for every ref this push can send, or a named refusal (W762).

    Covers what git itself would send: the command's refspecs, or else the
    remote's configured `remote.<name>.push` (and `mirror`), or else the
    current branch (`push.default=matching` sends every matching branch);
    `--all`/`--branches`/`--mirror`/`--tags` flags; a wildcard source through
    `--glob`. A selection that cannot be resolved this way is refused.
    """

    flags = {"--all": ["--branches"], "--branches": ["--branches"], "--mirror": ["--all"], "--tags": ["--tags"]}
    selections = [flags[arg] for arg in push_args if arg in flags]
    after = push_args[push_args.index(remote) + 1:] if remote in push_args else []
    specs = [spec for spec in after if not spec.startswith("-")]
    if not specs and not selections:
        if git_out("config", "--bool", "--get", f"remote.{remote}.mirror") == "true":
            return [["--all"]]
        specs = [spec for spec in git_out("config", "--get-all", f"remote.{remote}.push").split("\n") if spec]
        if not specs:
            matching = git_out("config", "--get", "push.default") == "matching"
            return [["--branches"]] if matching else [["HEAD"]]
    for spec in specs:
        if spec in (":", "+:"):
            # The special matching refspec: every branch both sides have. Checking all
            # local branches covers it (Root's review of 02b6bb78); it is no deletion.
            selections.append(["--branches"])
            continue
        source = spec.split(":", 1)[0].lstrip("+")
        if not source:
            continue  # a deletion (":dst") sends no commits
        if source.startswith("^"):
            return f"negative refspec {spec} is not checked by pb; push without it (push_selection_unsupported)"
        if "*" in source:
            if not source.startswith("refs/"):
                return f"wildcard refspec {spec} must name full refs/...; nothing was pushed (push_selection_unsupported)"
            selections.append([f"--glob={source}"])
        else:
            selections.append([source])
    return selections or [["HEAD"]]


# How recent the owner key's last answer must be for a failed push to name it.
PUSH_KEY_ANSWER_SECONDS = 600


def _push_log_project(args: Any) -> str:
    """The project a push goes with, for its log lines: resolved from the host's local state, else the flag."""

    explicit = str(getattr(args, "project_ref", "") or "")
    try:
        identity = _identity(args)
        config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
        field = SharedFieldStore(config.field_root)
        # Review of #1056: the same fallback as the push itself (required=True), the one attended project, read
        # directly so the log path adds no resolution-refused line of its own.
        return (_resolve_project_ref(args, config, field, identity, required=False)
                or _attended_project_ref(field, str(getattr(identity, "worker_name", "") or "")))
    except Exception:  # noqa: BLE001 - logging only; the push decides with its own resolution
        return explicit


def _push_command(args: Any) -> int:
    """`git push` with the owner's key or not at all (W371, W416).

    The project's route rule (operator, recorded in the project's route
    rules): "Do not use a deploy key, provider account or another owner's
    credentials when the platform-owner GitHub route is unavailable." So a
    failed push is returned as it is and never retried another way. When the
    key's last answer for the repository, within the last ten minutes, was a
    failure, the push names it: unavailable (Connection Hub unreachable, a
    5xx, a timeout) or refused (not_attending, card_denies, github_not_linked...).

    W1098: every push decides before anything is written, as `--owner-key-only`
    (W454, now a no-op) did: the named remote (default origin) must push over
    HTTPS only, which only the owner key's credential helper answers, and git's
    own repository options (`--repo`) are refused. Each refusal names its code
    to the person and logs it with the step.
    """

    push_args = list(args.git_args or [])
    if push_args[:1] == ["--"]:
        push_args = push_args[1:]

    def git_out(*command: str) -> str:
        try:
            found = subprocess.run(["git", *command], capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return found.stdout.strip() if found.returncode == 0 else ""

    # W1098 (the operator, 2 Dec 2026 ~23:07Z, on the deploy-key fallback: "ohh yes remove that backdoor"):
    # every push goes over HTTPS with the owner's key, as --owner-key-only did. The flag stays as a no-op for old
    # scripts; no push ever goes over SSH or through the machine's deploy key.
    log = logging.getLogger(__name__)
    # Review of #1047: every push log line names the worker and the project the push goes with, resolved
    # locally as the credential helper resolves it (the clone's folder, else --project-ref, else the one attended
    # project); no network call, and a failed resolution never changes the push's own outcome.
    try:
        worker = _identity(args).worker_name
    except Exception:  # noqa: BLE001 - an unresolved session is logged as "-"
        worker = ""
    who = f"worker={worker or '-'} project={_push_log_project(args) or '-'}"

    def refuse(code: str, text: str, **ids: str) -> int:
        detail = " ".join(f"{key}={value}" for key, value in ids.items() if value)
        log.warning("pb push refused step=push code=%s %s %s", code, who, detail)
        if "\n  details: " in text:
            # A GitHub key refusal (W1393): the owner-named sentence, then every code on the details line only.
            sentence, details = text.split("\n  details: ", 1)
            print(f"pb GitHub key: {sentence} Nothing was pushed.\n  details: {details}, {code}", file=sys.stderr)
            return 2
        print(f"pb GitHub key: {text}; nothing was pushed ({code})", file=sys.stderr)
        return 2

    if any(arg == "--repo" or arg.startswith("--repo=") for arg in push_args):
        # Review of #1047: git push --repo=<url> bypasses the named-remote check.
        return refuse("work_push_repo_option", "name a remote, not --repo")
    remotes_now = set(git_out("remote").split())
    named = next((arg for arg in push_args if not arg.startswith("-")), "")
    if named and named not in remotes_now:
        return refuse("work_push_remote_unknown",
                      "a push needs the remote named first, for example `pb worker push -- origin <branch>`")
    target = named or "origin"
    urls = git_out("remote", "get-url", "--push", "--all", target).split()
    if not urls or not all(url.startswith("https://") for url in urls):
        return refuse("work_push_not_https",
                      f"pb pushes over HTTPS only, with the owner's key; {target} pushes to "
                      f"{', '.join(urls) or 'nothing'}. Run `pb worker connect-project` to move the clone to HTTPS",
                      remote=target)
    refused = _card_push_refusal(args, target, urls[0], push_args if named else [target, *push_args], git_out)
    if refused:
        # A GitHub key refusal ends with its own details line; any other refusal ends with "(code)".
        last = refused.rsplit("\n", 1)[-1].strip()
        if last.startswith("details: "):
            card_code = last.removeprefix("details: ")
        else:
            card_code = refused.rsplit("(", 1)[-1].rstrip(")") if refused.endswith(")") else ""
        return refuse("work_push_card_refused", refused, remote=target, card_code=card_code)
    # W1169: a push that would fail the repository's PM Center index check never reaches GitHub (every such failure
    # mailed the operator). No bypass: regenerating the index is the fix.
    from .push_index_check import stale_projects

    stale = stale_projects(push_args, target, git_out)
    if stale:
        first_stale = stale[0]
        others = f" (and {len(stale) - 1} more)" if len(stale) > 1 else ""
        return refuse(
            "work_push_index_stale",
            f"{first_stale['project']}'s PM Center index is older than its changes{others}: run "
            f"`{first_stale['fix']}`, commit the index, then push again",
            remote=target, project=first_stale["project"],
        )
    first = subprocess.call(["git", "push", *push_args])
    if first == 0:
        log.info("pb push done %s remote=%s", who, target)
        return 0
    log.warning("pb push failed step=push code=work_push_failed %s remote=%s exit=%s", who, target, first)

    remotes = set(git_out("remote").split())
    target = next((arg for arg in push_args if not arg.startswith("-") and arg in remotes), "origin")
    repository = repository_name(git_out("remote", "get-url", target))
    if not repository:
        return first
    try:
        session = _GitHubKeySession(args)
        outcome = session.field.read_github_key_outcome(
            session.identity.worker_name, parse_ref(session.project_ref).object_id, repository
        )
    except Exception:  # noqa: BLE001 - without the record, git's own error stands
        return first
    recent = False
    try:
        at = datetime.fromisoformat(str(outcome.get("at") or "").replace("Z", "+00:00"))
        recent = (datetime.now(timezone.utc) - at).total_seconds() <= PUSH_KEY_ANSWER_SECONDS
    except ValueError:
        recent = False
    if not recent or not outcome.get("code"):
        return first
    if not outcome.get("availability"):
        # W1393: a refusal says whose GitHub is missing and the one fix; the code under details.
        print(
            f"pb GitHub key: {refusal_lines(str(outcome['code']), owner_name(session.field, session.identity.worker_name))}"
            "\n  Nothing was pushed through the deploy key or another credential.",
            file=sys.stderr,
        )
        return first
    print(
        f"pb GitHub key: owner key unavailable ({outcome['code']}): nothing was pushed through the deploy key "
        "or another credential; retry when the key answers, or report it",
        file=sys.stderr,
    )
    return first


def _connect_project_command(args: Any, config: Any, field: Any, identity: Any) -> dict[str, Any]:
    """pb worker connect-project: Part 2 of connecting a machine, for one attended project (W304 finding 19)."""

    project_ref, parsed, record, workspace, alias, email = _project_workspace(args, config, field, identity)
    Path(workspace).mkdir(parents=True, exist_ok=True)
    ssh_dir = Path(args.ssh_dir).expanduser() if args.ssh_dir else Path.home() / ".ssh"
    try:
        key_session: _GitHubKeySession | None = _GitHubKeySession(args)
    except (DomainError, ValueError, OSError):
        key_session = None
    connector = Connector(
        Machine(host_id=str(config.host_id), ssh_dir=ssh_dir),
        Path(workspace),
        timeout=max(1.0, float(args.timeout_seconds)),
        transfer_timeout=max(1.0, float(getattr(args, "transfer_timeout_seconds", 1800.0))),
        # W371: the owner's GitHub key first; the deploy key when it is refused.
        github_key=key_session.token if key_session is not None else None,
        helper=key_session.helper() if key_session is not None else "",
        alias_name=alias,
        project_ref=project_ref,
        owner=owner_name(field, identity.worker_name),
    )
    rows = connect_repositories(connector, record.get("repositories") or [])
    # W371: the owner's commit email on My Card, when the key was issued, is the one commits carry.
    email = connector.commit_email or email
    # The workspace report follows, the commit identity set in each clone when the project names one.
    report_args = argparse.Namespace(**{**vars(args), "set_identity": bool(alias and email), "no_verify": False})
    reported = _workspace_report_command(
        report_args,
        config,
        field,
        identity,
        commit_email=connector.commit_email,
        account=connector.account,
        # W762: connect-project already asked the Card's key; no second ask.
        card_checked=not (connector.commit_email and connector.account),
        # Fixed texts only (never a path): the board shows them under "not reachable yet".
        reasons={str(row["alias"]): str(row["report_reason"]) for row in rows if row.get("report_reason")},
    )
    # W370: every file the card lists must be in these clones once they are set up.
    listed = field.read_project_files(parsed.object_id)
    missing = missing_files(workspace, listed) if listed.get("known") else []
    project_folder = ""
    if not rows:
        # W1179: no repository; name the project's folder here when its knowledge is kept on this machine.
        knowledge = field.read_project_knowledge(parsed.object_id)
        if knowledge.get("known"):
            place = knowledge_context(workspace, {"files": listed.get("files") or [], "knowledge": knowledge},
                                      alias, this_host=str(config.host_id))
            if place["knowledge_state"] == "present":
                project_folder = str(place["knowledge_local_path"])
    next_text = next_step(rows, project_folder=project_folder)
    if missing:
        next_text += (
            " Tell the coordinator each project file that is not in your clone, with its alias and path: "
            + "; ".join(f"{item['alias']}:{item['path']} ({item['state']})" for item in missing)
            + "."
        )
    return {
        "worker": identity.worker_name,
        "project_ref": project_ref,
        "workspace": workspace,
        "host_id": str(config.host_id),
        **({"project_folder": project_folder} if project_folder else {}),
        **(
            {"project_files_missing": [{k: item[k] for k in ("purpose", "alias", "path", "state")} for item in missing]}
            if listed.get("known")
            else {}
        ),
        "connected": [
            {key: value for key, value in row.items() if key not in {"grant", "report_reason"}} for row in rows
        ],
        "grants": [row["grant"] for row in rows if row.get("grant")],
        **({"commit_identity": {"name": alias, "email": email}} if alias and email else {}),
        "workspace_report": {
            "repositories": reported["repositories"],
            "on_board": reported["on_board"],
        },
        "next": next_text,
        "rule": (
            "Run it again after the person adds the keys: a repository this machine reaches is cloned, "
            "or fetched and, when it is on its default branch, fast-forwarded. A clone is never switched to "
            "another branch and never forced. Revoking keys is add-a-worker-host step 7."
        ),
    }


def _project_folder(workspace: str, channel: Any, project_ref: str) -> str:
    """Where ``project_ref``'s clones, files block, wt/, rv/ and scratch/ live for this agent (W1060).

    Every further project, and the first once migrated, has ``<alias>/<project>/``;
    otherwise the agent's own folder. Every command that acts for a project resolves
    its folder here, so connect-project, context, the files signals, the journal
    and the sweep agree.
    """

    uses_project_folder = getattr(channel, "uses_project_folder", None)
    if not (workspace and project_ref and callable(uses_project_folder) and uses_project_folder(project_ref)):
        return workspace
    from .host_config import project_workspace_folder

    folder = project_workspace_folder(workspace, project_ref)
    Path(folder).mkdir(parents=True, exist_ok=True)
    return folder


def _agent_workspace_for(config: Any, identity: Any, project_ref: str = "") -> str:
    recorded = config.worker(identity)
    workspace = agent_workspace(
        config,
        recorded=str(getattr(recorded, "working_directory", "") or ""),
        alias=str(getattr(recorded, "worker_alias", "") or ""),
        worker_name=identity.worker_name,
    )[0]
    return _project_folder(workspace, recorded, project_ref)


def _observed_project_attendance(worker: Mapping[str, Any]) -> set[str] | None:
    """Distinguish a fresh registration from an observed empty attendance set."""
    if not str(worker.get("attendances_observed_at") or "").strip():
        return None
    return set(worker.get("attended_project_refs") or [])


def _reconcile_workspace_project_blocks(config: HostRelayConfig, channel: WorkerChannelConfig | None, attended: set[str]) -> None:
    from .host_config import project_workspace_folder
    from .relay_core_view import directory_lock
    from .workspace_instructions import remove_unattended_project_blocks

    if channel is None:
        return
    workspace, _, _ = agent_workspace(
        config, recorded=channel.working_directory, alias=channel.worker_alias, worker_name=channel.worker_name,
    )
    if not workspace:
        return
    root = Path(workspace)
    if root.is_symlink() or root.name != channel.worker_alias:
        return
    try:
        project_ids = {parse_ref(ref).object_id for ref in attended}
        folders = {root}
        for ref in attended | set(channel.project_profiles):
            if channel.uses_project_folder(ref):
                folders.add(Path(project_workspace_folder(root, ref)))
        for folder in sorted(folders):
            if folder.is_symlink() or not folder.is_dir():
                continue
            with directory_lock(folder):
                remove_unattended_project_blocks(
                    folder, alias=channel.worker_alias, attended_project_ids=project_ids,
                )
    except (DomainError, OSError, UnicodeError) as exc:
        logging.getLogger(__name__).warning(
            "pb could not reconcile workspace project imports: %s", type(exc).__name__,
        )


def _record_project_files_seen(config: Any, field: Any, identity: Any, project_ref: str) -> None:
    try:
        project_id = parse_ref(project_ref).object_id
        record = field.read_project_files(project_id)
    except DomainError:
        return
    if not record.get("known"):
        return
    field.record_project_files_seen(
        identity.worker_name,
        project_id,
        files_revision=int(record.get("files_revision") or 0),
        files=files_fingerprint(_agent_workspace_for(config, identity, project_ref), record),
    )


def _context_behind_signals(workspace: str, config: Any, identity: Any, project_ref: str,
                            project_id: str) -> list[dict[str, Any]]:
    """W1190 C: say once per receive that the agent's context is behind its PM Center data place.

    The relay notes the data place's newest commit every ``CONTEXT_CHECK_SECONDS``; while it differs from the commit
    of the agent's current context view, each receive repeats this until ``pb worker context`` reads the new one
    (which also re-links the skills). Nothing is read from the network here.
    """

    from .relay_core_view import context_behind

    try:
        folder = _project_folder(workspace, config.worker(identity), project_ref)
        behind = context_behind(Path(folder) / ".pb", project_id)
    except (DomainError, OSError):
        return []
    if behind is None:
        return []
    seen, newest = behind
    return [{
        "kind": "project.context.changed",
        "project_ref": project_ref,
        "seen_commit": seen,
        "newest_commit": newest,
        "next": (
            "The project's PM Center data place moved on from " + seen[:12] + " to " + newest[:12]
            + ": its instructions or skills may have changed. Run `pb worker context --project-ref " + project_ref
            + "` before you go on."
        ),
    }]


def _with_project_files_signals(received: dict[str, Any], config: Any, field: Any, identity: Any) -> dict[str, Any]:
    """Name the project files that changed since this agent last read them (W370).

    Operator, 2026-09-27: when a file changes, or one is added to the list,
    agents are told on their next check and reread it. A content change
    counts once this agent's clone has it. The signal repeats on each receive
    until the agent reads `pb worker context` again.
    """

    signals = list(received.get("signals") or [])
    try:
        workspace = _agent_workspace_for(config, identity)
    except DomainError:
        return received
    for project in received.get("projects") or []:
        if not isinstance(project, Mapping) or project.get("state") == "not_on_this_host":
            continue
        project_ref = str(project.get("project_ref") or "")
        try:
            project_id = parse_ref(project_ref).object_id
        except DomainError:
            continue
        signals.extend(_context_behind_signals(workspace, config, identity, project_ref, project_id))
        try:
            record = field.read_project_files(project_id)
        except DomainError:
            continue
        if not record.get("known"):
            continue
        seen = field.read_project_files_seen(identity.worker_name, project_id)
        project_workspace = _project_folder(workspace, config.worker(identity), project_ref)
        changes = changed_files(seen, record, files_fingerprint(project_workspace, record))
        if changes:
            signals.append(
                {
                    "kind": "project.files.changed",
                    "project_ref": project_ref,
                    "changes": changes,
                    "next": (
                        "Run `pb worker context --project-ref "
                        + project_ref
                        + "` and reread the files named here before you go on."
                    ),
                }
            )
    if signals:
        received = {**received, "signals": signals}
    return received


def _review_routing(args: Any) -> dict[str, Any]:
    """The W326 reviewer flags of a report, as submit_assignment_report takes them."""

    return {
        "review_reviewer": getattr(args, "reviewer", None),
        "review_merged": getattr(args, "merged", None),
        "review_deploy": getattr(args, "deploy", None),
        "review_nothing_to_deploy": bool(getattr(args, "nothing_to_deploy", False)),
    }


def _worker_info_command(args: Any, field: Any, identity: Any) -> dict[str, Any]:
    """pb worker info show|write|clear: the agent's one-line note, sent on the relay's next heartbeat (W330).

    Each change names its verb, so a command that reads the line never writes
    it: a bare argument is refused, not taken as a new line (operator, 2026-10-01).
    """

    action = args.action or "show"
    if action not in {"show", "write", "clear"}:
        raise DomainError(
            "field_worker_info_arguments",
            "Name the action: pb worker info show, pb worker info write \"<line>\", or pb worker info clear.",
        )
    if action in {"show", "clear"} and args.text is not None:
        raise DomainError("field_worker_info_arguments", f"pb worker info {action} takes no text.")
    if action == "write":
        if args.text is None or not str(args.text).strip():
            raise DomainError(
                "field_worker_info_arguments",
                "Give the line in quotes: pb worker info write \"<line>\".",
            )
        info = field.set_worker_info(identity.worker_name, args.text)
    elif action == "clear":
        info = field.set_worker_info(identity.worker_name, "")
    else:
        info = field.worker_info(identity.worker_name)
    text = str(info.get("text") or "")
    published = info.get("published_text")
    on_board = published is not None and published == text
    return {
        "worker": identity.worker_name,
        "info_text": text,
        "info_set_at": str(info.get("set_at") or ""),
        "on_board": on_board,
        "rule": (
            "Never set: no card shows a line for this agent."
            if not info
            else (
                ("Cleared on the board." if not text else "The board shows this line on every card of this agent.")
                if on_board
                else (
                    "Recorded. The relay sends it with its next heartbeat, within about two minutes; "
                    "run pb worker info show to see on_board = True."
                )
            )
        ),
    }


def _busy_until_payload(args: Any) -> dict[str, Any]:
    """The worker.estimate payload for pb worker busy-until, or the refusal, before any request."""

    if args.clear and (args.until or args.note):
        raise DomainError(
            "work_worker_estimate_arguments",
            "--clear takes no time and no note.",
        )
    if not args.clear and not args.until:
        raise DomainError(
            "work_worker_estimate_arguments",
            "Give the UTC time you expect to finish by, with --note, or --clear.",
        )
    # W1060: an estimate may name one attended project; the relay then sends it with that
    # project's own Card, which the board requires for a further project.
    project = {"project_ref": str(args.project_ref).strip()} if str(getattr(args, "project_ref", "") or "").strip() else {}
    if args.clear:
        return {"busy_until": "", **project}
    if not str(args.note or "").strip():
        raise DomainError(
            "work_worker_estimate_note_required",
            "An estimate names the work in one line: pass --note.",
        )
    return {"busy_until": args.until, "note": _prose_from(args.note, None), **project}


def _worker_command(args: Any) -> dict[str, Any]:
    if args.worker_command == "authorize":
        path = resolve_host_config_path(getattr(args, "config", None))
        return asyncio.run(
            authorize_worker_profile(
                path,
                profile_name=args.profile,
                wait_seconds=args.wait_seconds,
                no_open=args.no_open,
                callback_port=args.callback_port,
                device=args.device,
                replace_card=args.replace_card,
                coordinator=args.coordinator,
                project_ref=getattr(args, "project_ref", "") or "",
                forget=bool(getattr(args, "forget", False)),
            )
        )
    if args.worker_command == "forget-card":
        from .forget_card import forget_card

        # The session's identity whenever one resolves, profile or not: an
        # agent acts on its own channel only (review P2). Without one, this is
        # a person's host terminal, and the named profile is used.
        # As _reference_migration_lease_owner: only an absent identity, with no
        # runtime identity named, is a host terminal; an invalid or incomplete
        # identity refuses (review of AE #947).
        explicit_identity = bool(
            str(getattr(args, "runtime_kind", "") or "").strip()
            or str(getattr(args, "runtime_session_id", "") or "").strip()
        )
        try:
            identity = _identity(args)
        except DomainError as exc:
            if (
                explicit_identity
                or exc.code != "field_agent_session_identity_required"
                or not str(args.profile or "").strip()
            ):
                raise
            identity = None
        return asyncio.run(
            forget_card(
                resolve_host_config_path(getattr(args, "config", None)),
                profile=args.profile,
                identity=identity,
                access_id=args.access_id,
            )
        )
    if args.worker_command == "list":
        path = resolve_host_config_path(getattr(args, "config", None))
        config = HostRelayConfig.load(path)
        return {
            "config": str(path),
            "workers": SharedFieldStore(config.field_root).list_workers(),
        }
    if args.worker_command == "claude-profile" and getattr(args, "claude_profile_command", "") == "unattended":
        # W1167: the person's choice, recorded in the profile; pb procedure install applies it.
        from .claude_settings import set_unattended_choice

        chosen = set_unattended_choice(args.config_dir, on=bool(args.unattended), by="person")
        return {**chosen, "next": "pb procedure install --target claude-code --claude-config-dir " + shlex.quote(chosen["config_dir"])}
    if args.worker_command == "claude-profile":
        from .claude_profile_commands import claude_profile_command

        return claude_profile_command(args, config_path=resolve_host_config_path(getattr(args, "config", None)))
    if args.worker_command == "wake-recover":
        from .wake_recovery import recover_worker_wake

        path = resolve_host_config_path(getattr(args, "config", None))
        config = HostRelayConfig.load(path)
        return recover_worker_wake(
            config,
            worker_name=str(args.worker or "").strip(),
            wake_id=str(args.wake_id or "").strip(),
            requested_by=str(args.requested_by or "").strip() or f"host:{config.host_id}",
        )
    identity = _identity(args)
    if args.worker_command == "whoami":
        return {
            "runtime_kind": identity.runtime_kind,
            "runtime_session_id": identity.runtime_session_id,
            "worker_identity": identity.worker_identity,
            "worker_name": identity.worker_name,
            "identity_rule": "runtime_kind + native resumable session id",
            "channel": _whoami_channel(args, identity),
        }
    path = resolve_host_config_path(getattr(args, "config", None))
    config = HostRelayConfig.load(path)
    channel = config.worker(identity)
    field = SharedFieldStore(config.field_root)
    if args.worker_command == "listen":
        from .agent_session import default_profile_name

        profile_name = (
            channel.profile
            if channel is not None
            else default_profile_name(identity, config.profile_scope)
        )
        profile = inspect_profile_metadata(config, profile_name)
        same_active_channel = bool(
            channel is not None
            and channel.profile == profile_name
            and channel.state == "active"
        )
        previous_alias = channel.worker_alias if channel is not None else ""
        if identity.runtime_kind == "claude-code" and channel is None:
            # W763, operator 2026-10-12: "we re not going to work wit unscoped
            # claude agents." A new Claude session enrolls only from its
            # account's own folder. An enrolled one not yet moved still
            # listens, so the move itself can run.
            _require_claude_profile_for_new_session()
        channel = enroll_worker_channel(
            path,
            identity=identity,
            profile=profile_name,
            worker_alias=args.alias,
            capabilities=args.capability,
            authorized=same_active_channel,
            working_directory=str(Path.cwd().resolve()),
            # W304 finding 29: the runtime's real start line, for the card's resume command.
            runtime_launch=capture_runtime_launch(identity.runtime_kind),
            # W763: the Claude account profile this session runs under.
            claude_profile=(
                (lambda existing: capture_claude_profile(existing=existing))
                if identity.runtime_kind == "claude-code"
                else None
            ),
        )
        try:
            previous_worker = field.read_worker(identity.worker_name)
        except DomainError as exc:
            if exc.code != "field_record_not_found":
                raise
            previous_worker = {}
        previous_authorization = (
            dict(previous_worker.get("authorization") or {})
            if isinstance(previous_worker.get("authorization"), dict)
            else {}
        )
        authorization_state = (
            "active" if channel.state == "active" else str(profile["state"])
        )
        if (
            channel.state != "active"
            and profile["state"] != PROFILE_METADATA_ABSENT
            and previous_authorization.get("state")
            not in {None, "", "active", PROFILE_METADATA_ABSENT}
        ):
            authorization_state = str(previous_authorization["state"])
        field.register_worker(
            worker_name=identity.worker_name,
            worker_alias=channel.worker_alias,
            worker_identity=identity.worker_identity,
            runtime_kind=identity.runtime_kind,
            runtime_session_id=identity.runtime_session_id,
            capabilities=channel.capabilities,
            authority_label=f"connection-hub:{channel.profile}",
            host_id=config.host_id,
            host_label=config.host_label,
            host_kind=config.host_kind,
            relay_id=f"{config.relay_id}-{identity.worker_name}",
            reconcile_ceiling_seconds=config.reconcile_ceiling_seconds,
            control_plane_state=(
                "authorized_waiting_for_relay"
                if channel.state == "active"
                else "pending_authorization"
            ),
            authorization_state=authorization_state,
            authorization_reason=(
                "relay_proved_problem_board_card"
                if channel.state == "active"
                else "profile_metadata_not_authority"
            ),
            authorization_action=(
                ""
                if channel.state == "active"
                else str(previous_authorization.get("action") or "authorize")
            ),
        )
        attended = _observed_project_attendance(previous_worker)
        if attended is not None:
            _reconcile_workspace_project_blocks(config, channel, attended)
        listening = listen_worker_input(
            field,
            worker_name=identity.worker_name,
            check_interval_seconds=args.check_interval,
            session_binding=capture_session_binding(
                identity.runtime_kind, identity.runtime_session_id
            ),
        )
        result = {
            "config": str(path),
            "channel": channel.to_mapping(),
            "authorization": profile,
            "listening": listening,
        }
        if channel.working_directory:
            # W262: this agent's own workspace under the host's agent root.
            # Its sessions start there; a session started elsewhere still
            # works from it, never from where it was started.
            result["workspace"] = channel.working_directory
            if not is_inside(Path.cwd(), channel.working_directory):
                result["workspace_note"] = (
                    f"Your workspace is {channel.working_directory}: create it if needed, work "
                    "from it, and start this agent's sessions there. Never choose another folder."
                )
        if getattr(args, "alias", None) and channel.worker_alias and channel.worker_alias != previous_alias:
            # W304 U6: the board keeps an existing alias on every publish, so
            # a rename is a request the relay carries on the next heartbeat.
            field.request_worker_alias(identity.worker_name, channel.worker_alias)
        board_alias = _board_alias_view(field, identity.worker_name)
        if board_alias:
            result["board_alias"] = board_alias
        procedure = _runtime_procedure_state(identity.runtime_kind)
        if procedure:
            result["procedure"] = procedure
        if channel.state != "active":
            # W913: a session on a named KDCube profile (PB_PROFILE or
            # --profile) prints --profile <name>, so the second terminal reaches
            # the same board; an explicit --config path keeps --config.
            authorize = authorization_command(
                channel.profile,
                selection=selection_arguments(path, target_id=config.target_id)
                if getattr(args, "kdcube_profile_selected_by", "") or os.environ.get(PROFILE_ENV)
                else (["--config", str(path)] if getattr(args, "config", None) else []),
            )
            result["next"] = {
                "requires_user_action": True,
                "requires_user_consent": (
                    profile["state"] == PROFILE_METADATA_ABSENT
                    or authorization_state == "credential_expired_or_invalid"
                ),
                "authorize": authorize,
                "after_authorization": "No second enrollment is required.",
                "relay_status": ["pb", "relay-service", "status"],
                # What the relay recorded when it parked this channel; only
                # credential_refused proves the server refused the grant (W457).
                "refusal": channel_pending_refusal(path, channel.worker_name),
                "rule": (
                    "This session requested authorization. The user grants it in "
                    "an interactive terminal; the login relay keeps credential "
                    "custody and proves the stream. It publishes this worker and "
                    "notifies the exact session when that runtime supports external "
                    "input; otherwise the state waits for the session's next inbox check."
                ),
            }
        else:
            result["next"] = {
                "receive": _worker_tokens(identity, "receive"),
                "watch": (
                    None
                    if identity.runtime_kind == "codex"
                    else _worker_tokens(identity, "watch")
                ),
                "rule": (
                    "The host login relay queues a standard inbox-check instruction into "
                    "this exact Codex session. Only that native queue can create a Codex "
                    "model turn; pb worker watch in a background terminal is diagnostic "
                    "only. This model then calls pb worker receive and settles every "
                    "returned lease."
                    if identity.runtime_kind == "codex"
                    else "Start exactly one pb worker watch process through this "
                    "runtime's session-owned background facility. The process emits only "
                    "availability. On a wake, this model calls pb worker receive, handles "
                    "and settles every returned lease, and leaves the watch running."
                ),
            }
        if procedure.get("install"):
            # First thing to do: the skill this session runs by is not the
            # package this host's client carries (W304 U8).
            result["next"] = {"install_procedure": procedure["install"], **result["next"]}
        # W423: at session start or resume, trees whose job ended go.
        result["workspace_sweep"] = _automatic_sweep(field, identity, args, "session_start")
        return result
    if channel is None:
        raise DomainError(
            "work_relay_worker_not_enrolled",
            "This coding-agent session is not enrolled. Run worker listen first.",
            status=404,
        )
    if args.worker_command == "quarantine":
        if args.quarantine_command == "list":
            return list_quarantine(
                field, identity.worker_name, cursor=args.cursor, limit=args.limit
            )
        if args.quarantine_command == "read":
            return read_quarantine(
                field,
                identity.worker_name,
                project_ref=args.project_ref,
                message_ref=args.message_ref,
            )
        return settle_quarantine(
            field,
            identity.worker_name,
            project_ref=args.project_ref,
            message_ref=args.message_ref,
            expected_quarantined_at=args.expected_quarantined_at,
            action=args.quarantine_command,
            reason=str(getattr(args, "reason", "") or ""),
        )
    if args.worker_command == "receive":
        received = pull_worker_input(
            field,
            worker_name=identity.worker_name,
            limit=args.limit,
            lease_seconds=args.lease_seconds,
            wake_id=args.wake_id,
            message_ref=args.message_ref,
            correlation_id=args.correlation_id,
            sender=args.sender,
            project_ref=args.project_ref,
            work_ref=args.work_ref,
            backlog=args.backlog,
        )
        # The mail above is leased now. What follows only describes the channel: a read that fails here must never
        # hide those leases, so each is best-effort, as the watch's channel check is (W1423 review).
        # W1116: a further project whose own Card the relay cannot connect gets no mail; receive says so.
        unavailable = _receive_diagnostic(
            "project_cards", lambda: list((channel_status(path, identity.worker_name) or {}).get("project_cards_unavailable") or [])
        )
        if unavailable:
            received = {**received, "project_cards_unavailable": unavailable}
        # W1423: an empty inbox on a channel that can't carry mail is not an empty inbox. Say so, and exit 3.
        down = _receive_diagnostic("channel", lambda: channel_down_view(path, channel))
        if down is not None:
            received = {**received, "channel_down": down}
        return _with_project_files_signals(received, config, field, identity)
    if args.worker_command == "backlog-mark":
        if args.clear:
            if args.reason:
                raise DomainError("field_mail_backlog_invalid", "--clear takes no --reason.")
            return {"schema": "problem-board.backlog-mark.v1", "state": "cleared", "ended": field.clear_backlog_mark(identity.worker_name)}
        return {"schema": "problem-board.backlog-mark.v1", "state": "marked", "mark": field.mark_backlog(identity.worker_name, reason=args.reason)}
    if args.worker_command == "inbox":
        return _worker_inbox(field, identity, args)
    if args.worker_command == "wake-ack":
        from .return_reconciliation import ReturnReconciliation
        signals = ReturnReconciliation(field, identity.worker_name).model_entry("wake-ack")
        return {**field.acknowledge_worker_wake(identity.worker_name, wake_id=args.wake_id), "signals": signals}
    if args.worker_command == "inbox-retire":
        return _worker_inbox_retire(field, identity, args)
    if args.worker_command == "leases":
        worker = field.read_worker(identity.worker_name)
        lease_owner = str(
            worker.get("runtime_session_id") or identity.runtime_session_id
        )
        return field.list_worker_mail_leases(
            identity.worker_name,
            lease_owner=lease_owner,
            cursor=args.cursor,
            limit=args.limit,
        )
    if args.worker_command == "watch":
        interval = max(5, min(int(args.check_interval), 300))
        coalesce = max(0.0, min(float(args.coalesce_seconds), 5.0))
        def channel_check() -> dict[str, Any] | None:
            # The relay rewrites the channel's state while a watch runs: read the host config again each time.
            return channel_down_view(path, HostRelayConfig.load(path).worker(identity))

        if args.once:
            probe = probe_worker_input(field, worker_name=identity.worker_name)
            down = _receive_diagnostic("channel", channel_check)
            return {**probe, "channel_down": down} if down is not None else probe
        # A watch replaced by a newer one is stopped with SIGTERM (the Claude
        # Code guard does it every cycle). That is its normal end: exit 0 and
        # print nothing, since every stdout line is an event, so the harness
        # does not report each replaced watch as failed (W182, operator
        # 2026-09-25: "script failed (exit 144)" on every guard). The handler
        # is in place before the attachment says this watch runs, so no
        # SIGTERM sent on that record can find the default handler
        # (codex-ui review of ae#137).
        previous = signal.signal(signal.SIGTERM, _end_replaced_watch)
        try:
            # The Stop hook reads this to tell a running watch from none (W182).
            field.record_watch_attachment(
                str(field.read_worker(identity.worker_name).get("worker_name") or identity.worker_name),
                pid=os.getpid(),
                runtime_session_id=identity.runtime_session_id,
            )
            # W1217: a session the board started or resumed never ran pb worker listen, so the relay had no current
            # process to sample and the board showed it "unknown" or "absent". The watch runs inside the session's
            # own process tree: bind it here. A failure is logged and never stops the watch.
            try:
                bound = field.refresh_session_binding(identity.worker_name, capture_session_binding(
                    identity.runtime_kind, identity.runtime_session_id))
                if bound == "updated":
                    logging.getLogger(__name__).info("pb worker watch step=bind outcome=updated worker=%s",
                                                     identity.worker_name)
            except Exception as exc:  # noqa: BLE001 - presence is informative; the watch is the wake
                logging.getLogger(__name__).warning("pb worker watch step=bind code=watch_bind_failed error=%s",
                                                    type(exc).__name__)
            for event in worker_watch_events(
                field,
                worker_name=identity.worker_name,
                check_interval_seconds=interval,
                coalesce_seconds=coalesce,
                channel_check=channel_check,
            ):
                print(json.dumps(event, ensure_ascii=True, sort_keys=True), flush=True)
        finally:
            signal.signal(signal.SIGTERM, previous)
    if args.worker_command == "detach":
        return {
            "worker": identity.worker_name,
            "session": field.detach_worker_listener(identity.worker_name),
            "relay_channel": "close_then_disable_on_reconciliation",
        }
    if args.worker_command == "info":
        return _worker_info_command(args, field, identity)
    if args.worker_command == "workspace-report":
        return _workspace_report_command(args, config, field, identity)
    if args.worker_command == "connect-project":
        return _connect_project_command(args, config, field, identity)
    if args.worker_command == "busy-until":
        response = _reference_mapping_request(
            args,
            action="worker.estimate",
            object_ref="work:worker:self",
            payload=_busy_until_payload(args),
        )
        worker = response.get("object") if isinstance(response.get("object"), Mapping) else {}
        return {
            "worker": identity.worker_name,
            "busy_until": str(worker.get("busy_until") or ""),
            "busy_note": str(worker.get("busy_note") or ""),
            "busy_set_at": str(worker.get("busy_set_at") or ""),
            "rule": (
                "Cleared: the board shows no estimate for this worker."
                if args.clear
                else "The board shows this until it passes or you set or clear it again."
            ),
        }
    if args.worker_command == "backup":
        return _worker_backup(field, identity, args)
    if args.worker_command == "scratch":
        return _worker_scratch(identity, args)
    if args.worker_command == "workspace":
        if getattr(args, "sweep", False):
            swept = _workspace_sweep(field, identity, args, apply=bool(getattr(args, "apply", False)))
            if getattr(args, "detail", False):
                swept["detail"] = True
            return swept
        if getattr(args, "pin", "") or getattr(args, "unpin", "") or getattr(args, "generated", ""):
            return _workspace_pin(args)
        if getattr(args, "end", False):
            if not (str(args.path or "").strip() or str(args.assignment_ref or "").strip()):
                raise ValueError("--end needs --path or --assignment-ref")
            ended = field.end_workspace(
                identity.worker_name,
                reason=str(args.reason or "ended by the agent"),
                path=args.path,
                assignment_ref=args.assignment_ref,
            )
            return {"worker": identity.worker_name, "ended": ended, "workspaces": field.workspaces(identity.worker_name)}
        if args.list:
            listed: dict[str, Any] = {"worker": identity.worker_name, "workspaces": field.workspaces(identity.worker_name)}
            # W992: --item and --path narrow the read; without them the JSON is unchanged.
            item = str(getattr(args, "item", "") or "").strip()
            tree = str(getattr(args, "path", "") or "").strip()
            if item or tree:
                tree = str(Path(tree).expanduser().resolve()) if tree else ""
                listed["workspaces"] = [
                    row for row in listed["workspaces"]
                    if (not item or str(row.get("item") or "").strip().lower() == item.lower())
                    and (not tree or str(row.get("path") or "") == tree)
                ]
                listed["filter"] = {key: value for key, value in (("item", item), ("path", tree)) if value}
            if getattr(args, "detail", False):
                listed["detail"] = True
            return listed
        if args.clear:
            if not str(args.assignment_ref or "").strip():
                raise ValueError("--clear needs --assignment-ref")
            cleared = field.clear_workspace(
                identity.worker_name,
                assignment_ref=args.assignment_ref,
                repository_ref=args.repository,
            )
            return {"worker": identity.worker_name, "cleared": cleared, "workspaces": field.workspaces(identity.worker_name)}
        if not (str(args.assignment_ref or "").strip() and str(args.repository or "").strip() and str(args.path or "").strip()):
            raise ValueError("declare a workspace with --assignment-ref, --repository and --path, or pass --list or --clear")
        declared = field.declare_workspace(
            identity.worker_name,
            assignment_ref=args.assignment_ref,
            repository_ref=args.repository,
            path=args.path,
            kind=getattr(args, "kind", "implementation"),
            item=getattr(args, "item", ""),
        )
        return {"worker": identity.worker_name, "declared": declared, "workspaces": field.workspaces(identity.worker_name)}
    if args.worker_command == "idle":
        idle_project = parse_ref(args.project_ref).object_id
        if channel is not None and str(args.work_ref or "").strip():
            _raise_if_channel_not_usable(path, channel)
            _raise_if_channel_reconnecting(path, identity.worker_name)
        require_plan_item(
            field,
            project_id=idle_project,
            worker_name=identity.worker_name,
            work_ref=args.work_ref,
        )
        declared = field.declare_worker_idle(
            identity.worker_name,
            reason=args.reason,
            summary=args.summary,
            last_work_ref=args.work_ref,
        )
        # Tell the coordinator on the channel it already listens on, rather than
        # leaving it to notice an absence. The report is the point: an agent
        # that stops appearing is indistinguishable from one that cannot be
        # heard, and the coordinator usually finds out neither way.
        #
        # It is a project event, not mail (operator ruling, 2026-09-23, W182):
        # a notice a `pb` state command writes is a fact about the worker, not
        # a message from it, and it carries its facts so the board can show it.
        reason = args.reason.replace("_", " ")
        last = args.work_ref or "nothing recorded"
        notice = field.enqueue_service_event(
            parse_ref(args.project_ref).object_id,
            worker_name=identity.worker_name,
            kind="worker.idle",
            summary=f"Out of work: {reason}. {args.summary} Last worked on: {last}.",
            source_event_ref=f"idle:{identity.worker_name}:{declared['since']}",
            work_ref=args.work_ref,
            metadata={
                "notice": "idle",
                "idle_reason": args.reason,
                "since": declared["since"],
                "summary": args.summary,
                "last_work_ref": args.work_ref or "",
                "reported_by": "pb worker idle",
            },
            idempotency_key=f"idle:{identity.worker_name}:{declared['since']}",
        )
        # W423: out of work is when finished trees go.
        return {"worker": identity.worker_name, "idle": declared, "notice": notice,
                "workspace_sweep": _automatic_sweep(field, identity, args, "idle")}
    if args.worker_command == "inspect":
        quarantined = list_quarantine(field, identity.worker_name, limit=20)
        worker = field.read_worker(identity.worker_name)
        active_leases = field.list_worker_mail_leases(
            identity.worker_name,
            lease_owner=str(
                worker.get("runtime_session_id") or identity.runtime_session_id
            ),
            limit=20,
        )
        channel_row = channel.to_mapping()
        reconnect = channel_reconnect_state(path, identity.worker_name)
        if reconnect is not None and channel.state == "active":
            # Preserve uncertainty without claiming a retained socket is
            # unavailable, or that an old pacing observation proves it live.
            if reconnect.get("state") != "degraded":
                channel_row["state"] = "reconnecting"
            channel_row["connection"] = reconnect
        # W456 criterion 6: this channel's last attendance poll, last success
        # and backoff, as the relay last wrote them (recorded_at says when).
        status = channel_status(path, identity.worker_name) or {}
        # W459 C4: the host relay's local-work scanner counters, from the same snapshot.
        channel_row["local_work_scanner"] = local_work_scanner_status(path) or {}
        channel_row["relay_turns"] = {
            "last_attendance_poll_at": str(status.get("last_attendance_poll_at") or ""),
            "last_success_at": str(status.get("last_success_at") or ""),
            "last_outcome": str(status.get("last_outcome") or ""),
            "last_code": str(status.get("last_code") or ""),
            "project_cards_unavailable": list(status.get("project_cards_unavailable") or []),
            "recorded_at": str(status.get("recorded_at") or ""),
            "backoff": (
                {
                    "attempts": reconnect.get("attempts"),
                    "reason": reconnect.get("reason"),
                    "next_attempt_at": reconnect.get("next_attempt_at"),
                    "attempt_in_progress": reconnect.get("attempt_in_progress"),
                }
                if reconnect is not None
                else None
            ),
        }
        from .account_skills import loaded_from

        try:
            # W1219 step 3 (the keeper): per skill, the folder this agent's runtime loads it from, clashes named
            skills_loaded = loaded_from(channel.runtime_kind, Path.cwd())
        except OSError:
            skills_loaded = []
        return {
            "config": str(path),
            "channel": channel_row,
            "skills": skills_loaded,
            "authorization": inspect_profile_metadata(config, channel.profile),
            "worker": worker,
            "session": field.worker_listener_session(identity.worker_name),
            "mail": {
                "quarantine_count": quarantined["total"],
                "quarantine": quarantined["items"],
                "quarantine_next_cursor": quarantined["next_cursor"],
                "active_leases": active_leases,
            },
        }
    if args.worker_command == "knowledge-projects":
        log = logging.getLogger(f"{__package__}.experiment_settings")
        if not log.hasHandlers():
            log.addHandler(logging.StreamHandler())
            log.setLevel(logging.INFO)
        return _knowledge_projects(config, field, identity)
    if args.worker_command == "diagnose":
        # W1140: the board's diagnosis from the team rows its heartbeat answer carries (team.json), plus what only
        # this machine knows about a teammate running here (a locked password store).
        from .diagnose import diagnose_member
        from .prerequisites import _keyring_state

        parsed_project = parse_ref(str(args.project_ref))
        if parsed_project.kind != "project":
            raise DomainError("field_project_ref_invalid", "Expected a work:project reference.")
        from .team_refresh import fresh_project_team

        # W1233: an agent's read of a teammate asks the relay for the team afresh
        team = (fresh_project_team(field, parsed_project.object_id)[0]
                if field._project_path(parsed_project.object_id).exists() else [])
        return diagnose_member(team, str(args.member), project_ref=str(args.project_ref),
                               local_workers=[worker.worker_name for worker in config.workers],
                               keyring_state=_keyring_state)
    if args.worker_command == "context":
        try:
            recorded_attendance = _observed_project_attendance(field.read_worker(identity.worker_name))
        except DomainError:
            recorded_attendance = None
        attended = set(recorded_attendance or [])
        if recorded_attendance is not None:
            _reconcile_workspace_project_blocks(config, channel, attended)
        context = _worker_project_context(
            config, field, str(args.project_ref), channel=config.worker(identity), args=args,
            publish_project_files=recorded_attendance is None or str(args.project_ref) in attended,
        )
        # W370: reading the context is reading the project files; receive
        # names what changes after this.
        _record_project_files_seen(config, field, identity, str(args.project_ref))
        # Never serve a project record as if the agent still attended it
        # (rehearsal gap 7, 2026-09-26): an unlinked agent is told plainly.
        context["attending"] = str(args.project_ref) in attended
        context["kdcube_profile"] = _kdcube_profile_view(args)
        member = str(getattr(args, "member", "") or "").strip()
        if member:
            context = context_for_member(context, member)
        if getattr(args, "routing", False):
            # W563: a status or dispatch cycle routes by the team; the brief
            # view leaves the start-up coordinates out. The JSON is unchanged.
            context["context_view"] = "routing"
        if not context["attending"]:
            context["attendance_note"] = (
                f"This agent does not attend {args.project_ref} (it was unlinked, or never "
                "linked): what this host still holds for it may be stale, and its mail and "
                "work are not yours. Ask your owner or the coordinator before acting on it."
            )
        return context
    # W1098: a multi-project agent's send takes its project from the folder it runs in when it names none.
    # Reads such as receive keep every project's mail: only commands that act for one project resolve by folder.
    project_ref = (
        _resolve_project_ref(args, config, field, identity, required=False)
        if args.worker_command in FOLDER_PROJECT_COMMANDS
        else str(getattr(args, "project_ref", "") or "").strip()
    )
    parsed_project = parse_ref(project_ref) if project_ref else None
    if parsed_project is not None and parsed_project.kind != "project":
        raise DomainError(
            "field_project_ref_invalid", "Expected a work:project reference."
        )
    project_id = parsed_project.object_id if parsed_project is not None else ""
    if args.worker_command == "knowledge":
        return _knowledge_read(args, config, field, identity, project_ref)
    if args.worker_command == "commands":
        return _team_commands(args, config, field, identity, project_ref)
    if args.worker_command == "waits":
        return _person_waits(args, field, identity, project_ref)
    if args.worker_command == "return-confirm":
        from .return_reconciliation import ReturnReconciliation
        coordinator = _fresh_return_coordinator(args, field)
        decision = field.preview_worker_mail(identity.worker_name, args.decision_message_ref)
        return ReturnReconciliation(field, identity.worker_name).confirm(project_ref, args.episode_id, decision, coordinator)
    if args.worker_command == "deliveries":
        return field.list_mail_deliveries(
            worker_name=identity.worker_name,
            project_ref=project_ref,
            states=args.state or ("refused",),
            cursor=args.cursor,
            limit=args.limit,
        )
    if args.worker_command == "outbox-status":
        return field.worker_outbox_status(
            worker_name=identity.worker_name,
            outbox_id=args.outbox_id,
        )
    if args.worker_command == "replay-delivery":
        return field.replay_mail_delivery(
            outbox_id=args.outbox_id,
            worker_name=identity.worker_name,
            recipient=args.recipient,
            kind=args.kind,
        )
    if args.worker_command == "lease-read":
        from .return_reconciliation import ReturnReconciliation
        return_signals = ReturnReconciliation(field, identity.worker_name).model_entry("lease-read")
        message = field.read_worker_mail_lease(
            project_id,
            worker_name=identity.worker_name,
            message_ref=args.message_ref,
            lease_id=args.lease_id,
            lease_owner=identity.runtime_session_id,
        )
        if not project_id:
            # W1098: with no project named, the lease is read where it lives; its files, the returned project and
            # the follow-up commands are that project's (the direct mailbox when it lives there).
            project_ref = str(message.get("lease_project_ref") or "")
            project_id = parse_ref(project_ref).object_id if project_ref.startswith("work:project:") else ""
            _log_message_project(identity, project_ref, args.worker_command)
        projected_message = worker_message_with_attachments(
            message,
            project_ref=project_ref,
            attachment_root=(
                field._mail_root(project_id, identity.worker_name) / "attachments"
            ),
            runtime_kind=identity.runtime_kind,
            runtime_session_id=identity.runtime_session_id,
        )
        return {
            "schema": "problem-board.worker-lease-read.v1",
            "project_ref": project_ref,
            "message": projected_message,
            "replayed": True,
            "signals": return_signals,
            "settlement": {
                "required": True,
                "outcomes": ["acknowledged", "refused", "obsolete"],
            },
        }
    if args.worker_command == "experiment-reply":
        return _worker_experiment_reply(
            args, path=path, channel=channel, field=field, identity=identity, project_id=project_id
        )
    if args.worker_command == "experiment-relay":
        return _worker_experiment_relay(
            args, path=path, channel=channel, field=field, identity=identity, project_id=project_id
        )
    if args.worker_command == "attachment-read":
        return field.read_worker_mail_attachment(
            _leased_message_project(field, identity, args, project_id),
            worker_name=identity.worker_name,
            message_ref=args.message_ref,
            lease_id=args.lease_id,
            lease_owner=identity.runtime_session_id,
            file_ref=args.file_ref,
        )
    if args.worker_command in {"services", "service-describe", "service-call"}:
        return _worker_agent_services(args)
    if args.worker_command == "item-attach":
        return _worker_item_attach(args)
    if args.worker_command == "project-import":
        return _worker_project_import(args)
    if args.worker_command == "item-read":
        return _worker_item_read(args)
    if args.worker_command == "note-read":
        return _worker_note_read(args)
    if args.worker_command == "item-attachment-list":
        return _worker_item_attachment_list(args)
    if args.worker_command == "item-attachment-read":
        return _worker_item_attachment_read(args)
    if args.worker_command == "mail-attachment-list":
        return _worker_mail_attachment_list(args)
    if args.worker_command == "mail-attachment-read":
        return _worker_mail_attachment_read(args)
    if args.worker_command == "renew":
        return field.renew_mail_lease(
            _leased_message_project(field, identity, args, project_id),
            worker_name=identity.worker_name,
            message_ref=args.message_ref,
            lease_id=args.lease_id,
            lease_owner=identity.runtime_session_id,
            lease_seconds=args.lease_seconds,
            note=args.note,
        )
    if args.worker_command == "forward":
        _raise_if_channel_not_usable(path, channel, sending=True, idempotency_key=args.idempotency_key)
        _raise_if_send_channel_reconnecting(path, identity.worker_name, idempotency_key=args.idempotency_key)
        original = field.read_worker_mail_lease(
            project_id, worker_name=identity.worker_name,
            message_ref=args.message_ref, lease_id=args.lease_id,
            lease_owner=identity.runtime_session_id,
        )
        # W1098: the forward goes out in the forwarded message's own project, named or not.
        if not project_id:
            lived = str(original.get("lease_project_ref") or "")
            project_id = parse_ref(lived).object_id if lived.startswith("work:project:") else ""
            _log_message_project(identity, lived, args.worker_command)
        require_plan_item(
            field, project_id=project_id, worker_name=identity.worker_name,
            work_ref=str(original.get("work_ref") or ""),
        )
        return field.forward_worker_mail(
            project_id, worker_name=identity.worker_name,
            message_ref=args.message_ref, lease_id=args.lease_id,
            lease_owner=identity.runtime_session_id, recipient=args.recipient,
            idempotency_key=args.idempotency_key, kind=args.kind,
        )
    if args.worker_command == "send":
        payload = (
            _json_object(args.payload_file, field="payload-file")
            if args.payload_file
            else {}
        )
        body = (
            Path(args.body_file).expanduser().read_text(encoding="utf-8")
            if args.body_file
            else args.body
        )
        # A template slot left in a subject or body is a defect the reader
        # would otherwise report back (2026-09-23, twenty of them).
        refuse_unresolved_slots(args.subject, argument="--subject")
        refuse_unresolved_slots(body, argument="--body-file" if args.body_file else "--body")
        if str(args.work_ref or "").strip() and not project_id:
            # A work ref names an item of one project's plan, so it is checked
            # against that project. Without --project-ref the check used to
            # fail deep inside as "project_id must contain only letters...",
            # which names neither flag (W304 finding 49).
            raise DomainError(
                "field_mail_work_ref_requires_project",
                "--work-ref names a plan item of a project; add --project-ref "
                "<project-ref> for the project that item belongs to.",
                details={"argument": "--project-ref", "work_ref": str(args.work_ref)},
            )
        if project_id:
            # W1249: mail into a project this agent does not attend was queued, answered OK, refused by the board,
            # and then retried for ever. The operator, 8 Dec 2026: "it simply should stop on the firts attempt",
            # "only shread agent can coomunicate with that project". Refused here, before anything is queued.
            try:
                attended = {
                    str(ref) for ref in field.read_worker(identity.worker_name).get("attended_project_refs") or []
                    if str(ref or "").strip()
                }
            except DomainError:
                attended = None  # no local record to judge by: the board decides
            if attended is not None and project_ref not in attended:
                logging.getLogger(__name__).warning(
                    "pb mail refused worker_name=%s code=field_mail_sender_not_attending step=send project=%s",
                    identity.worker_name, project_ref,
                )
                raise DomainError(
                    "field_mail_sender_not_attending",
                    f"This agent does not attend {project_ref}, so it cannot send mail into it: only that project's "
                    "members, and an agent shared with it, can. Nothing was queued. Send it from an agent that "
                    "attends that project, or ask that project's coordinator through one.",
                    status=403,
                    details={"project_ref": project_ref, "attended_project_refs": sorted(attended)},
                )
        direct_address = str(args.recipient or "").strip().lower()
        if direct_address in OPERATOR_RECIPIENTS:
            # Operator mail reaches Telegram as written (W563, operator 2026-10-05).
            refuse_unreadable_operator_prose(args.subject, argument="--subject")
            refuse_unreadable_operator_prose(body, argument="--body-file" if args.body_file else "--body")
        if not project_id and direct_address not in {"operator", "owner", *ROLE_RECIPIENTS}:
            # W304 decision 3: worker mail without a project always goes to the
            # board, which delivers it only to an agent that attends no
            # project, addressed by its exact stable name. A session on this
            # host is no exception, so no local path bypasses that rule.
            resolution = {"worker_name": direct_address, "route": "remote"}
        else:
            resolution = field.resolve_mail_recipient(project_id, args.recipient)
        recipient = str(resolution["worker_name"])
        route = "remote"  # Managed worker mail uses the Board on every host.
        if args.route != "auto" and args.route != route:
            raise DomainError(
                "field_mail_route_mismatch",
                f"The stable recipient requires the {route} route.",
                status=409,
                details={"recipient": recipient, "required_route": route},
            )
        correlation_id = args.correlation_id
        if not str(correlation_id or "").strip() and str(args.reply_to or "").strip():
            # Answering a leased message correlates to the control that carried
            # it, never to the message ref. The value is on the leased message,
            # so resolve it here rather than making every agent copy it by hand.
            correlation_id = field.leased_correlation(
                project_id,
                worker_name=identity.worker_name,
                message_ref=args.reply_to,
            ) or correlation_id
        attachments = [{"path": str(Path(item).expanduser().resolve())} for item in (getattr(args, "attach", None) or [])]
        if not str(body or "").strip() and not attachments:
            raise DomainError(
                "field_mail_content_required",
                "Mail requires text or at least one attachment.",
            )
        if channel is not None and (route == "remote" or str(args.work_ref or "").strip()):
            # Remote mail and the --work-ref check both ride this session's
            # channel: a dead or reconnecting channel is named now, before the
            # item check waits out its deadline (W457).
            _raise_if_channel_not_usable(
                path, channel, sending=True, idempotency_key=args.idempotency_key
            )
            _raise_if_send_channel_reconnecting(
                path, identity.worker_name, idempotency_key=args.idempotency_key
            )
        require_plan_item(
            field,
            project_id=project_id,
            worker_name=identity.worker_name,
            work_ref=args.work_ref,
        )
        from .return_reconciliation import PREFIX, ReturnReconciliation
        reconciliation = ReturnReconciliation(field, identity.worker_name)
        return_context = None
        reply_to = args.reply_to
        if args.kind == "reply" and str(correlation_id).startswith(PREFIX) and reply_to:
            reply_to = field.reconciliation_reply_to(
                project_id, worker_name=identity.worker_name, message_ref=reply_to,
                recipient=recipient, correlation_id=correlation_id,
            )
        # Only the returning worker's explicit census request binds its
        # episode. The coordinator must reply on the same correlation without
        # being required to own that requester's return episode itself.
        if args.kind == "request" and str(correlation_id).startswith(PREFIX):
            coordinator = _fresh_return_coordinator(args, field)
            return_context = reconciliation.request_context(project_ref, correlation_id, recipient, coordinator)
            payload["return_reconciliation"] = return_context
        result = field.enqueue_remote_mail(
            project_id,
            sender=identity.worker_name,
            recipient=recipient,
            kind=args.kind,
            subject=args.subject,
            body=body,
            payload=payload,
            work_ref=args.work_ref,
            correlation_id=correlation_id,
            reply_to=reply_to,
            idempotency_key=args.idempotency_key,
            attachments=attachments,
        )
        if return_context is not None:
            reconciliation.record_request(project_ref, return_context, result)
        hold = host_relay_hold(path) if channel is not None else None
        if hold is not None and result.get("delivery_status") == "queued":
            # The relay is paused for a rate limit: this mail waits until then.
            result = {
                **result,
                **hold,
                "held": (
                    f"Queued and held: the host relay is paused by a rate limit until "
                    f"{hold['held_until']} (in {hold['retry_after_seconds']} s). It is sent then by itself; "
                    "do not send it again."
                ),
            }
        return result
    if args.worker_command == "settle":
        from .return_reconciliation import ReturnReconciliation
        return_signals = ReturnReconciliation(field, identity.worker_name).model_entry("settle")
        settled = field.settle_mail(
            project_id,
            worker_name=identity.worker_name,
            message_ref=args.message_ref,
            lease_id=args.lease_id,
            lease_owner=identity.runtime_session_id,
            outcome=args.outcome,
            summary=args.summary,
        )
        field.record_worker_mail_settlement(
            identity.worker_name, message_ref=args.message_ref
        )
        return {**settled, "signals": return_signals}
    if args.worker_command == "report":
        if parsed_project is None:
            raise DomainError(
                "field_project_ref_required",
                "Reporting assigned work requires a project ref.",
            )
        if channel is not None:
            # A report rides the channel to the board; say why it cannot
            # before it waits for a receipt that will not come (W457).
            _raise_if_channel_not_usable(path, channel)
            _raise_if_channel_reconnecting(path, identity.worker_name)
        return submit_assignment_report(
            field,
            project_id,
            worker_name=identity.worker_name,
            assignment_ref=args.assignment_ref,
            ownership_version=args.ownership_version,
            state=args.state,
            summary=_prose_from(args.summary, getattr(args, "summary_file", None)),
            result_ref=args.result_ref,
            source_event_ref=args.source_event_ref,
            review_look_at=args.review_look_at,
            review_could_not_verify=args.review_could_not_verify,
            **_review_routing(args),
            scope=str(getattr(args, "scope", "") or ""),
            wait_seconds=args.wait_seconds,
            status_command_prefix=("pb", "worker", "outbox-status"),
        )
    if args.worker_command == "project-report":
        if parsed_project is None:
            raise DomainError(
                "field_project_ref_required",
                "A project report request requires its project ref.",
            )
        settle_command = [
            "pb", "worker", "settle",
            "--project-ref", project_ref,
            "--message-ref", args.message_ref,
            "--lease-id", args.lease_id,
            "--outcome", "acknowledged",
        ]

        def status_command(outbox_id: str) -> list[str]:
            return [
                "pb", "worker", "project-report", "status",
                "--project-ref", project_ref,
                "--message-ref", args.message_ref,
                "--lease-id", args.lease_id,
                "--outbox-id", outbox_id,
            ]

        if args.project_report_command == "status":
            row = field.read_outbox_record(args.outbox_id)
            if row is None:
                raise DomainError(
                    "field_outbox_record_not_found",
                    "No outbox record has that id on this machine.",
                    status=404,
                    details={"outbox_id": args.outbox_id},
                )
            return _report_publication_outcome(
                queued={
                    "outbox_id": args.outbox_id,
                    "report_ref": str(row.get("object_ref") or ""),
                    "message_ref": str(row.get("source_message_ref") or ""),
                },
                row=row,
                settle_command=settle_command,
                status_command=status_command(args.outbox_id),
            )
        if args.project_report_command in {"publish", "preview"}:
            summary_file = getattr(args, "summary_file", None)
            summary = (
                sys.stdin.read()
                if summary_file == "-"
                else Path(summary_file).expanduser().read_text(encoding="utf-8")
                if summary_file
                else (args.summary or "")
            )
        if args.project_report_command == "preview":
            from ..contract.project_report_contract import build_submission

            request = field.leased_project_report(
                project_id,
                worker_name=identity.worker_name,
                message_ref=args.message_ref,
                lease_id=args.lease_id,
                lease_owner=identity.runtime_session_id,
            )
            # A preview may come before the summary exists: the author reads the
            # delta first and writes from it.
            submission = build_submission(
                summary=summary.strip() or "(preview, summary not written yet)",
                not_seen=list(args.not_seen or []),
            )
            response = _coordinate_command(
                argparse.Namespace(
                    **{
                        **vars(args),
                        "action": "project.report.publish",
                        "object_ref": request["report_ref"],
                        "payload_json": json.dumps(
                            {"document": submission, "dry_run": True}
                        ),
                        "payload_file": None,
                        "route": "relay",
                        "timeout_seconds": DEFAULT_COORDINATE_TIMEOUT_SECONDS,
                        # A report is a record of this project: it goes with this project's Card (W1060).
                        "card_project_ref": f"work:project:{project_id}",
                    }
                )
            )
            composed = response.get("object") if isinstance(response.get("object"), Mapping) else response
            return {
                "published": False,
                "dry_run": True,
                "report_ref": request["report_ref"],
                "ask": request["ask"],
                "document": composed.get("document"),
                "rule": (
                    "Nothing was stored. This is the document the service would "
                    "compose now: write the summary from it, then run publish."
                ),
            }
        if args.project_report_command == "publish":
            # The author sends the summary, the work it names, its files, and
            # what the author could not see. The service composes the rest from
            # rows it owns, so no plan is read here or anywhere else.
            queued = field.enqueue_project_report_publish(
                project_id,
                worker_name=identity.worker_name,
                message_ref=args.message_ref,
                lease_id=args.lease_id,
                lease_owner=identity.runtime_session_id,
                summary=summary,
                attachments=[
                    {"path": str(Path(item).expanduser().resolve())}
                    for item in args.attach
                ],
                not_seen=list(args.not_seen or []),
            )
            row = _await_outbox_outcome(
                field,
                str(queued.get("outbox_id") or ""),
                wait_seconds=args.wait_seconds,
            )
            return _report_publication_outcome(
                queued=queued,
                row=row,
                settle_command=settle_command,
                status_command=status_command(str(queued.get("outbox_id") or "")),
            )
        result = field.enqueue_project_report_failure(
            project_id,
            worker_name=identity.worker_name,
            message_ref=args.message_ref,
            lease_id=args.lease_id,
            lease_owner=identity.runtime_session_id,
            error_code=args.error_code,
            error_summary=args.error_summary,
        )
        return {
            **result,
            "next": {
                "settle": settle_command,
                "rule": (
                    "The failure is queued for the service. Settle this exact mail "
                    "lease once; the relay delivers the queued result independently."
                ),
            },
        }
    if args.worker_command in {
        "journal-index",
        "journal-index-resume",
        "journal-index-status",
    }:
        workspace = _worker_journals(config, args)
        workflow = JournalIndexWorkflow(
            field=field,
            workspace=workspace,
            operation_root=field.control / "operations" / "journal-index",
        )
    if args.worker_command == "journal-index":
        if parsed_project is None:
            raise DomainError(
                "field_project_ref_required",
                "Indexing a project journal entry requires a project ref.",
            )
        _require_repository_journal_ref(workspace, args)
        return workflow.start(
            project_id=project_id,
            worker_name=identity.worker_name,
            repository_journal_ref=args.repository_journal_ref,
            update=bool(getattr(args, "update", False)),
        )
    if args.worker_command == "journal-index-resume":
        return workflow.resume(
            args.operation_id,
            worker_name=identity.worker_name,
        )
    if args.worker_command == "journal-index-status":
        if parsed_project is None:
            raise DomainError(
                "field_project_ref_required",
                "Journal operation status requires a project ref.",
            )
        if args.operation_id:
            return workflow.status(
                args.operation_id,
                project_id=project_id,
            )
        return workflow.status_by_outbox(
            args.outbox_id,
            project_id=project_id,
            repository_journal_ref=args.repository_journal_ref,
        )
    raise ValueError(f"unsupported worker command: {args.worker_command}")


def _require_repository_journal_ref(workspace: Any, args: Any) -> None:
    """W1031 line 6: a missing --repository-journal-ref explains its form, with the bound directory."""

    if str(getattr(args, "repository_journal_ref", "") or "").strip():
        return
    example = "repo:<alias>/<path to the entry>"
    try:
        context = workspace.context(str(getattr(args, "project_ref", "") or ""))
        directory = str(dict(context.get("journal_authoring") or {}).get("directory_ref") or "")
        if directory:
            example = f"{directory}/<entry file>.md"
    except (DomainError, OSError, AttributeError, TypeError):
        pass
    raise DomainError(
        "journal_repository_ref_required",
        "--repository-journal-ref is required: repo:<alias>/<path to the entry>, "
        f"for example {example}.",
        status=400,
        details={"form": "repo:<alias>/<path to the entry>", "example": example},
    )


def _end_replaced_watch(signum: int, frame: Any) -> None:
    """SIGTERM ends a watch cleanly: status 0, no output (W182)."""

    del signum, frame
    raise SystemExit(0)


def _whoami_channel(args: Any, identity: WorkerSessionIdentity) -> dict[str, Any]:
    """This session's channel on the host: alias, profile and state (W304 C11).

    Read from the local host configuration only, so it answers from a plain
    shell as well as inside the session. A host without configuration, or a
    session never enrolled, says so instead of failing.
    """

    try:
        config = HostRelayConfig.load(
            resolve_host_config_path(getattr(args, "config", None))
        )
    except (DomainError, OSError, ValueError):
        return {"enrolled": False, "reason": "host_not_configured"}
    channel = config.worker(identity)
    if channel is None:
        return {"enrolled": False, "reason": "session_not_enrolled"}
    field = SharedFieldStore(config.field_root)
    try:
        board_record = field.worker_board_record(identity.worker_name)
    except DomainError:
        board_record = {}
    board_alias = _board_alias_view(field, identity.worker_name)
    return {
        "enrolled": True,
        "worker_alias": channel.worker_alias,
        # The latest rename this agent asked for and the board's answer (W304 U6).
        **({"board_alias": board_alias} if board_alias else {}),
        "profile": channel.profile,
        "state": channel.state,
        # Who owns this agent and which provider account it runs under, as
        # the board records them (W304 finding 47).
        "board_record": board_record
        or {"state": "not_received", "note": "The relay stores it from its next heartbeat."},
    }


def _knowledge_projects(config: Any, field: SharedFieldStore, identity: Any) -> dict[str, Any]:
    """Each attended project's knowledge package as this agent sees it here (W1065).

    The same fields ``pb worker context`` reports, per project: a project whose
    state is ``present`` has its package on this machine at ``knowledge_local_path``,
    so one viewer here can serve it; the others say why not. Read only.
    """

    from .experiment_settings import core_view_sources

    channel = config.worker(identity)
    if channel is None:
        raise DomainError("work_relay_worker_not_enrolled", "This session is not enrolled on this host.", status=404)
    common, _source, _note = agent_workspace(
        config, recorded=str(getattr(channel, "working_directory", "") or ""),
        alias=str(getattr(channel, "worker_alias", "") or ""), worker_name=str(getattr(channel, "worker_name", "") or ""),
    )
    try:
        worker = field.read_worker(identity.worker_name)
    except DomainError:
        worker = {}
    rows: list[dict[str, Any]] = []
    for project_ref in sorted({str(r) for r in worker.get("attended_project_refs") or [] if str(r or "").strip()}):
        project_id = parse_ref(project_ref).object_id
        on_host = field._project_path(project_id).exists()
        knowledge = field.read_project_knowledge(project_id) if on_host else {"known": False}
        row: dict[str, Any] = {"project_ref": project_ref,
                               "title": str((field.read_project(project_id) if on_host else {}).get("title") or "")}
        if not knowledge.get("known"):
            row["knowledge_state"] = "unknown"  # a board that predates the section, or no record here yet
        else:
            files = field.read_project_files(project_id)
            workspace = _project_folder(common, channel, project_ref)
            row.update(knowledge_context(workspace, {"files": files.get("files") or [], "knowledge": knowledge},
                                         str(getattr(channel, "worker_alias", "") or ""),
                                         this_host=str(getattr(config, "host_id", "") or "")))
            if row["knowledge_state"] == "present" and row["knowledge_kind"] == "git":
                repos = field.read_project_repositories(project_id)
                row.update(core_view_sources(workspace, row, repos["repositories"], worker_name=identity.worker_name))
        rows.append(row)
    servable = [row["project_ref"] for row in rows if row.get("knowledge_state") == "present"]
    return {"projects": rows, "servable": servable}


def _attended_project_ref(field: SharedFieldStore, worker_name: str) -> str:
    """The one project this worker attends, for a command that names none (W305).

    An agent about to act on a subject searches its project's journal with
    only a query. A worker attending no project, or several, is asked to name
    one, with the choices.
    """

    try:
        worker = field.read_worker(worker_name)
    except DomainError:
        worker = {}
    attended = sorted(
        str(ref) for ref in worker.get("attended_project_refs") or [] if str(ref or "").strip()
    )
    if len(attended) == 1:
        return attended[0]
    raise DomainError(
        "field_project_ref_required",
        "This worker attends several projects: name one with --project-ref."
        if attended
        else "This worker attends no project, so it has no project journal: name one with --project-ref.",
        details={"attended_project_refs": attended},
    )


# W1098: the worker commands that act for one project and take it from the folder when none is named. The GitHub
# key session (push, gh, the git credential helper) resolves the same way.
FOLDER_PROJECT_COMMANDS = frozenset({"send", "knowledge", "commands", "waits"})   # W1098: these act for the folder's project


def _folder_project_ref(config: Any, identity: Any, field: SharedFieldStore, cwd: str | Path | None = None) -> str:
    return _folder_project(config, identity, field, cwd)[0]


def _folder_project(config: Any, identity: Any, field: SharedFieldStore,
                    cwd: str | Path | None = None) -> tuple[str, bool]:
    """The project of the folder a multi-project agent runs a command in (W1098), else "".

    W1060 gives each further project ``<agent>/<project id>/`` (and the first project too once migrated). A
    command run inside one of those folders is for that project; one run elsewhere in the agent's own folder is
    for its first project (the one without a project profile). Only an agent with further-project profiles is
    resolved by folder: a single-project agent's commands keep their meaning. The operator, 2 Dec 2026 22:19Z:
    "i just hope this will work in a sane way.. earlier that was not needed. now this requires the agent not
    forget which project it meant".
    """

    channel = config.worker(identity) if identity is not None else None
    further = dict(getattr(channel, "project_profiles", None) or {})
    if channel is None or not further:
        return "", False
    from .host_config import project_workspace_folder

    root = Path(agent_workspace(
        config,
        recorded=str(getattr(channel, "working_directory", "") or ""),
        alias=str(getattr(channel, "worker_alias", "") or ""),
        worker_name=identity.worker_name,
    )[0]).resolve()
    here = Path(cwd if cwd is not None else os.getcwd()).resolve()
    if here != root and root not in here.parents:
        return "", False
    try:
        worker = field.read_worker(identity.worker_name)
    except DomainError:
        worker = {}
    attended = {str(ref) for ref in worker.get("attended_project_refs") or [] if str(ref or "").strip()}
    for ref in sorted(attended | set(further)):
        if not channel.uses_project_folder(ref):
            continue
        try:
            folder = Path(project_workspace_folder(root, ref)).resolve()
        except DomainError:
            continue
        if here == folder or folder in here.parents:
            return ref, True
    # The rest of the agent's folder is the first project's by default only: it names no project, so an explicit
    # --project-ref there wins (review of #1042: a default, not a lock).
    first = sorted(ref for ref in attended if ref not in further and not channel.uses_project_folder(ref))
    return (first[0] if len(first) == 1 else ""), False


def _coordinate_folder_project(config: Any, identity: Any, action: str, object_ref: str, payload: Any,
                               named: str) -> str:
    """The project a multi-project agent's ``pb coordinate`` call is for when it names none (W1098 audit, gap 2).

    A call that names a project (``--project-ref``, a project object, or ``payload.project_ref``) keeps it. Else
    the folder it runs in names the project, so a call on a record (an item, a control, a report) carries that
    project's Card. Outside the agent's folder such a call is refused with the attended projects: it would go
    with the agent's first Card. A single-project agent, ``card_confirm`` and calls on the worker itself are
    unchanged.
    """

    from_payload = str(payload.get("project_ref") or "").strip() if isinstance(payload, Mapping) else ""
    if named or object_ref.startswith("work:project:") or from_payload or action == CARD_CONFIRM_ACTION:
        return named
    channel = config.worker(identity)
    if channel is None or not getattr(channel, "project_profiles", None):
        return named
    field = SharedFieldStore(config.field_root)
    folder = _folder_project_ref(config, identity, field)
    log = logging.getLogger(__name__)
    if folder:
        log.info("pb project resolved worker_name=%s source=folder project=%s action=%s",
                 identity.worker_name, folder, action)
        return folder
    if object_ref.startswith("work:") and not object_ref.startswith("work:worker:"):
        try:
            attended = sorted(str(ref) for ref in field.read_worker(identity.worker_name).get("attended_project_refs")
                              or [] if str(ref or "").strip())
        except DomainError:
            attended = []
        log.warning("pb project resolution refused worker_name=%s code=field_project_ref_required step=coordinate "
                    "action=%s", identity.worker_name, action)
        raise DomainError(
            "field_project_ref_required",
            "This agent works in several projects and this call names a record of one of them: run it in that "
            "project's folder, or add --project-ref.",
            details={"attended_project_refs": attended, "action": action},
        )
    return named


def _leased_message_project(field: SharedFieldStore, identity: Any, args: Any, project_id: str) -> str:
    """The project of the leased message a command acts on (W1098 audit): the one named, else where it lives.

    renew and attachment-read act on one leased message, which names its own project; a multi-project agent need
    not repeat it. The lease is always read, named or not, so a named project that is not the message's is refused
    with ``field_mail_lease_scope_mismatch`` and its real project, never misread as an ended lease.
    """

    lease = field.read_worker_mail_lease(
        project_id, worker_name=identity.worker_name, message_ref=args.message_ref, lease_id=args.lease_id,
        lease_owner=identity.runtime_session_id,
    )
    if project_id:
        return project_id
    ref = str(lease.get("lease_project_ref") or "")
    _log_message_project(identity, ref, args.worker_command)
    return parse_ref(ref).object_id if ref.startswith("work:project:") else ""


def _log_message_project(identity: Any, project_ref: str, command: str) -> None:
    """Log where a command on a leased message acts when none was named: its project, or the direct mailbox."""

    logging.getLogger(__name__).info("pb project resolved worker_name=%s source=message project=%s command=%s",
                                     identity.worker_name, project_ref or "direct", command)


def _resolve_project_ref(args: Any, config: Any, field: SharedFieldStore, identity: Any, *, required: bool,
                         cwd: str | Path | None = None) -> str:
    """The project a command acts for (W1098): ``--project-ref``, else the folder it runs in, else the one attended.

    An explicit project that disagrees with the folder is refused: the agent is in one project's clone and named
    another. Every resolution and refusal is logged with its code (operator, 2 Dec 2026: "all muyst be always
    logged"); never a path outside the agent's own folder names.
    """

    log = logging.getLogger(__name__)
    explicit = str(getattr(args, "project_ref", "") or "").strip()
    worker_name = str(getattr(identity, "worker_name", "") or "")
    folder, named = _folder_project(config, identity, field, cwd) if identity is not None else ("", False)
    if explicit and named and explicit != folder:
        log.warning("pb project resolution refused worker_name=%s code=field_project_ref_folder_mismatch "
                    "flag=%s folder_project=%s", worker_name, explicit, folder)
        raise DomainError(
            "field_project_ref_folder_mismatch",
            f"This folder belongs to {folder}, but the command names {explicit}. Run it in {explicit}'s folder, "
            "or name the folder's project.",
            details={"project_ref": explicit, "folder_project_ref": folder},
        )
    if explicit:
        log.info("pb project resolved worker_name=%s source=flag project=%s", worker_name, explicit)
        return explicit
    if folder:
        log.info("pb project resolved worker_name=%s source=folder project=%s", worker_name, folder)
        return folder
    if not required:
        return ""
    try:
        single = _attended_project_ref(field, worker_name)
    except DomainError as exc:
        log.warning("pb project resolution refused worker_name=%s code=%s step=attended", worker_name, exc.code)
        raise
    log.info("pb project resolved worker_name=%s source=single project=%s", worker_name, single)
    return single


def _own_board_record(field: SharedFieldStore, channel: Any) -> dict[str, Any]:
    name = str(getattr(channel, "worker_name", "") or "")
    try:
        record = field.worker_board_record(name) if name else {}
    except DomainError:
        record = {}
    return record or {"state": "not_received", "note": "The relay stores it from its next heartbeat."}


def _journals_in(
    config: HostRelayConfig, *, worker_name: str, workspace: str
) -> JournalWorkspace:
    """One worker's journals: its own workspace clones and its own index (W343).

    Never the host's repository map: each worker reads and writes project
    state only through its own clone of each repository, the coordinator
    included, so a host checkout that is behind is never a source.
    """

    if config.journal_workspace_root is None:
        raise DomainError(
            "journal_workspace_unconfigured",
            "This host has no journal workspace root.",
        )
    return JournalWorkspace(
        worker_journal_root(config.journal_workspace_root, worker_name),
        RepositoryMap.for_workspace(workspace, machine=MachineHere(
            host_id=config.host_id, allowed_roots=tuple(config.allowed_roots), label=config.host_label)),
    )


def _worker_journals(config: HostRelayConfig, args: Any) -> JournalWorkspace:
    """The calling agent session's journals (W343)."""

    identity = _identity(args)
    channel = config.worker(identity)
    workspace, _source, _note = agent_workspace(
        config,
        recorded=str(getattr(channel, "working_directory", "") or ""),
        alias=str(getattr(channel, "worker_alias", "") or ""),
        worker_name=identity.worker_name,
    )
    # W1060: the journal clone of the project named, or of the one attended, in its folder.
    project_ref = str(getattr(args, "project_ref", "") or "").strip()
    if not project_ref and getattr(channel, "workspace_layout", ""):
        try:
            project_ref = _attended_project_ref(SharedFieldStore(config.field_root), identity.worker_name)
        except DomainError:
            project_ref = ""
    workspace = _project_folder(workspace, channel, project_ref)
    return _journals_in(config, worker_name=identity.worker_name, workspace=workspace)


def context_for_member(context: Mapping[str, Any], member: str) -> dict[str, Any]:
    """The context narrowed to one teammate, by stable name or alias (W393).

    The team list keeps only the matches, and ``team_filter`` says what was
    asked and how many of the whole team matched, so a narrowed read is never
    mistaken for the whole team.
    """

    wanted = str(member or "").strip().lower()
    team = [row for row in context.get("team") or [] if isinstance(row, Mapping)]
    matched = [
        row for row in team
        if wanted in {
            str(row.get("worker_name") or "").lower(),
            str(row.get("worker_alias") or "").lower(),
        }
    ]
    return {
        **context,
        "team": matched,
        "team_filter": {"member": wanted, "matched": len(matched), "team_total": len(team)},
    }


def _worker_project_context(
    config: HostRelayConfig,
    field: SharedFieldStore,
    project_ref: str,
    *,
    channel: Any = None,
    args: Any = None,
    publish_project_files: bool = True,
) -> dict[str, Any]:
    """Where this worker's project stands on this host: its team first, then its journal (W304 finding 39).

    ``args`` (the command's) gives the owner's GitHub key session that reads the project's Core (W1082 track B);
    without it a Core location shows ``core_view_context_unresolved``.

    A just-linked agent could not see its coordinator or teammates: the
    command returned only the journal, and failed when the journal was not
    bound yet. The team comes from the record the relay writes on
    attendance, and a journal that is not available is a named state.
    """

    parsed = parse_ref(project_ref)
    if parsed.kind != "project":
        raise DomainError("field_project_ref_invalid", "Expected a work:project reference.")
    on_host = field._project_path(parsed.object_id).exists()
    # W1233: an agent's read of the team asks the relay for it afresh (bounded wait; else the team the relay holds)
    from .team_refresh import fresh_project_team

    team, team_fresh = fresh_project_team(field, parsed.object_id) if on_host else ([], False)
    coordinator = field.read_project_coordinator(parsed.object_id) if on_host else {}
    roles = field.read_project_roles(parsed.object_id) if on_host else {}
    repositories = (
        field.read_project_repositories(parsed.object_id)
        if on_host
        else {"revision": 0, "repositories": []}
    )
    # The folder this session enrolled from (`pb worker listen`), which the
    # host procedure makes the agent's own workspace. Repositories are set up
    # inside it, one folder per alias (W304 finding 39).
    workspace, workspace_source, outside_note = agent_workspace(
        config,
        recorded=str(getattr(channel, "working_directory", "") or ""),
        alias=str(getattr(channel, "worker_alias", "") or ""),
        worker_name=str(getattr(channel, "worker_name", "") or ""),
    )
    # W1060: a project in its own folder (every further project, and the first once
    # migrated) keeps its clones, files block, wt/, rv/ and scratch/ in <alias>/<project>/.
    common_workspace = workspace
    workspace = _project_folder(workspace, channel, project_ref)
    # W343: the journal and the project's pages are read from this worker's
    # own clone of the journal repository, never from a host checkout.
    journal_branch = next(
        (
            str(entry.get("branch") or "")
            for entry in repositories["repositories"]
            if str(entry.get("role") or "") == "journal"
        ),
        "",
    )
    try:
        journal = _journals_in(
            config,
            worker_name=str(getattr(channel, "worker_name", "") or ""),
            workspace=workspace,
        ).context(project_ref, journal_branch=journal_branch)
        journal_state = {"journal_state": "available"}
    except DomainError as exc:
        journal = {}
        declares_journal = any(
            str(entry.get("role") or "") == "journal" for entry in repositories["repositories"]
        )
        if exc.code == "journal_project_unbound" and on_host and not declares_journal:
            # W370: a project that keeps no journal (none declared, none bound)
            # is not an error: its card's goal and facts are its record.
            journal_state = {"journal_state": "none"}
        else:
            journal_state = {
                "journal_state": "unavailable",
                "journal_error_code": exc.code,
                "journal_error": str(exc),
                **(
                    {"journal_error_details": dict(exc.details)}
                    if exc.details
                    else {}
                ),
            }
    # W370: the card's goal and facts, the same for every agent; absent while
    # the board has sent none (it predates them), so unknown reads as unknown.
    card = field.read_project_card(parsed.object_id) if on_host else {"known": False}
    # W370, operator 2026-09-27: the project's files live in its repositories
    # and the card lists where. Once the board sends that list, it decides the
    # instructions, facts and environment refs, and the label/value facts retire.
    files = (
        field.read_project_files(
            parsed.object_id, worker_name=str(getattr(channel, "worker_name", "") or "")
        )
        if on_host
        else {"known": False}
    )
    files_fields: dict[str, Any] = files_context(workspace, files) if files.get("known") else {}
    # W1063: the card's knowledge package section (W1062), as this agent sees it. Present only once
    # the board has sent the section, so an older board reads as unknown, not as unset.
    knowledge = field.read_project_knowledge(parsed.object_id) if on_host else {"known": False}
    if knowledge.get("known"):
        files_fields.update(
            knowledge_context(
                workspace,
                {"files": files.get("files") or [], "knowledge": knowledge},
                str(getattr(channel, "worker_alias", "") or ""),
                this_host=str(getattr(config, "host_id", "") or ""),
            )
        )
        files_fields["knowledge_revision"] = knowledge["knowledge_revision"]
        # W1067: the package's experiment settings, checked against the card's results role and the hosts index.
        from .experiment_settings import experiments_check

        try:
            team = field.read_project_team(parsed.object_id)
        except Exception:
            team = []
        files_fields.update(experiments_check(
            workspace, knowledge=knowledge, files=files.get("files") or [],
            repositories=field.read_project_repositories(parsed.object_id).get("repositories") or [], team=team))
        # Review of #1065: these describe this host's checkout (where its experiments run), not the Core's view at
        # the default branch commit; the output says so.
        files_fields["experiments_settings_source"] = "checkout"
        # W1165 4c: the card's journal home and PM Center's journals are separate settings; say once, in one
        # sentence, when PM Center doesn't show the journal this project's agents write to.
        from .journal_settings import journals_check

        files_fields.update(journals_check(
            workspace, knowledge=knowledge, journal_home_ref=str(journal.get("journal_home_ref") or ""),
            project_ref=project_ref))
    # W1264: where this machine's copy of the built-ins is, so an agent searches it beside the project's knowledge
    # and can name it to PM Center's program (PM_CENTER_BUILTINS) without guessing a path
    if on_host:
        from .builtins_cache import context_fields as builtins_context_fields

        files_fields.update(builtins_context_fields(_board_builtins_root(config)))
    # W802: the workspace's AGENTS.md / CLAUDE.md come only from this project's files; none, no block.
    rules = (_project_files_block(
        workspace, channel, parsed.object_id, files, knowledge=knowledge, knowledge_fields=files_fields,
        core_context=(_core_context_resolver(args, workspace, parsed.object_id, knowledge,
                                             repositories.get("repositories") or [], field=field, config=config)
                      if args is not None else None),
        governs=_card_governs(field, parsed.object_id, str(getattr(channel, "worker_name", "") or ""), files,
                              knowledge, repositories.get("repositories") or []),
        builtins_root=_board_builtins_root(config),
    ) if on_host and publish_project_files else {})
    # A project has no goal any more (removed 9 Dec 2026): none is returned.
    if files.get("known"):
        card_fields: dict[str, Any] = {"project_card": "known"}
    else:
        card_fields = (
            {
                "project_card": "known",
                "project_facts": card["facts"],
                "project_facts_revision": card["facts_revision"],
            }
            if card.get("known")
            else {"project_card": "unknown", "project_facts_revision": 0}
        )
    return {
        "project_ref": project_ref,
        "project_on_this_host": on_host,
        **card_fields,
        "workspace": workspace,
        **({"common_workspace": common_workspace} if common_workspace != workspace else {}),
        "workspace_source": workspace_source,
        **({"workspace_instructions": rules} if rules else {}),
        **(
            {"workspace_note": f"{outside_note} Work from {workspace}: create it if needed, clone the project's repositories into it, and start this agent's sessions there."}
            if outside_note and workspace
            else {}
        ),
        **(
            {}
            if workspace
            else {
                "workspace_note": (
                    "The host approves no work root, so this agent has no workspace: ask the "
                    "operator to add one (`pb host configure --add-allow-root <path>`). Never "
                    "choose a folder yourself."
                )
            }
        ),
        **(
            {}
            if on_host
            else {"project_note": "The relay writes this project's record on its next poll."}
        ),
        "coordinators": [
            str(member.get("worker_name") or "")
            for member in team
            if str(member.get("role") or "") == "coordinator"
        ],
        # Who acts as coordinator now (W313): address coordinator mail and
        # questions to the holder. Empty until the board reports one.
        "coordinator": {
            key: coordinator[key]
            for key in (
                "state", "holder", "home", "acting", "since", "expected_until",
                "home_available", "home_unavailable_reason", "revision",
            )
            if key in coordinator
        },
        # The optional roles the board carries (W517), beside the coordinator:
        # address knowledge-keeper mail to the role, never to the holder.
        "roles": roles,
        "team": team,
        # W1233: whether this machine's relay answered with a fresh team for this read (else the one it held)
        "team_fresh": team_fresh,
        # This worker's own owner and provider account (W304 finding 47).
        "self": _own_board_record(field, channel),
        # The repositories to set the workspace up from (W304 finding 39).
        "repositories": repositories["repositories"],
        "repositories_revision": repositories["revision"],
        # W368: what this agent commits as in the project, with the exact
        # commands that set it in each clone. Empty when the project sets none.
        "commit_identity": _context_commit_identity(
            field, channel, parsed.object_id, repositories, workspace
        ),
        **journal_state,
        **journal,
        # After the journal's pages: the card's list decides them (W370).
        **files_fields,
    }


PROCEDURE_TARGETS = ("codex", "claude-code")


def _runtime_procedure_state(runtime_kind: str) -> dict[str, Any]:
    """This runtime's installed worker procedure, checked when a session enrolls (W304 U8).

    A runtime added to a host later (Codex after Claude Code) started from
    whatever copy of the skill it found, and host checks covered only the
    runtimes the host already ran. `listen` reads this runtime's own copy, never
    writes it, and when it is not current names the one install command, first
    in `next`, with the re-read that must follow.
    """

    if runtime_kind not in PROCEDURE_TARGETS:
        return {}
    from .procedures import claude_config_root, verify_agent_procedure

    try:
        # W969: this session reads only its own Claude home; verify every home only in `pb procedure verify`.
        [installed] = verify_agent_procedure([runtime_kind], claude_config_dir=claude_config_root(None, None))
    except (DomainError, OSError, ValueError) as exc:
        installed = {"state": "unreadable", "errors": [str(exc)]}
    state = str(installed.get("state") or "")
    view = {
        "target": runtime_kind,
        "state": state,
        "installed_revision": str(installed.get("installed_revision") or ""),
        "source_revision": str(installed.get("source_revision") or ""),
    }
    if state == "current":
        return view
    view["install"] = ["pb", "procedure", "install", "--target", runtime_kind]
    view["rule"] = (
        f"This session's {runtime_kind} worker procedure is {state or 'not current'}. "
        "Run the install command now, then re-read the installed SKILL.md before "
        "the next step: the copy this session loaded is not the one this host's "
        "client carries."
        + (
            " The destination holds a copy Project Board does not own or cannot "
            "read; look at it before adding --force."
            if state in {"conflict", "corrupt", "unreadable"}
            else ""
        )
    )
    return view


def _procedure_targets(args: Any) -> tuple[list[str], str]:
    """The agent kinds whose installed procedure a command checks, and where they came from.

    Named targets are checked as named. Otherwise the kinds this host's relay
    channels run: a host that runs only Claude Code may still hold an old Codex
    skill, and that copy is nobody's procedure (W304 C9, spark1, 2026-09-24).
    A host with no configuration or no channel yet checks both kinds.
    """

    named = [str(item) for item in (getattr(args, "target", None) or [])]
    if named:
        return named, "named"
    try:
        config = HostRelayConfig.load(
            resolve_host_config_path(getattr(args, "config", None))
        )
    except (DomainError, OSError, ValueError):
        return list(PROCEDURE_TARGETS), "default"
    kinds = {
        channel.runtime_kind
        for channel in config.workers
        if channel.state != "disabled" and channel.runtime_kind in PROCEDURE_TARGETS
    }
    if not kinds:
        return list(PROCEDURE_TARGETS), "default"
    return [kind for kind in PROCEDURE_TARGETS if kind in kinds], "host_channels"


# W1066: why a project's package cannot be read here, by W1063 state, for the one line the block then holds.
_PACKAGE_ABSENT_REASONS = {
    "missing": "the folder is not in this agent's clone; pull the repository.",
    "not_cloned": "this agent has no clone of its repository; clone it into this workspace.",
    "elsewhere": "it is a folder on another host, read only there.",
    "host_unmatched": "this agent is in no host's agents list in hosts/hosts.yaml.",
    "host_unknown": "its host is not in the project's hosts index.",
    "hosts_index_missing": "the project's hosts index is not readable here.",
    "invalid": "the stored location does not parse in this pb; update pb.",
}


def _card_governs(field: Any, project_id: str, worker_name: str, files: Mapping[str, Any],
                  knowledge: Mapping[str, Any], repositories: Iterable[Mapping[str, Any]]) -> Callable[[], bool]:
    """Review of #1065: whether the card still says what this context read began from (its files list and
    revision, its knowledge location, its repositories), re-read at the final publish decision."""

    def key(files_now: Mapping[str, Any], knowledge_now: Mapping[str, Any], rows: Iterable[Mapping[str, Any]]) -> tuple:
        return (int(files_now.get("files_revision") or 0),
                json.dumps(list(files_now.get("files") or []), sort_keys=True, default=str),
                str(knowledge_now.get("location") or "").strip(),
                tuple(sorted((str(row.get("alias") or ""), str(row.get("url") or "")) for row in rows)))

    start = key(files, knowledge, repositories)

    def governs() -> bool:
        try:
            now = key(field.read_project_files(project_id, worker_name=worker_name),
                      field.read_project_knowledge(project_id),
                      field.read_project_repositories(project_id).get("repositories") or [])
        except Exception:  # noqa: BLE001 - an unreadable card is not a confirmation
            return False
        return now == start

    return governs


def _core_context_resolver(args: Any, workspace: str, project_id: str, knowledge: Mapping[str, Any],
                           repositories: Iterable[Mapping[str, Any]],
                           field: Any = None, config: Any = None) -> Callable[[], Any] | None:
    """W1082 track B: how ``pb worker context`` reads the Core’s context view.

    The console's resolver (``relay_core_view.context_snapshot``: the HTTPS origin the card lists, its default
    branch's newest commit), with the owner's GitHub key from this command's own key session, the issuer
    ``pb worker push`` and ``gh`` use. The view is kept in the workspace, under ``.pb/context/<project>/``.
    """

    from .project_area import git_package_root
    from .project_connect import github_repository
    from .relay_core_view import CoreViewError, context_snapshot, host_context_snapshot

    location = str(knowledge.get("location") or "").strip()
    if location.startswith("host:"):
        from .knowledge_location import parse_location

        def resolve_host() -> Any:
            try:
                place = parse_location(location)
            except DomainError as exc:
                raise CoreViewError(exc.code, str(exc), step="location") from exc
            if place.host_id != getattr(config, "host_id", None):
                raise CoreViewError("core_view_host_elsewhere",
                                    f"Project context is read only on {place.host_id}. If {place.host_id} is offline, "
                                    "it must be switched on or connected to the board.",
                                    step="location")
            return host_context_snapshot(
                folder=Path(place.path), allowed_roots=config.allowed_roots,
                state_root=Path(workspace) / ".pb", project_id=project_id)

        return resolve_host

    located = git_package_root(workspace, knowledge)
    if located is None:
        return None
    local = located[1]
    alias, core_path = local.parts[0], str(PurePosixPath(*local.parts[1:]))
    listed = next((str(row.get("url") or "") for row in repositories if str(row.get("alias") or "") == alias), "")
    repository = github_repository(listed)
    location = str(knowledge.get("location") or "").strip()

    def still_applies() -> bool:
        """Review of #1065: the card's location and repository are still the ones this view was read for."""

        if field is None:
            return True
        try:
            now = str((field.read_project_knowledge(project_id) or {}).get("location") or "").strip()
            rows = field.read_project_repositories(project_id).get("repositories") or []
        except Exception:  # noqa: BLE001 - an unreadable card is not a confirmation
            return False
        url = next((str(row.get("url") or "") for row in rows if str(row.get("alias") or "") == alias), "")
        return now == location and url == listed

    async def token() -> str:
        try:
            issued = await asyncio.to_thread(lambda: _GitHubKeySession(args).token(repository))
        except Exception as exc:  # noqa: BLE001 - the refusal is named by its code, never the token
            code, _availability = classify_failure(exc)
            raise CoreViewError(
                "core_view_github_key_refused",
                f"The owner's GitHub key did not answer for the Core's repository ({code}); run "
                "pb worker context again when it does.", step="key") from exc
        return str(getattr(issued, "token", "") or "")

    def resolve() -> Any:
        return asyncio.run(context_snapshot(
            clone=Path(workspace) / alias, core_path=core_path, state_root=Path(workspace) / ".pb",
            project_id=project_id, token=token if repository else None, expected_repository=repository,
            still_applies=still_applies))

    return resolve


def _board_builtins_root(config: Any) -> Path | None:
    """W1219: where this machine keeps the board's copy of PM Center's built-ins (beside relay.json), else None."""

    path = getattr(config, "path", None)
    return Path(path).parent / "pm-center-builtins" if path else None


def _view_skills(view: Any, workspace: str, *, runtime_kind: str = "",
                 builtins_root: Path | None = None) -> tuple[list[Any], list[str], dict[str, Any]]:
    """W1190: the view's project skills and the package's built-in ones together, the project's ledger orphans, and
    what the links record says of the built-ins (``builtins_place``, ``builtins_code``, ``builtin_orphans``).

    W1219 step 3: when this machine holds the board's copy of the built-ins, they come from it and go into this
    agent's account profile (:mod:`account_skills`); the workspace links only a built-in the profile withholds
    because another project served through it has its own of that name, and only when this project hasn't."""

    from dataclasses import replace

    from .core_skills import core_skills_verified, with_builtin_skills

    skills, orphans = core_skills_verified(view.data_root, Path(workspace))
    builtin_root = getattr(view, "builtins_root", None)
    code = str(getattr(view, "builtins_code", "") or "")
    meta: dict[str, Any] = {"builtins_place": str(getattr(view, "builtins_place", "") or ""),
                            "builtins_code": "" if code == "builtins_unset" else code, "builtin_orphans": []}
    board = _board_builtins_folder(builtins_root)
    if board is not None:
        builtin, meta["builtin_orphans"] = core_skills_verified(board, Path(workspace), builtin=True)
        meta.update(builtins_place=BOARD_BUILTINS_PLACE, builtins_code="", builtins_managed_root=str(builtins_root))
        account = _account_builtins(workspace, runtime_kind, builtins_root, builtin, {skill.name for skill in skills})
        if account is not None:
            meta["account"] = account
            in_profile = dict.fromkeys(account.linked, "skill_in_account_profile")
            in_profile.update({name: "skill_account_refused" for name, _code in account.refused})
            builtin = [replace(skill, verified=False, code=in_profile[skill.name])
                       if skill.verified and skill.name in in_profile else skill for skill in builtin]
        return with_builtin_skills(skills, builtin), orphans, meta
    if builtin_root is not None:
        builtin, meta["builtin_orphans"] = core_skills_verified(builtin_root, Path(workspace), builtin=True)
        skills = with_builtin_skills(skills, builtin)
    return skills, orphans, meta


BOARD_BUILTINS_PLACE = "the board's copy on this machine"


def _board_builtins_folder(builtins_root: Path | None) -> Path | None:
    """The data folder of the board's copy this machine holds, with its skills, else None (W1219)."""

    if builtins_root is None:
        return None
    from .builtins_cache import current_folder

    folder = current_folder(builtins_root)
    return folder if folder is not None and (folder / "skills").is_dir() else None


def _account_builtins(workspace: str, runtime_kind: str, builtins_root: Path | None, builtin: list[Any],
                      project_names: set[str]) -> Any:
    """Install the built-in skills into this agent's account profile (W1219 step 3); None when it can't, logged."""

    from .account_skills import account_skill_dir, install

    directory = account_skill_dir(runtime_kind)
    if directory is None or builtins_root is None:
        return None
    try:
        return install(directory, builtins_root, builtin, workspace=str(workspace), project_names=project_names)
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "pb worker context step=account_skills outcome=failed code=account_skills_failed profile=%s error=%s",
            directory, type(exc).__name__)
        return None


def _account_builtins_without_data(workspace: str, runtime_kind: str, builtins_root: Path | None) -> None:
    """W1219 step 3: a project with no PM Center data place still gets the board's skills in the account profile
    ("also before the project has PM Center data"); it has no project skills, so it shadows nothing."""

    board = _board_builtins_folder(builtins_root)
    if board is None or not workspace:
        return
    from .core_skills import core_skills_verified

    builtin, _orphans = core_skills_verified(board, Path(workspace), builtin=True)
    _account_builtins(workspace, runtime_kind, builtins_root, builtin, set())


def _managed_roots(meta: Mapping[str, Any]) -> tuple[Path, ...]:
    """W1219 step 3: the board's copy is a second place pb's workspace links may point into."""

    root = meta.get("builtins_managed_root")
    return (Path(os.path.normpath(root)),) if root else ()


def _with_links_meta(links: Any, orphans: list[str], meta: Mapping[str, Any]) -> Any:
    links.orphans = orphans
    for key, value in meta.items():
        if key == "account":
            links.account_dir = str(getattr(value, "directory", "") or "")
        elif key != "builtins_managed_root":
            setattr(links, key, value)
    return links


def _card_branch_skills(workspace: str, *, runtime_kind: str, project_id: str, location: str,
                        core_context: Callable[[], Any] | None,
                        builtins_root: Path | None = None,
                        seen: dict[str, Any] | None = None) -> tuple[list[str], bool, Any]:
    """W1190: the skills section, whether pb's links stand, and the view they refer to (None when they don't), for a
    project whose card lists its files. The caller publishes that view once the block refers to it (W1190 C: the
    relay's "behind" check compares with the current view).

    The files stay the card's; the skills still come from the project's PM Center data place (the operator, 7 Dec
    2026: "on board, nothing belongs to one agent. the knowledge, the utilities, the work belong to project"): a
    ``git:`` Core is read at its default branch's newest commit, as the Core branch reads it, and only skills the
    keeper verified there are linked. Any failure is one coded line, and pb's links go with it; the card's files are
    written as before. The caller holds the workspace lock.

    W1305: ``seen`` receives the view that was read (``view``), or why none was (``code``, ``reason``), so the card's
    files are read from the same view and commit.
    """

    from .core_skills import SkillLinks, ensure_skill_links, render_skills
    seen = {} if seen is None else seen
    from .relay_core_view import CoreViewError, protect_context

    log = logging.getLogger(__name__)
    if not location.startswith(("git:", "host:")):
        return [], False, None
    if core_context is None:
        code, reason = "core_view_context_unresolved", "This pb cannot resolve the Core's commit here."
    else:
        try:
            view = core_context()
            protect_context(view)
        except CoreViewError as exc:
            code, reason = exc.code, exc.reason
        except OSError as exc:
            code, reason = "core_view_snapshot_failed", f"this machine could not write the Core's context view ({type(exc).__name__})."
        else:
            seen["view"] = view
            if not view.data_root.is_dir():
                return [], False, None
            skills, orphans, meta = _view_skills(view, workspace, runtime_kind=runtime_kind,
                                                 builtins_root=builtins_root)
            if not skills and not orphans and not meta["builtins_code"]:
                return [], False, None
            try:
                links = ensure_skill_links(workspace, runtime_kind, skills,
                                           extra_roots=_managed_roots(meta))
            except OSError as exc:
                log.warning("pb worker context step=skills code=skill_links_failed project=%s location=%s error=%s",
                            project_id, location, type(exc).__name__)
                links = SkillLinks(skills=skills, refused=[(skill.name, "skill_links_failed") for skill in skills])
                return render_skills(_with_links_meta(links, orphans, meta)), False, None
            _with_links_meta(links, orphans, meta)
            lines = render_skills(links) or ["", "## Project skills"]
            source = f"`{location}`"
            if view.commit:
                source += f" at `{view.commit[:12]}` (branch `{view.branch}`)"
            lines[2:2] = [f"The team's skills are read from {source}.", ""]
            return lines, True, view
    log.warning("pb worker context step=skills code=%s project=%s location=%s", code, project_id, location)
    seen.update(code=code, reason=reason)
    return (["", "## Project skills", "", f"Not read: {reason} ({code})"], False, None)


def _catalog_rows(view: Any, location: str) -> list[dict[str, Any]] | None:
    """W1318: the project's files from ``project-files.yaml`` in the board's copy on this machine (W1305), never the
    serving machine (the operator, 9 Dec 2026: "however on "machines" tehre's always the local pm center"). None when
    the copy has no catalog: the card's list stays until the dialog writes the catalog. A catalog that can't be read is
    one line with its code, never the card's list instead."""

    if view is None or not location.startswith("git:"):
        return None
    from .relay_project_files import CATALOG_FILE, parse_catalog

    alias, _, core = location[4:].partition("/")
    path = Path(view.data_root) / CATALOG_FILE
    if not path.is_file():
        return None
    root = PurePosixPath(core or ".") / "data" if core else PurePosixPath("data")
    try:
        entries = parse_catalog(path.read_text(encoding="utf-8"))
    except (DomainError, OSError, UnicodeDecodeError) as exc:
        code = str(getattr(exc, "code", "") or "project_files_unreadable")
        logging.getLogger(__name__).warning("pb worker context step=project_files code=%s location=%s", code, location)
        return [{"purpose": "additional", "alias": alias, "path": str(root / CATALOG_FILE), "state": "unread",
                 "code": code, "description": "The project's file list"}]
    return [{"purpose": entry["slot"], "alias": alias, "path": str(root / entry["path"]),
             "description": entry["read_when"] if entry["slot"] == "additional" else entry["description"]}
            for entry in entries]


def _card_rows(workspace: str, listed: Iterable[Mapping[str, Any]], *, location: str,
               seen: Mapping[str, Any]) -> list[dict[str, Any]]:
    """W1305: the card's files for the block. One in the data place's repository is read from the board's copy.

    The operator, 9 Dec 2026 11:49:51Z: "instrutions is something that the team must get them in a central way. each
    machine has that central palce. its the PM center folder per proejct managed by board and always up to date."
    The Card's paths stay as they are; only where they are read from changes: ``<alias>:<path>`` of the data place's
    repository is read at the view's commit (the skills' commit), and its body, without the front matter, is what
    the block imports (W1318). A stale or missing clone changes nothing. A file the view cannot give is one line with
    its code (W1302), never a silent drop, and never read from the clone instead. A file in another repository is
    still read from this workspace's clone, as before.
    """

    from .project_files import listed_file
    from .relay_core_view import view_file_body

    log = logging.getLogger(__name__)
    data_alias = location[4:].split("/", 1)[0] if location.startswith("git:") else ""
    view = seen.get("view")
    rows: list[dict[str, Any]] = []
    for row in listed:
        base: dict[str, Any] = dict(listed_file(workspace, row))
        if row.get("state") == "unread":   # W1318: the catalog itself couldn't be read; shown with its code
            base.update(state="unread", code=str(row.get("code") or ""),
                        reason="the project's file list in the board's copy can't be read")
            rows.append(base)
            continue
        if not data_alias or base["alias"] != data_alias:
            rows.append(base)
            continue
        if view is None:
            code = str(seen.get("code") or "core_view_context_unresolved")
            reason = str(seen.get("reason") or "This pb cannot resolve the data place's commit here.")
            base.update(state="unread", code=code, reason=f"the board's copy was not read: {reason}")
        else:
            target, code = view_file_body(view, Path(workspace) / data_alias, base["path"])
            if target is None:
                base.update(state="unread", code=code,
                            reason=f"it is not in the board's copy at `{view.commit[:12]}`")
            else:
                base.update(state="present", import_path=os.path.relpath(target, workspace),
                            source_commit=view.commit)
        if base.get("code"):
            log.warning("pb worker context step=project_file code=%s path=%s", base["code"], base["path"])
        rows.append(base)
    return rows


def _core_block(workspace: str, *, runtime_kind: str, alias: str, project_id: str, files: Mapping[str, Any],
                knowledge: Mapping[str, Any], knowledge_fields: Mapping[str, Any], location: str,
                core_context: Callable[[], Any] | None,
                governs: Callable[[], bool] | None = None,
                builtins_root: Path | None = None) -> dict[str, Any]:
    """W1082 track B: the block (and skill links) of a project whose files are in a ``git:`` Core.

    The Core is read at its default branch's newest commit, never from this clone's working tree. Every failure,
    a Git refusal or a local write, is written into the block with its code and logged, and pb's skill links go
    with it; nothing falls back. The caller has checked the workspace guards and holds the publish lock.
    """

    from dataclasses import replace as _replace

    from .core_skills import SkillLinks, ensure_skill_links, remove_skill_links, render_skills
    from .project_area import read_area_at
    from .relay_core_view import CoreViewError, protect_context, publish_context
    from .workspace_instructions import (
        ensure_project_files_block, render_package_absent_body, render_package_body,
        render_package_uninitialized_body,
    )

    log = logging.getLogger(__name__)
    superseded = {"state": "superseded", "written": [], "code": "core_context_superseded", "source": "package"}
    state_name = str(knowledge_fields.get("knowledge_state") or "missing")
    code, step, skills_linked, view = "", "context", False, None
    if state_name == "unset":
        # No Core configured: no block, as with no files at all.
        body = ""
    elif state_name in ("present", "missing") or location.startswith("host:"):
        # "missing": this clone predates the Core folder; the verified remote resolves it (review of #1065).
        try:
            if core_context is None:
                raise CoreViewError("core_view_context_unresolved",
                                    "This pb cannot resolve the Core's commit here.", step="context")
            view = core_context()
        except CoreViewError as exc:
            code, step = exc.code, exc.step
            body = render_package_absent_body(location=location, state="snapshot", code=code, reason=exc.reason)
        except OSError as exc:
            # Review of #1065: a local write of the view fails as visibly as a Git refusal.
            code, step = "core_view_snapshot_failed", "publish"
            body = render_package_absent_body(
                location=location, state="snapshot", code=code,
                reason=f"this machine could not write the Core's context view ({type(exc).__name__}).")
        if governs is not None and not governs():
            # Review of #1065: the card changed while the Core was read (files listed again, another location
            # or repository); the newer state stands, and this read changes nothing.
            log.warning("pb worker context step=publish code=core_context_superseded project=%s location=%s",
                        project_id, location)
            return superseded
        if view is not None:
            # Review of #1065: protect the view before anything in the workspace refers to it, so a later prune
            # can never remove a view these instructions or links exposed; if that fails, nothing is exposed.
            try:
                protect_context(view)
            except OSError as exc:
                code, step, view = "core_view_snapshot_failed", "publish", None
                body = render_package_absent_body(
                    location=location, state="snapshot", code=code,
                    reason=f"this machine could not keep the Core's context view ({type(exc).__name__}).")
        if view is not None:
            local_root = PurePosixPath(os.path.relpath(view.data_root, workspace))
            area = read_area_at(view.data_root, local_root)
            if area is not None:
                # B3/B4: skills get their own section, each with its owner, linked where this runtime discovers
                # skills; they leave the further-files list.
                skills, orphans, meta = _view_skills(view, workspace, runtime_kind=runtime_kind,
                                                     builtins_root=builtins_root)
                try:
                    links = ensure_skill_links(workspace, runtime_kind, skills, extra_roots=_managed_roots(meta))
                    skills_linked = True
                except OSError as exc:
                    links = SkillLinks(skills=skills, refused=[(skill.name, "skill_links_failed") for skill in skills])
                    log.warning("pb worker context step=skills code=skill_links_failed project=%s location=%s "
                                "error=%s", project_id, location, type(exc).__name__)
                _with_links_meta(links, orphans, meta)
                area = _replace(area, further=tuple(item for item in area.further
                                                    if item.path.parts[:1] != ("skills",)))
                body = "\n".join([render_package_body(area, runtime_kind, location=location,
                                                       commit=view.commit, branch=view.branch),
                                  *render_skills(links)])
            else:
                # A's contract (adopting-the-package.md, section 4): a configured Core without instructions is a
                # visible coded failure whatever the card's files revision, so the agents never silently work
                # without them; only an unset Core writes no block (the operator's "and in case of new project
                # even NONE", 2026-10-13, for a project with nothing configured).
                code = "core_instructions_missing" if view.data_root.is_dir() else "core_not_initialized"
                body = render_package_uninitialized_body(location=location, code=code)
    else:
        code = "core_unreadable"
        body = render_package_absent_body(
            location=location, state=state_name, code=code,
            reason=_PACKAGE_ABSENT_REASONS.get(state_name, "it is not readable from this host."))
    if not skills_linked:
        # No Core view was read (or its links failed): no pb skill link may outlive it. The board's skills still go
        # into the account profile (W1219 step 3).
        _account_builtins_without_data(workspace, runtime_kind, builtins_root)
        try:
            remove_skill_links(workspace, extra_roots=_managed_roots({"builtins_managed_root": builtins_root}))
        except OSError as exc:
            log.warning("pb worker context step=skills code=skill_links_not_removed project=%s location=%s "
                        "error=%s", project_id, location, type(exc).__name__)
    if code:
        log.warning("pb worker context step=%s code=%s project=%s state=%s location=%s",
                    step, code, project_id, state_name, location)
    try:
        state = ensure_project_files_block(
            workspace, alias=alias, runtime_kind=runtime_kind, project_id=project_id,
            files_revision=int(files.get("files_revision") or 0), files=[], body=body,
            knowledge_revision=int(knowledge.get("knowledge_revision") or 0),
        )
    except OSError as exc:
        # Review of #1065: the instructions could not be updated; say so, and leave no pb skill link behind.
        log.warning("pb worker context step=block code=core_block_not_written project=%s location=%s error=%s",
                    project_id, location, type(exc).__name__)
        try:
            remove_skill_links(workspace, extra_roots=_managed_roots({"builtins_managed_root": builtins_root}))
        except OSError:
            pass
        return {"state": "not_written", "reason": type(exc).__name__, "code": "core_block_not_written",
                "source": "package"}
    result = {key: state[key] for key in ("state", "written") if key in state} | {"source": "package"}
    if view is not None:
        # Review of #1065: only now that the instructions and links refer to this view does it become current, so
        # a failed or interrupted publication never ages a view the workspace still refers to.
        try:
            publish_context(view)
        except OSError as exc:
            code = code or "core_view_publish_failed"
            log.warning("pb worker context step=publish code=core_view_publish_failed project=%s location=%s "
                        "error=%s", project_id, location, type(exc).__name__)
    return result | ({"code": code} if code else {})


def _publish_lock_failed(workspace: str, *, alias: str, runtime_kind: str, project_id: str,
                         files: Mapping[str, Any], location: str, error: OSError, core_branch: bool,
                         builtins_root: Path | None = None) -> dict[str, Any]:
    """Review of #1065: the workspace publish lock cannot be taken; retire what pb can, and say what remains.

    Nothing new is published without the lock. pb's Core skill links go and the block becomes a coded failure,
    so no stale Core instructions stay active; whatever of that could not be done is reported by name.
    """

    from .core_skills import remove_skill_links
    from .workspace_instructions import ensure_project_files_block, render_package_absent_body

    code = "core_context_lock_failed"
    logging.getLogger(__name__).warning(
        "pb worker context step=lock code=%s project=%s location=%s error=%s",
        code, project_id, location, type(error).__name__)
    not_retired: list[str] = []
    try:
        remove_skill_links(workspace, extra_roots=_managed_roots({"builtins_managed_root": builtins_root}))
    except OSError:
        not_retired.append("skill_links")
    body = render_package_absent_body(
        location=location or "the project's files", state="lock", code=code,
        reason=f"this workspace's publish lock could not be taken ({type(error).__name__}); run pb worker context "
               "again once the workspace folder can be locked.")
    try:
        state = ensure_project_files_block(
            workspace, alias=alias, runtime_kind=runtime_kind, project_id=project_id,
            files_revision=int(files.get("files_revision") or 0), files=[], body=body)
    except OSError:
        state = {"state": "not_written", "written": []}
        not_retired.append("instructions_block")
    result = {"state": state.get("state", "not_written"), "written": state.get("written", []), "code": code,
              "reason": type(error).__name__}
    if not_retired:
        result["not_retired"] = not_retired
    return result | ({"source": "package"} if core_branch else {})


def _project_files_block(workspace: str, channel: Any, project_id: str, files: Mapping[str, Any], *,
                         knowledge: Mapping[str, Any] | None = None,
                         knowledge_fields: Mapping[str, Any] | None = None,
                         core_context: Callable[[], Any] | None = None,
                         governs: Callable[[], bool] | None = None,
                         builtins_root: Path | None = None) -> dict[str, Any]:
    """W802: write, refresh or remove the workspace's project-files block; never fails the calling command.

    Operator, 2026-10-13: "CLAUDE.md / AGENTS.md made from project file (which we have multiple of them).",
    "and in case of new project even NONE", "the folders must be aliases".

    W1066 (design note and amendment 1): while the card lists project files, they make the block, so a project
    with no package is unchanged. Once the card lists none and a knowledge location is set, the block comes from
    the package's project area; when this agent cannot read it, the block says so in one line. There is no
    fallback to the card: a migrated card has nothing left to fall back to.
    """

    from .core_skills import remove_skill_links
    from .project_files import listed_file
    from . import relay_core_view
    from .workspace_instructions import ensure_project_files_block, remove_legacy_rules, workspace_refusal

    runtime_kind = str(getattr(channel, "runtime_kind", "") or "")
    alias = str(getattr(channel, "worker_alias", "") or "")
    if not workspace or runtime_kind not in PROCEDURE_TARGETS:
        return {}
    try:
        if not files.get("known"):
            # No files list from the board yet: only W779's retired pb-rules block and link go.
            if not alias or Path(workspace).name != alias:
                return {}
            state = remove_legacy_rules(workspace)
            return {"state": state["state"], "written": state["written"]} if state["written"] else {}
        listed = [row for row in files.get("files") or [] if isinstance(row, Mapping)]
        location = str((knowledge or {}).get("location") or "").strip() if (knowledge or {}).get("known") else ""
        core_branch = not listed and location.startswith(("git:", "host:"))
        # Review of #1065: the workspace guards come before pb changes anything in it, skill links included.
        refusal = workspace_refusal(workspace, alias)
        if refusal:
            return {"state": refusal, "written": []} | ({"source": "package"} if core_branch else {})
        # Both branches publish under one workspace lock (review of #1065): a Core read never overwrites card files
        # written after it began, nor the reverse; each re-checks the card at its final decision.
        try:
            lock = relay_core_view.directory_lock(Path(workspace))
            lock.__enter__()
        except OSError as exc:
            return _publish_lock_failed(workspace, alias=alias, runtime_kind=runtime_kind, project_id=project_id,
                                        files=files, location=location, error=exc, core_branch=core_branch,
                                        builtins_root=builtins_root)
        try:
            if core_branch:
                return _core_block(
                    workspace, runtime_kind=runtime_kind, alias=alias, project_id=project_id, files=files,
                    knowledge=knowledge or {}, knowledge_fields=knowledge_fields or {}, location=location,
                    core_context=core_context, governs=governs, builtins_root=builtins_root)
            if governs is not None and not governs():
                return {"state": "superseded", "written": [], "code": "core_context_superseded"}
            # The card's files; the skills still come from the project's data place (W1190). With no Core read, pb's
            # links to Core skills go (W1082 B3).
            # W1305: the Card's files in the data place's repository are read from the board's copy (the same view
            # and commit as the skills), never from this agent's clone; others still come from the clone.
            seen: dict[str, Any] = {}
            skill_lines, skills_linked, skills_view = _card_branch_skills(
                workspace, runtime_kind=runtime_kind, project_id=project_id, location=location,
                core_context=core_context, builtins_root=builtins_root, seen=seen)
            catalog = _catalog_rows(seen.get("view"), location)
            rows = _card_rows(workspace, listed if catalog is None else catalog, location=location, seen=seen)
            view = seen.get("view")
            if skills_view is None and view is not None and (
                    location.startswith("host:") or any(row.get("import_path") for row in rows)):
                skills_view = view
            if not skills_linked:
                remove_skill_links(workspace, extra_roots=_managed_roots({"builtins_managed_root": builtins_root}))
                # W1219 step 3: no project skills were read here, so the board's skills go into the account profile
                # alone ("also before the project has PM Center data")
                _account_builtins_without_data(workspace, runtime_kind, builtins_root)
            body = None
            if skill_lines:
                from .workspace_instructions import render_body
                body = "\n".join([render_body(rows, runtime_kind), *skill_lines])
            state = ensure_project_files_block(
                workspace, alias=alias, runtime_kind=runtime_kind, project_id=project_id,
                files_revision=int(files.get("files_revision") or 0), files=rows, body=body,
            )
            if skills_view is not None:
                # W1190 C: as the Core branch does, the view becomes current only once the block and links refer
                # to it; the relay's newer-commit check compares with it.
                from .relay_core_view import publish_context

                try:
                    publish_context(skills_view)
                except OSError as exc:
                    logging.getLogger(__name__).warning(
                        "pb worker context step=publish code=core_view_publish_failed project=%s location=%s "
                        "error=%s", project_id, location, type(exc).__name__)
        finally:
            lock.__exit__(None, None, None)
    except OSError as exc:
        return {"state": "not_written", "reason": type(exc).__name__}
    return {key: state[key] for key in ("state", "written") if key in state}


def _procedure_command(args: Any) -> dict[str, Any]:
    from .procedures import (
        install_agent_procedure,
        source_package,
        source_path,
        verify_agent_procedure,
    )

    targets, targets_from = _procedure_targets(args)
    package = source_package()

    if args.procedure_command == "show":
        return {
            "procedure": str(source_path()),
            "package": package,
            "installed": verify_agent_procedure(
                targets,
                home=getattr(args, "home", None),
                claude_config_dir=getattr(args, "claude_config_dir", None),
                codex_home=getattr(args, "codex_home", None),
            ),
            "instruction": (
                "Install the complete package for future sessions. A running session "
                "must explicitly re-read its installed SKILL.md."
            ),
        }
    if args.procedure_command == "verify":
        verified = verify_agent_procedure(
            targets, home=args.home, claude_config_dir=getattr(args, "claude_config_dir", None),
            codex_home=getattr(args, "codex_home", None),
        )
        if any(row["state"] != "current" for row in verified):
            raise DomainError(
                "work_agent_procedure_verification_failed",
                "One or more installed worker procedure packages are not current and intact.",
                status=409,
                details={
                    "package": package,
                    "targets": targets,
                    "targets_from": targets_from,
                    "installed": verified,
                },
            )
        result = {
            "procedure": str(source_path()),
            "package": package,
            "targets": targets,
            "targets_from": targets_from,
            "verified": verified,
        }
        if getattr(args, "detail", False):
            result["detail"] = True
        return result
    if args.procedure_command == "install":
        claude_code = "claude-code" in (args.target or [])
        if claude_code:
            # The hooks name this install's own pb; one that cannot be named is refused before anything is written.
            from .claude_settings import pb_command

            hook_pb = pb_command()
        # A host that already runs another client switches to the package
        # running this install first, the whole host at once, so the skill
        # installed below matches the pb, launcher and relay that run it.
        switched = _switch_host_to_installing_package()
        installing = _installing_pb()
        if switched:
            launcher_pb = str(switched.get("launcher") or "")
            if launcher_pb:
                installing = {**(installing or {}), "pb": launcher_pb}
                if claude_code:
                    hook_pb = launcher_pb
        installed = install_agent_procedure(
            args.target,
            home=args.home,
            force=args.force,
            allow_downgrade=bool(getattr(args, "allow_downgrade", False)),
            installed_by=installing,
            claude_config_dir=getattr(args, "claude_config_dir", None),
            codex_home=getattr(args, "codex_home", None),
        )
        result = {
            "procedure": str(source_path()),
            "package": package,
            "installed": installed,
        }
        if switched:
            # The switch already pointed ~/.local/bin/pb at the new release.
            result["switched"] = switched
            result["launcher"] = {"path": str(switched.get("launcher") or ""), "state": "selected"}
        elif installing and installing.get("pb"):
            # W495: one pb command at ~/.local/bin/pb from the first install on.
            from .procedures import _home_path
            from .release_install import ensure_install_launcher

            result["launcher"] = ensure_install_launcher(_home_path(args.home), pb=installing["pb"])
        if claude_code:
            # The status line and hooks a Claude Code worker needs (W304 finding 45).
            from .claude_settings import merge_claude_code_settings
            from .procedures import _home_path, claude_config_root, claude_config_roots

            # W969: every Claude home the skill went to gets the hooks too, and only those (W975);
            # claude_code_settings is the session's own when covered, else the first folder written,
            # and claude_code_settings_by_dir names each directory written.
            own = claude_config_root(args.home, None)
            by_dir = []
            # W1167: the agents' workspace root is trusted in each profile, so a session started there never
            # stops at Claude Code's workspace trust dialog ("No, exit" is its default).
            from .claude_settings import accept_workspace_trust

            from .claude_settings import agent_profiles, interactive_sessions, unattended_choice, unattended_decision

            workspace_root, workers = _agent_workspace_root(), _host_workers()
            agents = agent_profiles(workers)
            all_agent_sessions = set().union(*agents.values()) if agents else set()
            for config_dir in claude_config_roots(args.home, getattr(args, "claude_config_dir", None)):
                # W1167 follow-up (the coordinator, on claude-dev's review of #1172): only a profile an agent worker
                # is bound to, and not one a person also works in unless that person chose it.
                bound = bool(agents.get(os.path.realpath(config_dir)))
                write, why = unattended_decision(
                    bound=bound, interactive=interactive_sessions(config_dir, all_agent_sessions) if bound else 0,
                    choice=unattended_choice(config_dir))
                merged = merge_claude_code_settings(_home_path(args.home), pb=hook_pb, config_dir=config_dir,
                                                    unattended=write)
                merged["unattended"] = "written" if write else why
                if write:
                    merged["workspace_trust"] = (
                        accept_workspace_trust(config_dir, home=_home_path(args.home), folder=workspace_root)
                        if workspace_root
                        else {"changed": False, "state": "no_workspace_root",
                              "note": "This machine's relay configuration names no agents' workspace root yet "
                                      "(pb setup); run pb procedure install again after it."})
                by_dir.append({"config_dir": str(config_dir), **merged})
                if config_dir == own or "claude_code_settings" not in result:
                    result["claude_code_settings"] = merged
            result["claude_code_settings_by_dir"] = by_dir
        return result
    raise ValueError(f"unsupported procedure command: {args.procedure_command}")


def _host_workers() -> tuple[Any, ...]:
    """The worker channels this machine's relay configuration names (W1167), or none before setup."""

    from .first_run import _default_config
    from .host_config import HostRelayConfig

    path = _default_config(None)
    if not path or not Path(path).is_file():
        return ()
    try:
        return tuple(HostRelayConfig.load(path).workers)
    except (DomainError, OSError, ValueError):
        return ()


def _agent_workspace_root() -> str:
    """The agents' workspace root this machine's relay configuration names (W1167), or "" before setup."""

    from .first_run import _default_config
    from .host_config import HostRelayConfig

    path = _default_config(None)
    if not path or not Path(path).is_file():
        return ""
    try:
        return HostRelayConfig.load(path).effective_agent_workspace_root
    except (DomainError, OSError, ValueError):
        # An unreadable relay configuration is pb status's to report; the install says the root is unknown.
        return ""


def _installed_source_checkout() -> dict[str, Any] | None:
    """The git checkout and commit the running project-board was pip-installed from, if any.

    pip records a local install's folder in ``direct_url.json``. When that
    folder is the package inside an App Ecosystem checkout whose client
    package trees match its HEAD, the install is that commit; otherwise the
    install is not a commit and is named so.
    """

    import json
    import subprocess
    from importlib import metadata
    from urllib.parse import unquote, urlparse

    from .source_manifest import APP_ECOSYSTEM_SOURCE_PATHS

    try:
        raw = metadata.distribution("project-board").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    if not raw:
        return None
    url = str(json.loads(raw).get("url") or "")
    if not url.startswith("file://"):
        return None
    folder = Path(unquote(urlparse(url).path))

    def git(where: Path | str, *argv: str) -> str:
        try:
            done = subprocess.run(["git", "-C", str(where), *argv], capture_output=True, text=True, check=False)
        except OSError:
            return ""
        return done.stdout.strip() if done.returncode == 0 else ""

    root = git(folder, "rev-parse", "--show-toplevel") if folder.is_dir() else ""
    if not root:
        return {"folder": str(folder), "repository": "", "commit": "", "changed": [], "reason": "not_a_git_checkout"}
    commit = git(root, "rev-parse", "HEAD")
    # The host runs a commit, so the client package trees must match it.
    changed = [
        line[3:]
        for line in git(root, "status", "--porcelain", "--untracked-files=no", "--", *APP_ECOSYSTEM_SOURCE_PATHS).splitlines()
        if line.strip()
    ] if commit else []
    return {
        "folder": str(folder),
        "repository": root,
        "commit": commit,
        "changed": changed,
        "reason": "uncommitted_changes" if changed else ("" if commit else "no_commit"),
    }


def _switch_host_to_installing_package() -> dict[str, Any] | None:
    """Make the package running `pb procedure install` the whole host's client.

    Operator, 2026-10-05: "the user should have no any idea if this is new
    install or no. it simply must work smoothly and easy. with couple of
    lines." and "i asked many times to maek the client install fully
    functional according to the "connect the machine" tutorial. for both from
    soucres and from release mode."

    A configured host whose selection is not this package switches the same
    way `pb source` does, release environment, launcher, relay and selection
    together: an install from an App Ecosystem checkout becomes `use-code` at
    that checkout's HEAD, an install from the package index `use-release` at
    its version. It changes nothing on a host with no configuration (setup
    selects later), on a host that already runs this package, or when it runs
    inside a selected release (`~/.local/bin/pb procedure install` after
    `pb source use-code` keeps that snapshot). An install from a checkout with
    uncommitted client changes, or from a folder that is not a checkout, is
    refused with the reason: the host can only run a commit.
    """

    from .relay_service import STARTUP_WAIT_SECONDS
    from .relay_source import client_source_root, read_selection
    from .source_control import ClientSourceController, installed_release_source, source_matches

    try:
        config = resolve_host_config_path(None)
    except DomainError:
        return None
    try:
        observed = installed_release_source()
    except DomainError:
        return None
    if str(observed.get("mode") or "") != "released" or observed.get("release_id"):
        return None
    try:
        selected = read_selection(client_source_root(config))
    except DomainError:
        selected = {}
    checkout = _installed_source_checkout()
    controller = ClientSourceController(config)
    previous = {key: selected.get(key) for key in ("mode", "version", "commit") if selected.get(key)}
    if checkout is None:
        version = str(observed.get("version") or "")
        if str(selected.get("mode") or "") == "released" and source_matches(observed, selected):
            return None
        outcome = controller.use_release(expect_version=version, wait_seconds=STARTUP_WAIT_SECONDS)
        how = {"source": "release", "version": version}
    else:
        if checkout["reason"]:
            raise DomainError(
                "work_client_install_not_a_commit",
                "This pb was installed from a folder the host cannot run as a commit "
                f"({checkout['reason']}). Commit or discard the changes in the client packages, "
                "reinstall them, and run pb procedure install again.",
                status=409,
                details=checkout,
            )
        commit = checkout["commit"]
        if str(selected.get("mode") or "") == "snapshot" and str(selected.get("commit") or "") == commit:
            return None
        outcome = controller.use_code(
            repository=checkout["repository"], ref=commit, expect=commit, wait_seconds=STARTUP_WAIT_SECONDS
        )
        how = {"source": "code", "repository": checkout["repository"], "commit": commit}
    return {
        **how,
        "previous": previous,
        "launcher": str(controller.launcher),
        "activation": outcome,
    }


def _installing_pb() -> dict[str, Any] | None:
    """The pb running this install, for the skill to find it (W304 finding 7); None when it has no path."""

    from importlib.metadata import PackageNotFoundError, version

    from .claude_settings import pb_command

    try:
        pb = pb_command()
    except DomainError:
        return None
    try:
        installed_version = version("project-board")
    except PackageNotFoundError:
        installed_version = ""
    return {"pb": pb, "version": installed_version, "python": sys.executable, "installed_at": utc_now()}


def _keyring_command(args: Any) -> dict[str, Any]:
    """W1236: pb keyring unlock."""

    from .keyring_unlock import unlock
    from .relay_service import RelayService

    restart = None
    try:
        service = RelayService.create(resolve_host_config_path(args.config))
        if service.definition_path.exists():
            restart = service.restart
    except DomainError:
        restart = None   # no host configuration here: the store is still unlocked, and the result says so
    return unlock(restart_relay=restart)


def _relay_service_command(args: Any) -> dict[str, Any]:
    from .relay_service import RelayService

    service = RelayService.create(resolve_host_config_path(args.config))
    name = args.relay_service_command
    if name == "install":
        return service.install()
    operation = getattr(service, name)
    return operation()


def _source_command(args: Any) -> dict[str, Any]:
    from .relay_service import STARTUP_WAIT_SECONDS
    from .source_control import ClientSourceController

    if args.source_command == "use-code":
        retired = sorted(
            f"--{name[len('retired_'):].replace('_', '-')}"
            for name, value in vars(args).items()
            if name.startswith("retired_") and value is not None
        )
        if retired:
            raise DomainError(
                "work_client_source_kdcube_retired",
                "The Project Board client no longer includes KDCube source (W322): "
                f"drop {', '.join(retired)} and select the App Ecosystem commit alone. "
                "Reinstall the procedure (pb procedure install) if it still names them.",
                status=400,
                details={"retired_arguments": retired},
            )
    if args.source_command == "versions":
        # Read-only, and useful before setup: a machine with no configuration
        # uses the default release store.
        from .release_install import default_release_root
        from .relay_source import client_release_root
        from .source_versions import source_versions

        try:
            root = client_release_root(resolve_host_config_path(args.config))
        except DomainError:
            root = default_release_root()
        return source_versions(root, choose=args.choose, index=args.index_url)
    controller = ClientSourceController(resolve_host_config_path(args.config))
    if args.source_command == "status":
        return controller.status()
    wait = getattr(args, "wait_seconds", None)
    wait_seconds = STARTUP_WAIT_SECONDS if wait is None else float(wait)
    if args.source_command == "use-code":
        return controller.use_code(
            repository=args.repository,
            ref=args.ref,
            expect=args.expect,
            wait_seconds=wait_seconds,
        )
    if args.source_command == "use-release":
        return controller.use_release(
            expect_version=args.expect_version,
            wait_seconds=wait_seconds,
        )
    raise ValueError(f"unsupported source command: {args.source_command}")


async def _relay(args: Any) -> Any:
    from connection_hub.caller.paths import StatePaths
    from connection_hub.caller.remote_mcp import connect_remote_tools
    from .agent_services import gateway_url, run_agent_services
    from connection_hub.caller.profile_connection import (
        connect_profile_tools,
        resolve_profile_bearer,
    )
    from connection_hub.caller.authorization.profile_session import (
        drain_pending_refreshes,
    )
    from connection_hub.caller.services import build_caller_services
    from service_foundation.host_relay import HostRelayPolicy, HostRelayRuntime

    from app_foundation.data_bus import (
        DelegatedCardCredential,
        FederatedDataBusClient,
    )

    from .mcp_client import (
        ProblemBoardDataBusClient,
        ProblemBoardMcpClient,
        governed_endpoint_identity,
    )
    from .relay import (
        CONFIG_SCHEMA,
        ProblemBoardHostRelayAdapter,
        ProblemBoardRelaySupervisor,
        RelayConfig,
        channel_lifecycle_labels,
        transient_failure,
    )
    from .relay_admission import (
        credential_for_bearer,
        open_with_one_refresh,
        reconnect_credential_source,
    )
    from .relay_failures import descriptor_limit_label, staged_failure
    from .relay_service import CLIENT_SOURCE_PATHS, STARTUP_RECORD_NAME
    from .relay_source import describe_source, source_line, write_startup_record
    from ..contract.worker_stream import worker_stream_partition

    config_path = resolve_host_config_path(args.config)
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if raw.get("schema") == HOST_CONFIG_SCHEMA:
        host = HostRelayConfig.load(config_path)

        @asynccontextmanager
        async def connector(host_config, channel, *, replacement_epoch):
            paths = (
                StatePaths(host_config.connection_hub_state_root)
                if host_config.connection_hub_state_root is not None
                else StatePaths.default()
            )
            services = build_caller_services(paths=paths)
            profile = services.profiles.require(channel.profile)
            if profile.endpoint.rstrip("/") != host_config.endpoint.rstrip("/"):
                raise DomainError(
                    "work_relay_profile_endpoint_mismatch",
                    "The worker profile points at a different governed MCP endpoint.",
                    status=409,
                )
            # The card opens the session itself. There is no exchange, so
            # nothing here mints a credential that outlives the card it came
            # from: revoking the card ends this session rather than leaving a
            # token valid until it lapses.
            started = time.monotonic()
            try:
                bearer = await resolve_profile_bearer(
                    profile_name=channel.profile,
                    profiles=services.profiles,
                    credentials=services.credentials,
                    oauth_sessions=services.oauth_profile_sessions,
                )
            except Exception as exc:
                failure = staged_failure(
                    exc, operation="card.resolve_credential", target=channel.profile,
                    elapsed_seconds=time.monotonic() - started,
                    retryable=retryable(exc),
                )
                if failure is exc:
                    raise
                raise failure from exc
            if not profile.access_id:
                raise DomainError(
                    "work_relay_card_address_missing",
                    "The worker profile does not record its delegated Card address.",
                    status=409,
                )
            endpoint = urlsplit(host_config.endpoint)
            bundle_id, card_resource = governed_endpoint_identity(
                host_config.endpoint
            )
            platform_url = urlunsplit((endpoint.scheme, endpoint.netloc, "", "", ""))

            def card_credential(
                current_bearer: str, session_expires_at: int = 0
            ) -> DelegatedCardCredential:
                return DelegatedCardCredential(
                    tenant=host_config.tenant,
                    project=host_config.platform_project,
                    bundle_id=bundle_id,
                    resource=card_resource,
                    bearer_token=current_bearer,
                    session_expires_at=session_expires_at,
                )

            async def current_bearer() -> str:
                return await resolve_profile_bearer(
                    profile_name=channel.profile,
                    profiles=services.profiles,
                    credentials=services.credentials,
                    oauth_sessions=services.oauth_profile_sessions,
                )

            # A refused admission with an OAuth-backed profile re-mints the
            # session once through the card (relay_admission). A static bearer
            # has nothing to refresh with and keeps the refusal as it came.
            refresh_bearer = None
            if (
                getattr(profile, "auth_type", "static_bearer") == "oauth"
                and services.oauth_profile_sessions is not None
            ):
                sessions = services.oauth_profile_sessions

                async def refresh_bearer() -> str:
                    return await sessions.refresh_access_token(channel.profile)

            # W1140: when the bearer presented to the Data Bus lapses, so the
            # socket renews its session before the gateway refuses it. Only an
            # OAuth profile can tell, and only a profile that can refresh can
            # renew; a static bearer keeps no time.
            bearer_expiry = None
            if refresh_bearer is not None and callable(
                getattr(services.oauth_profile_sessions, "access_token_expiry", None)
            ):
                expiry_sessions = services.oauth_profile_sessions

                async def bearer_expiry(presented: str) -> int:
                    return await expiry_sessions.access_token_expiry(channel.profile, presented)

            async def open_bus(bearer_now: str) -> FederatedDataBusClient:
                bus = FederatedDataBusClient(
                    platform_url=platform_url,
                    credential=await credential_for_bearer(
                        card_credential, bearer_now, bearer_expiry, channel.profile
                    ),
                    # The socket reconnects on its own after a transport drop,
                    # and each reconnect handshake presents the bearer valid at
                    # that moment, not the one captured here (relay_admission).
                    credential_source=reconnect_credential_source(
                        resolve_bearer=current_bearer,
                        refresh_bearer=refresh_bearer,
                        credential=card_credential,
                        profile=channel.profile,
                        bearer_expiry=bearer_expiry,
                    ),
                    lifecycle_labels=channel_lifecycle_labels(
                        channel, replacement_epoch
                    ),
                    # W573: a permanent credential refusal ends the socket's
                    # own reconnect, from the same code set the relay parks a
                    # channel on (W461 C4 fix 1).
                    refusal_classifier=permanent_credential_refusal,
                )
                # W1068: console inputs are consumed from this socket's first event on, before any adapter of
                # this Card registers its hook (review of #1051).
                from .relay_core_view import guard_input_events

                guard_input_events(bus)
                try:
                    await bus.connect()
                except BaseException:
                    await bus.close()
                    raise
                return bus

            started = time.monotonic()
            try:
                data_bus, admission = await open_with_one_refresh(
                    open_bus=open_bus,
                    bearer=bearer,
                    refresh_bearer=refresh_bearer,
                    profile=channel.profile,
                    target=platform_url,
                )
            except Exception as exc:
                failure = staged_failure(
                    exc, operation="data_bus.connect", target=platform_url,
                    elapsed_seconds=time.monotonic() - started,
                    retryable=retryable(exc),
                )
                if failure is exc:
                    raise
                raise failure from exc
            if admission.get("refreshed"):
                logging.getLogger(__name__).info(
                    "Data Bus admitted profile=%s after one Card session refresh (refusal code=%s)",
                    channel.profile,
                    (admission.get("first_refusal") or {}).get("code") or "unnamed",
                )
            try:
                async def github_key(project_ref: str, repository: str) -> GitHubToken:
                    # The coordinator's card edits push with its owner's GitHub key (W371).
                    return await issue_token(
                        post=_post_json,
                        url=issue_url(host_config.endpoint, host_config.tenant, host_config.platform_project),
                        bearer=await current_bearer(),
                        project_ref=project_ref,
                        repository=repository,
                    )

                gateway = gateway_url(host_config.endpoint, host_config.tenant, host_config.platform_project)

                async def agent_services(action: str, payload: Mapping[str, Any]) -> dict[str, Any]:
                    # W918: the services this Card allows, through Connection Hub's gateway
                    # with the Card's own bearer; the bearer stays in this relay.
                    bearer_now = await current_bearer()
                    return await run_agent_services(
                        action, payload,
                        open_tools=lambda: connect_remote_tools(endpoint=gateway, bearer=bearer_now),
                        gateway=gateway,
                    )

                yield ProblemBoardDataBusClient(
                    data_bus,
                    partition_ref=worker_stream_partition(
                        f"card:{profile.access_id}"
                    ),
                    github_key=github_key,
                    agent_services=agent_services,
                    message_timing=host_config.message_timing,
                )
            finally:
                await data_bus.close()

        from connection_hub.caller.errors import UpstreamError

        try:
            from app_foundation.mcp.client import RemoteMcpConnectionError
        except Exception:  # pragma: no cover - optional transport dependency
            RemoteMcpConnectionError = ()  # type: ignore[assignment]
        try:
            from mcp.shared.exceptions import MCPError
        except Exception:  # pragma: no cover - optional transport dependency
            MCPError = ()  # type: ignore[assignment]

        def retryable(error: BaseException) -> bool:
            # The governed endpoint answering 429 or refusing a connection is a
            # transport condition of this cycle, not a configuration fault.
            if isinstance(error, (UpstreamError, RemoteMcpConnectionError, MCPError)):
                return True
            return transient_failure(error)

        adapter = ProblemBoardRelaySupervisor(
            config_path=config_path,
            connector=connector,
            retryable=retryable,
        )
        if args.once:
            # A one-shot probe reports each channel's finished turn. The
            # service cycle waits for no turn (W456).
            adapter.CHANNEL_TURN_CYCLE_GRACE_SECONDS = (
                adapter.CHANNEL_TURN_DEADLINE_SECONDS
                + adapter.CHANNEL_TURN_CLEANUP_SECONDS
            )
        # The effective descriptor ceiling, once per start. A relay begun
        # before the service definition carried a limit runs under the
        # session default until it is reinstalled, and this line is how a
        # log reader knows which.
        # And where the code came from: one exported commit, or the checkout
        # with its head and dirty flag as evidence. The same facts go into a
        # startup record the activation command waits for, so "activated"
        # is said by the process that started and not by the one that asked
        # for it.
        source = describe_source(Path(__file__), scope_paths=CLIENT_SOURCE_PATHS)
        logging.getLogger(__name__).info(
            "Problem Board relay starting pid=%s file_descriptor_limit=%s %s",
            os.getpid(),
            descriptor_limit_label(),
            source_line(source),
        )
        if not args.once:
            # A foreground `pb relay --once` is a check, not the service. Its
            # record would stand in for the service's and mislead an
            # activation waiting on it.
            write_startup_record(
                config_path.parent / "logs" / STARTUP_RECORD_NAME,
                pid=os.getpid(),
                source=source,
                file_descriptor_limit=descriptor_limit_label(),
                config=str(config_path),
            )
        runtime = HostRelayRuntime(
            adapter=adapter,
            policy=HostRelayPolicy(poll_interval_seconds=host.reconcile_ceiling_seconds),
        )
        try:
            if args.once:
                return await runtime.run_once()
            await runtime.run()
        finally:
            await adapter.aclose()
            # A token refresh still in its round trip or commit is finished,
            # bounded, before the loop closes and would cancel it (W456).
            left = await drain_pending_refreshes(
                timeout_seconds=adapter.CHANNEL_TURN_CLEANUP_SECONDS
            )
            if left:
                logging.getLogger(__name__).warning(
                    "Problem Board relay stopped with token refreshes still "
                    "committing count=%d",
                    left,
                )
        return {"stopped": True}

    config = RelayConfig.load(config_path)
    field = SharedFieldStore(config.field_root)
    paths = (
        StatePaths(config.connection_hub_state_root)
        if config.connection_hub_state_root is not None
        else StatePaths.default()
    )
    services = build_caller_services(paths=paths)
    profile = services.profiles.require(config.connection_hub_profile)
    governed_endpoint_identity(str(getattr(profile, "endpoint", "") or ""))
    async with connect_profile_tools(
        profile_name=config.connection_hub_profile,
        profiles=services.profiles,
        credentials=services.credentials,
        oauth_sessions=services.oauth_profile_sessions,
    ) as (remote, _client):
        adapter = ProblemBoardHostRelayAdapter(
            config=config,
            field=field,
            client=ProblemBoardMcpClient(remote),
        )
        runtime = HostRelayRuntime(
            adapter=adapter,
            policy=HostRelayPolicy(
                poll_interval_seconds=config.reconcile_ceiling_seconds,
            ),
        )
        if args.once:
            return await runtime.run_once()
        await runtime.run()
    return {"stopped": True}


def _render_command(args: argparse.Namespace) -> int:
    """`pb render`: the shipped reader for saved pb output.

    Exit 0 for an ok envelope, 1 for an error envelope, 2 for text that is not
    an envelope. Every case prints something, so a reader that produced nothing
    cannot be mistaken for an empty result.
    """
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    else:
        text = sys.stdin.read()
    flags: list[str] = []
    if args.runtime_kind:
        flags.extend(["--runtime-kind", args.runtime_kind])
    if args.runtime_session_id:
        flags.extend(["--runtime-session-id", args.runtime_session_id])
    rendered, code = render_text(text, worker_flags=flags)
    print(rendered, end="")
    return code


def _limit_state_command(args: argparse.Namespace, *, stdin: Any = None) -> int:
    """Record the runtime's own limit state and print one status line (W26).

    Claude Code shows this command's stdout as the status line, so the output
    is one short line and never an envelope, and a failure to record never
    breaks the status line: it is said on stderr and the exit code stays 0.
    """

    raw = ""
    try:
        source = sys.stdin if stdin is None else stdin
        raw = source.read() if str(args.payload_file or "-") == "-" else Path(args.payload_file).read_text(encoding="utf-8")
        payload = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError) as exc:
        print(f"limit state not recorded: payload unreadable ({exc})", file=sys.stderr)
        print("usage unknown")
        return 0
    observed_at = utc_now()
    if args.source == "stop-failure":
        state = limit_state_from_claude_stop_failure(payload, observed_at=observed_at)
    else:
        state = limit_state_from_claude_statusline(payload, observed_at=observed_at)
    try:
        identity = _limit_state_identity(args, payload)
        if identity is not None:
            config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
            field = SharedFieldStore(config.field_root)
            try:
                field.read_worker(identity.worker_name)
            except DomainError as exc:
                if exc.code != "field_record_not_found":
                    raise
                # The settings are user-level, so every Claude Code session on
                # the host runs this. A session that is not a worker gets its
                # status line and nothing is recorded or said.
                identity = None
            if identity is not None:
                # W763: a session bound to a profile names that profile's
                # verified account, and nothing else names one.
                channel = config.worker(identity)
                state = dict(
                    qualify_profile_limit_state(
                        state,
                        channel.claude_profile if channel is not None else {},
                    )
                    or state
                )
                field.record_runtime_limit_state(identity.worker_name, state)
                # W327: the same status line names the model and its effort.
                model = (
                    runtime_model_from_claude_statusline(payload, observed_at=observed_at)
                    if args.source != "stop-failure"
                    else None
                )
                if model:
                    field.record_runtime_model(identity.worker_name, model)
    except DomainError as exc:
        print(f"limit state not recorded: {exc.code}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - the status line must never break on this
        print(f"limit state not recorded: {exc}", file=sys.stderr)
    print(limit_state_line(state))
    return 0


def _stop_guard_command(args: argparse.Namespace, *, stdin: Any = None) -> int:
    """Claude Code's Stop hook: block a worker's stop once when its watch is not running (W182).

    The settings are user-level, so every Claude Code session on the host runs
    this. Anything that is not an attending worker's session, and any failure
    here, lets the stop through: the exit code is always 0, and only a block
    prints anything on stdout.
    """

    try:
        source = sys.stdin if stdin is None else stdin
        raw = source.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, Mapping) or payload.get("stop_hook_active"):
            return 0
        session = str(payload.get("session_id") or "").strip()
        if not session:
            return 0
        identity = WorkerSessionIdentity.create("claude-code", session)
        config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
        decision = stop_guard_decision(
            payload, field=SharedFieldStore(config.field_root), worker_name=identity.worker_name
        )
    except Exception as exc:  # noqa: BLE001 - a guard must never trap the session it guards
        print(f"stop guard let the stop through: {exc}", file=sys.stderr)
        return 0
    if decision is not None:
        print(json.dumps(decision, ensure_ascii=True))
    return 0


def _require_claude_profile_for_new_session() -> None:
    preview = capture_claude_profile()
    if preview.get("config_dir"):
        return
    expected = preview.get("expected_config_dir") or "$HOME/.claude-accounts/<your Claude account email>"
    raise DomainError(
        "work_claude_profile_required",
        "A Claude agent runs in its own account folder. Quit this session and start it with "
        f'env CLAUDE_CONFIG_DIR="{expected}" claude (the start line on the board\'s Set up on a machine dialog); '
        "the first start in a new folder asks for that account's login once.",
        status=409,
        details={"reason": preview.get("reason", ""), "expected_config_dir": preview.get("expected_config_dir", "")},
    )


def _limit_state_identity(
    args: argparse.Namespace, payload: Mapping[str, Any]
) -> WorkerSessionIdentity | None:
    """Which session the limit state belongs to.

    The settings line runs a bare ``pb worker limit-state``, so the identity
    comes from the JSON Claude Code passes (``session_id``, runtime
    ``claude-code``) unless the flags name one. No session id anywhere is not
    an error: the status line still prints, nothing is recorded.
    """

    kind = str(getattr(args, "runtime_kind", "") or "").strip()
    session = str(getattr(args, "runtime_session_id", "") or "").strip()
    if kind or session:
        return _identity(args)
    payload_session = str(payload.get("session_id") or "").strip() if isinstance(payload, Mapping) else ""
    if not payload_session:
        return None
    return WorkerSessionIdentity.create("claude-code", payload_session)


def _channel_profile(args: argparse.Namespace) -> str:
    """This session's worker channel profile, or empty when no channel is known.

    Read only to name the fix in a refusal, so any failure here is nothing: the
    refusal still prints, with a placeholder where the profile would be.
    """

    try:
        identity = _identity(args)
        config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
        channel = config.worker(identity)
    except Exception:  # noqa: BLE001 - a missing channel never hides the refusal
        return ""
    return str(getattr(channel, "profile", "") or "")


def _select_kdcube_profile(args: argparse.Namespace) -> None:
    """Turn ``--profile <name>`` into that profile's config before any command runs (W909).

    Every host command reads ``args.config``; an explicit ``--config`` wins. The
    env ``PB_PROFILE`` is read where the config is resolved, below the env path.
    """

    profile = str(getattr(args, "kdcube_profile", "") or "").strip()
    if profile and not getattr(args, "config", None):
        args.config = str(profile_config_path(profile))
        args.kdcube_profile_selected_by = "profile_flag"


def _kdcube_profile_view(args: Any) -> dict[str, Any]:
    """Which KDCube profile this command used, and what chose it (W909)."""

    try:
        path, selected_by = host_config_selection(getattr(args, "config", None))
    except DomainError as exc:
        return {"state": "unresolved", "code": exc.code, "known": known_profiles()}
    selected_by = str(getattr(args, "kdcube_profile_selected_by", "") or selected_by)
    try:
        name = HostRelayConfig.load(path).target_id
    except (DomainError, OSError, ValueError):
        name = ""
    return {"name": name, "selected_by": selected_by, "config": str(path), "known": known_profiles()}


def _parse_run_utility_args(parser: argparse.ArgumentParser, argv: list[str]) -> Any:
    args, unknown = parser.parse_known_args(argv)
    known = ", ".join(_RUN_UTILITY_OPTIONS)
    if unknown:
        parser.error(f"unknown run-utility argument {unknown[0]!r}. Runner options: {known}.")

    remainder = args.command_args
    start = len(argv) - len(remainder)
    if not remainder or argv[start - 1] == "--":
        return args
    if "--" in remainder:
        separator = remainder.index("--")
    elif remainder[0].startswith("-"):
        separator = len(remainder)
    else:
        # Keep the existing delimiter-free form when it starts with the tool.
        return args

    index = 0
    while index < separator:
        option, equals, _ = remainder[index].partition("=")
        if option not in _RUN_UTILITY_OPTIONS:
            parser.error(f"unknown run-utility argument {option!r}. Runner options: {known}.")
        if not equals:
            index += 1
            if index >= separator or remainder[index].startswith("-"):
                parser.error(f"{option} expects a value.")
        index += 1
    # Reuse the runner parser's single-value check for options on both sides.
    return parser.parse_args([*argv[:start - 1], *remainder[:separator], args.utility_id, *remainder[separator:]])


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        separator = raw_argv.index("--") if "--" in raw_argv else len(raw_argv)
        cleaned_argv, output_format = select_format(raw_argv[:separator], os.environ)
        run_utility = cleaned_argv[:2] == ["worker", "run-utility"]
        if run_utility:
            cleaned_argv.extend(raw_argv[separator:])
        elif separator < len(raw_argv):
            cleaned_argv, output_format = select_format(raw_argv, os.environ)
    except ValueError as exc:
        print(
            json.dumps({"ok": False, "error": {"code": "problem_board_format_invalid", "message": str(exc)}}, sort_keys=True),
            file=sys.stderr,
        )
        return 1
    parser = build_parser()
    args = _parse_run_utility_args(parser, cleaned_argv) if run_utility else parser.parse_args(cleaned_argv)
    if args.command == "connect":
        # A person or agent pastes the board's line, often on a machine with nothing set up yet: plain progress lines,
        # one sentence on a refusal, and no profile to select before the line itself names the board.
        from .connect import connect_command

        return connect_command(args.endpoint, args.join_id, no_service=args.no_service)
    if args.command == "machine" and getattr(args, "machine_command", "") == "account-check":
        from .machine_agents import account_check

        ok, sentence = account_check(args.kind, args.email)
        if not ok:
            print(sentence, file=sys.stderr)
        return 0 if ok else 1
    if args.command == "keyring":
        # W1236 (review): the person reads one sentence after typing the password, never an envelope; JSON only when
        # asked for by name. A refusal is its sentence on stderr and a non-zero exit.
        asked = any(a == "--format" or a.startswith("--format=") for a in raw_argv) or bool(os.environ.get("PB_FORMAT"))
        try:
            result = _keyring_command(args)
        except DomainError as exc:
            print(json.dumps({"ok": False, "error": exc.to_dict()}, sort_keys=True) if asked else str(exc), file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "result": result}, sort_keys=True) if asked else str(result.get("message") or ""))
        return 0
    if args.command in ("machines", "machine"):
        # W1174: plain sentences for the person, like connect; the machine's own Card makes the calls.
        from .machine import machines_command

        # The person reads names; the stored references only when JSON was asked for by name (--format or PB_FORMAT).
        asked = any(a == "--format" or a.startswith("--format=") for a in raw_argv) or bool(os.environ.get("PB_FORMAT"))
        return machines_command(args.config, attach=str(getattr(args, "attach", "") or ""),
                                as_json=asked and output_format == "json")
    try:
        _select_kdcube_profile(args)
    except DomainError as exc:
        envelope = {"ok": False, "error": exc.to_dict()}
        if output_format == FORMAT_BRIEF:
            print(render_envelope(envelope, worker_flags=worker_flags_from_argv(cleaned_argv)), end="")
        else:
            print(json.dumps(envelope, sort_keys=True), file=sys.stderr)
        return 1
    if args.command == "render":
        return _render_command(args)
    if args.command == "worker" and getattr(args, "worker_command", "") == "limit-state":
        # One plain line, because Claude Code shows it as the status line.
        return _limit_state_command(args)
    if args.command == "worker" and getattr(args, "worker_command", "") == "git-credential":
        # git reads the answer as key=value lines; never an envelope.
        return _git_credential_command(args)
    if args.command == "worker" and getattr(args, "worker_command", "") == "push":
        # git's own output and exit code are the command's.
        return _push_command(args)
    if args.command == "worker" and getattr(args, "worker_command", "") == "run-utility":
        # The utility's own output (masked) and exit code are the command's.
        return _run_utility_command(args)
    if args.command == "do":
        # W1250: the command's own output (masked) and exit code are pb do's.
        return _do_command(args)
    if args.command == "worker" and getattr(args, "worker_command", "") == "gh":
        # gh's own output and exit code are the command's.
        return _gh_command(args)
    if args.command == "worker" and getattr(args, "worker_command", "") == "stop-guard":
        # Claude Code reads the hook's decision as JSON on stdout.
        return _stop_guard_command(args)
    worker_flags = worker_flags_from_argv(cleaned_argv)
    try:
        # Inline prose is one line or a file, before any command runs, so the
        # sender learns at the moment of typing and not from a reader.
        guard_inline_prose(args)
        if args.command == "relay":
            result = asyncio.run(_relay(args))
        elif args.command == "setup":
            # The tenant and project come from the endpoint (W304 finding 18),
            # and before anything is written it must answer as the board (W304).
            from .endpoint_check import setup_scope

            args.tenant, args.platform_project = setup_scope(
                args.endpoint, tenant=args.tenant, platform_project=args.platform_project
            )
            endpoint_check = _setup_endpoint_check(args)
            result = {**_setup(args), "endpoint_check": endpoint_check}
        elif args.command == "status":
            result = _status_command(args)
        elif args.command == "host":
            result = _host_command(args)
        elif args.command == "worker":
            result = _worker_command(args)
        elif args.command == "coordinate":
            result = _coordinate_command(args)
        elif args.command == "plan":
            result = _plan_command(args)
        elif args.command == "references":
            result = _references_command(args)
        elif args.command == "procedure":
            result = _procedure_command(args)
        elif args.command == "keyring":
            result = _keyring_command(args)
        elif args.command == "relay-service":
            result = _relay_service_command(args)
        elif args.command == "relay-profile":
            result = _relay_profile_command(args)
        elif args.command == "source":
            result = _source_command(args)
        else:
            result = execute(args)
    except (DomainError, ValueError, OSError) as exc:
        payload = exc.to_dict() if isinstance(exc, DomainError) else {
            "code": "problem_board_command_failed",
            "message": str(exc),
        }
        # A Card refusal names the operation, its permission group and the
        # replace-card command with this session's profile (W262): the reader
        # of this output is the one who has to act on it.
        payload = with_actionable_refusal(payload, profile=_channel_profile(args))
        envelope = {"ok": False, "error": payload}
        if output_format == FORMAT_BRIEF:
            # Brief mode puts the error on stdout: a reader of stdout must see it.
            print(render_envelope(envelope, worker_flags=worker_flags), end="")
        else:
            print(json.dumps(envelope, sort_keys=True), file=sys.stderr)
        return 1
    envelope = {"ok": True, "result": result}
    if output_format == FORMAT_BRIEF:
        print(render_envelope(envelope, worker_flags=worker_flags), end="")
    else:
        print(json.dumps(envelope, ensure_ascii=True, indent=2, sort_keys=True))
    if (
        getattr(args, "command", "") == "worker"
        and getattr(args, "worker_command", "") == "receive"
        and isinstance(result, Mapping)
        and result.get("channel_down")
    ):
        return RECEIVE_EXIT_CHANNEL_DOWN
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["build_parser", "main"]



def _sweep_host(args: argparse.Namespace) -> tuple[Path | None, Any]:
    """This agent's workspace and the host config.

    The workspace is the one ``listen``, ``context`` and ``workspace-report``
    name (agent_workspace): a recorded folder outside the host's agent
    workspace root is not the workspace (W423, spark1 2026-10-01: a session
    that started in a shared folder swept 134 trees of other sessions there
    and none of its own).
    """

    try:
        config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
        identity = _identity(args)
        if config.worker(identity) is None:
            return None, config
        directory = _agent_workspace_for(config, identity)
    except Exception:  # noqa: BLE001 - no channel means nothing to sweep
        return None, None
    return (Path(directory) if directory else None), config


def _sweep_project_folders(workspace: Path, config: Any, field: Any, identity: Any) -> list[Path]:
    """The agent's project folders the sweep also inspects (W1060): each further project's, and the
    first project's once migrated."""

    worker_of = getattr(config, "worker", None)
    channel = worker_of(identity) if callable(worker_of) else None
    if channel is None:
        return []  # no channel names a project folder; the agent's own folder is still swept
    refs = set(getattr(channel, "project_profiles", {}) or {})
    try:
        worker = field.read_worker(identity.worker_name)
    except DomainError:
        worker = {}
    refs |= {str(ref) for ref in worker.get("attended_project_refs") or [] if str(ref or "").strip()}
    folders = {_project_folder(str(workspace), channel, ref) for ref in sorted(refs)}
    return sorted(Path(folder) for folder in folders if folder and Path(folder) != Path(workspace))


def _sweep_own_folder(config: Any, args: argparse.Namespace) -> str:
    """This agent's own folder under the agent workspace root, or empty.

    The folder its channel records counts when it is a real folder directly
    under the root (spark1: codex-app@spark1 is enrolled at <root>/codex-app);
    otherwise <root>/<alias or name>. Either way no other agent's channel on
    this host may record or derive the same folder: a folder two agents claim
    is nobody's proof. The stable worker name is the owner; a display alias is
    not. Another session under the same alias is another claimant until it is
    detached (state disabled).
    """

    try:
        identity = _identity(args)
        channel = config.worker(identity)
        root = str(getattr(config, "effective_agent_workspace_root", "") or "")
        if channel is None or not root:
            return ""
        base = Path(root).expanduser().resolve()
        alias = str(getattr(channel, "worker_alias", "") or "")
        candidate = ""
        recorded = str(getattr(channel, "working_directory", "") or "").strip()
        if recorded:
            folder = Path(recorded).expanduser()
            if not folder.is_symlink() and folder.is_dir() and folder.resolve().parent == base:
                candidate = str(folder)
        candidate = candidate or default_working_directory([root], alias=alias, worker_name=identity.worker_name)
        if not candidate:
            return ""
        mine = Path(candidate).expanduser().resolve()
        for other in getattr(config, "workers", ()) or ():
            if getattr(other, "worker_name", "") == identity.worker_name:
                continue
            if str(getattr(other, "state", "") or "").strip().lower() == "disabled":
                continue
            other_alias = str(getattr(other, "worker_alias", "") or "")
            claims = (
                str(getattr(other, "working_directory", "") or "").strip(),
                default_working_directory([root], alias=other_alias, worker_name=str(getattr(other, "worker_name", "") or "")),
            )
            if any(claim and Path(claim).expanduser().resolve() == mine for claim in claims):
                return ""
        return candidate
    except Exception:  # noqa: BLE001 - no proof of ownership means no removal
        return ""


def _sweep_apply_refusal(workspace: Path, config: Any, args: argparse.Namespace) -> str:
    """Why --apply may not remove anything in ``workspace``; empty when it may (W423)."""

    root = str(getattr(config, "effective_agent_workspace_root", "") or "")
    fix = "Nothing was removed; the operator sets the root with pb host configure --agent-workspace-root <path>."
    if not root:
        return f"The host has no agent workspace root, so {workspace} is not provably this agent's. {fix}"
    own = _sweep_own_folder(config, args)
    if not own:
        return f"No own folder for this agent can be named under {root}, so nothing is provably its own. {fix}"
    own_path = Path(own)
    if workspace.is_symlink() or own_path.is_symlink():
        return f"{workspace} is reached through a link, so its owner is not proved. Nothing was removed."
    try:
        same = workspace.resolve(strict=True) == own_path.resolve(strict=True)
    except OSError:
        same = False
    if not same:
        return (
            f"{workspace} is not this agent's own folder ({own}): it may be the root or another "
            "agent's folder. Nothing was removed."
        )
    return ""


def _workspace_sweep(field: Any, identity: Any, args: argparse.Namespace, *, apply: bool, only_ended: bool = False) -> dict[str, Any]:
    """W423: list, or remove, what in this agent's workspace finished its job.

    Trees and scratch runs. Never removes uncommitted, untracked, ignored
    (outside regenerable folders), unpushed, pinned, linked, unpublished or
    protected content; each is named with its reason. A dry run records what it
    found removable, and --apply removes only what that dry run listed and is
    still unchanged, then records the next dry run. The installed pb client
    itself is protected.

    ``only_ended`` is the automatic triggers' sweep (session start, idle): it
    leaves the scratch runs and loose entries out of the result, because the
    trigger reports only what it would remove, and building the run detail it
    then discarded cost a full read of every run (2026-10-03: 79 s, 623 MB on
    one idle). The runs are still judged for the plan. Scratch sizes are
    measured only on an explicit sweep with --measure.
    """

    report_runs = not only_ended

    from . import scratch, sweep_plan, workspace_sweep

    workspace, config = _sweep_host(args)
    if workspace is None or not workspace.is_dir():
        return {"worker": identity.worker_name, "workspace": str(workspace or ""), "state": "no_workspace"}
    registrations = field.workspaces(identity.worker_name)
    protected = [Path(__file__).resolve().parents[1]]
    protected += [Path(item) for item in getattr(config, "workspace_sweep_protected", ()) or ()]
    pins = sweep_plan.read_pins(workspace)
    generated = sweep_plan.read_generated(workspace)
    consumers = _sweep_item_consumers(field, identity, args)
    trees = workspace_sweep.inspect_workspace(
        workspace, registrations, protected=protected, measure=not only_ended, pins=pins,
        project_folders=_sweep_project_folders(workspace, config, field, identity),
        generated=generated, consumers=consumers, only_ended=only_ended,
    )
    # W547: the published counts come from the whole inventory, before an
    # automatic sweep narrows the trees to ended jobs.
    inventory = trees
    if only_ended:
        trees = [tree for tree in trees if tree.ended or tree.kind == "clone"]
    verify = scratch.publication_verifier(workspace, read_notes=_sweep_item_notes(field, identity, args))
    clones = [tree.path.name for tree in trees if tree.kind == "clone"]
    result: dict[str, Any] = {"worker": identity.worker_name, "workspace": str(workspace)}
    # W423: removal needs a workspace whose ownership is proved: exactly this
    # agent's own folder, <root>/<alias or name>, reached without a link.
    # Being inside the root is not enough: the root itself, another agent's
    # folder or an in-root link to one would pass a containment check. A dry
    # run in such a folder reports, and writes no plan there either.
    refusal = _sweep_apply_refusal(workspace, config, args)
    if apply:
        if refusal:
            return {
                "worker": identity.worker_name,
                "workspace": str(workspace),
                "state": "apply_refused",
                "reason": refusal,
                **workspace_sweep.sweep_report(trees),
            }
        planned = sweep_plan.read_plan(workspace)
        result.update(workspace_sweep.apply_sweep(
            trees,
            forget=lambda path: field.forget_workspace_path(identity.worker_name, str(path)),
            planned=planned["trees"],
        ))
        result["scratch"] = scratch.apply_runs(
            workspace, worker_name=identity.worker_name, planned=planned["runs"], verify=verify,
            consumers=consumers, protected=protected,
        )
        trees = workspace_sweep.inspect_workspace(workspace, field.workspaces(identity.worker_name),
                                                  protected=protected, measure=False, pins=pins,
                                                  generated=generated, consumers=consumers)
        inventory = trees
    else:
        result.update(workspace_sweep.sweep_report(trees))
    runs = scratch.inspect_runs(workspace, worker_name=identity.worker_name, verify=verify,
                                consumers=consumers, protected=protected,
                                measure=report_runs and bool(getattr(args, "measure", False)))
    if not apply and report_runs:
        result["scratch_runs"] = [run.to_mapping() for run in runs]
        result["loose"] = scratch.loose_entries(workspace, known=clones)
    if refusal:
        result["apply_refused"] = refusal
        return result
    # The next --apply removes only what this dry run lists, unchanged.
    sweep_plan.write_plan(
        workspace,
        trees={str(tree.path): tree.fingerprint for tree in trees if tree.removable},
        runs={str(run.path): run.fingerprint for run in runs if run.removable},
    )
    sweep_plan.write_summary(workspace, sweep_plan.sweep_counts(inventory, runs))
    return result


def _workspace_pin(args: argparse.Namespace) -> dict[str, Any]:
    """Record or clear a consumer of one tree, or declare one of its ignored paths regenerable (W423)."""

    from . import sweep_plan

    workspace, _config = _sweep_host(args)
    if workspace is None or not workspace.is_dir():
        raise ValueError("this agent has no workspace on this host")
    if not str(getattr(args, "path", "") or "").strip():
        raise ValueError("--pin, --unpin and --generated need --path <tree>")
    result: dict[str, Any] = {"workspace": str(workspace), "path": str(Path(args.path).expanduser().resolve())}
    if getattr(args, "generated", ""):
        result["generated"] = sweep_plan.declare_generated(
            workspace, args.path, args.generated, getattr(args, "workspace_generated_by", "")
        )
    if args.pin or args.unpin:
        result["pins"] = sweep_plan.set_pin(workspace, args.path, str(args.pin or args.unpin), pinned=bool(args.pin))
    return result


_TERMINAL_ITEM_STATUSES = frozenset({"done", "cancelled"})


def _sweep_item_consumers(field: Any, identity: Any, args: argparse.Namespace) -> Callable[[str], list[str] | None]:
    """For an item key: [] when the item is Done or Cancelled, what still needs it otherwise, None when unknown.

    Reads the item from the board in the attended project, once per sweep. Any
    failure (offline, no project, unreadable answer) is None, which keeps the
    trees and runs that serve the item.
    """

    cache: dict[str, list[str] | None] = {}
    try:
        project_ref = _attended_project_ref(field, identity.worker_name)
    except Exception:  # noqa: BLE001 - no project means no proof
        project_ref = ""

    def consumers(item: str) -> list[str] | None:
        key = str(item or "").strip()
        if not key:
            return None
        if key not in cache:
            try:
                request = argparse.Namespace(
                    action="project.plan.item",
                    object_ref=project_ref,
                    payload_json=json.dumps({"item_key": key}),
                    payload_file="",
                    runtime_kind=getattr(args, "runtime_kind", ""),
                    runtime_session_id=getattr(args, "runtime_session_id", ""),
                    config=getattr(args, "config", None),
                )
                answer = _coordinate_command(request).get("object") if project_ref else None
                status = str((answer or {}).get("status") or "").strip().lower() if isinstance(answer, Mapping) else ""
                if not status:
                    cache[key] = None
                elif status in _TERMINAL_ITEM_STATUSES:
                    cache[key] = []
                else:
                    cache[key] = [f"item {key} is {status}"]
            except Exception:  # noqa: BLE001 - unknown keeps the data
                cache[key] = None
        return cache[key]

    return consumers


_SWEEP_NOTE_PAGES = 50
_SWEEP_NOTE_PAGE_LIMIT = 100  # plan.notes.list accepts 1..100 per page


def _sweep_item_notes(field: Any, identity: Any, args: argparse.Namespace) -> Callable[[str], list[dict[str, Any]] | None]:
    """For an item key: every note on that item, read from the board once per sweep; None when unknown.

    A scratch run published as an applied item note (``work:note:...``) is
    verified against these notes (W423): the note must be on the run's own item.
    Every page is read; an offline relay, no attended project, an unreadable
    answer, or more pages than the bound is None, which keeps the run.
    """

    cache: dict[str, list[dict[str, Any]] | None] = {}
    try:
        project_ref = _attended_project_ref(field, identity.worker_name)
    except Exception:  # noqa: BLE001 - no project means no proof
        project_ref = ""

    def read_notes(item: str) -> list[dict[str, Any]] | None:
        key = str(item or "").strip()
        if not key or not project_ref:
            return None
        if key not in cache:
            notes: list[dict[str, Any]] | None = []
            cursor = ""
            try:
                for _page in range(_SWEEP_NOTE_PAGES):
                    payload: dict[str, Any] = {"item_key": key, "limit": _SWEEP_NOTE_PAGE_LIMIT}
                    if cursor:
                        payload["cursor"] = cursor
                    request = argparse.Namespace(
                        action="plan.notes.list",
                        object_ref=project_ref,
                        payload_json=json.dumps(payload),
                        payload_file="",
                        runtime_kind=getattr(args, "runtime_kind", ""),
                        runtime_session_id=getattr(args, "runtime_session_id", ""),
                        config=getattr(args, "config", None),
                    )
                    answer = _coordinate_command(request).get("object")
                    if not isinstance(answer, Mapping) or not isinstance(answer.get("items"), list):
                        notes = None
                        break
                    notes.extend(entry for entry in answer["items"] if isinstance(entry, Mapping))
                    cursor = str(answer.get("next_cursor") or "")
                    if not cursor:
                        break
                else:
                    notes = None  # more pages than the bound: not proved
            except Exception:  # noqa: BLE001 - unknown keeps the data
                notes = None
            cache[key] = notes
        return cache[key]

    return read_notes


def _worker_scratch(identity: Any, args: argparse.Namespace) -> dict[str, Any]:
    """W423: managed scratch runs in this agent's own workspace."""

    from . import scratch

    workspace, config = _sweep_host(args)
    if workspace is None or not workspace.is_dir():
        raise ValueError("this agent has no workspace on this host")
    if args.new:
        return scratch.new_run(workspace, item=args.item, purpose=args.purpose,
                               worker_name=identity.worker_name, session=str(getattr(identity, "runtime_session_id", "") or ""))
    if args.record:
        return scratch.record(workspace, args.run, worker_name=identity.worker_name, file=args.file,
                              published=args.published, generated_by=args.generated_by,
                              consumer=args.consumer, consumer_done=args.consumer_done)
    if args.close:
        return scratch.close(workspace, args.run, worker_name=identity.worker_name,
                             reason=args.reason, findings=args.findings)
    protected = [Path(item) for item in getattr(config, "workspace_sweep_protected", ()) or ()]
    runs = scratch.inspect_runs(workspace, worker_name=identity.worker_name, protected=protected)
    listed: dict[str, Any] = {
        "workspace": str(workspace),
        "runs": [run.to_mapping() for run in runs],
        "loose": scratch.loose_entries(workspace),
    }
    # W992: --item and --run narrow the read; without them the JSON is unchanged.
    item = str(getattr(args, "item", "") or "").strip()
    run_arg = str(getattr(args, "run", "") or "").strip()
    if item or run_arg:
        run_path = str(scratch.run_folder(workspace, run_arg)) if run_arg else ""
        listed["runs"] = [
            row for row in listed["runs"]
            if (not item or str(row.get("item") or "").strip().lower() == item.lower())
            and (not run_path or str(Path(str(row.get("path") or "")).resolve()) == run_path)
        ]
        listed["loose"] = []
        listed["filter"] = {key: value for key, value in (("item", item), ("run", run_path)) if value}
    if getattr(args, "detail", False):
        listed["detail"] = True
    return listed


def _backup_delegate_check(args: Any, identity: Any, item_key: str) -> None:
    """A runtime window's delegate may take and record its backup when the board shows the window's item
    assigned to this worker and Working. The answer is the board's, read now, never a local copy: local assignment
    copies are not updated on reassignment."""

    log = logging.getLogger(__name__)
    result = _reference_mapping_request(args, action="project.plan.item", object_ref=args.project_ref,
                                        payload={"item_key": item_key})
    item = result.get("object")
    item = item.get("item") if isinstance(item, Mapping) and isinstance(item.get("item"), Mapping) else item
    if not isinstance(item, Mapping):
        log.warning("backup delegate refused code=backup_delegate_item_unreadable worker=%s project=%s item=%s",
                    identity.worker_name, args.project_ref, item_key)
        raise DomainError("backup_delegate_item_unreadable",
                          f"The board returned no item for {item_key}, so it can't show who runs this window.",
                          status=502, details={"item": item_key})
    assignee = str(item.get("assignee") or "")
    status = str(item.get("status") or "")
    if assignee.lower() != identity.worker_name.lower():
        log.warning("backup delegate refused code=backup_delegate_item_not_assigned worker=%s project=%s item=%s assignee=%s",
                    identity.worker_name, args.project_ref, item_key, assignee or "-")
        raise DomainError("backup_delegate_item_not_assigned",
                          f"{item_key} isn't assigned to you, so you aren't this window's delegate. "
                          "Ask the coordinator to assign it to you.",
                          status=403, details={"item": item_key, "assignee": assignee})
    if status != "working":
        log.warning("backup delegate refused code=backup_delegate_item_not_working worker=%s project=%s item=%s status=%s",
                    identity.worker_name, args.project_ref, item_key, status or "-")
        raise DomainError("backup_delegate_item_not_working",
                          f"{item_key} is {status or 'without a status'}, not Working: report working on its assignment first.",
                          status=409, details={"item": item_key, "status": status})
    log.info("backup delegate allowed worker=%s project=%s item=%s", identity.worker_name, args.project_ref, item_key)


def _worker_backup(field: Any, identity: Any, args: argparse.Namespace) -> dict[str, Any]:
    """W423: runtime-window backups in the host's managed folder, the coordinator's manifest.

    Listing is open to any agent on the host; naming, recording and pruning
    are the coordinator's, because the coordinator runs the window.
    """

    from . import backups

    parsed = parse_ref(args.project_ref)
    if parsed.kind != "project":
        raise ValueError("--project-ref must name a project (work:project:...)")
    config = HostRelayConfig.load(resolve_host_config_path(getattr(args, "config", None)))
    writes = bool(args.new or str(args.record or "").strip() or args.prune)
    if writes:
        coordinator = field.read_project_coordinator(parsed.object_id)
        holders = {str((coordinator.get("holder") or {}).get("worker_name") or "").lower()}
        holders |= {
            str(member.get("worker_name") or "").lower()
            for member in field.read_project_team(parsed.object_id)
            if str(member.get("role") or "") == "coordinator"
        }
        for_item = str(getattr(args, "for_item", "") or "").strip()
        if identity.worker_name.lower() in holders - {""}:
            pass
        elif for_item and not args.prune:
            # The coordinator's delegate for a runtime window, proven by the board's assignment of the window's item,
            # which only the coordinator gives. Python carries this until the Go client reads the board.
            _backup_delegate_check(args, identity, for_item)
        else:
            raise DomainError(
                "backup_manifest_coordinator_owned",
                "The backup folder and its manifest are the coordinator's: the coordinator takes, "
                "records and prunes runtime-window backups. Listing is open (omit --new, --record and --prune).",
                status=403,
                details={"coordinator": sorted(holders - {""})},
            )
    directory = backups.backup_directory(config.backup_root, parsed.object_id, create=bool(args.new))
    if args.new:
        path = backups.new_backup_path(directory, args.backup_format)
        return {"directory": str(directory), "format": args.backup_format, "write_to": str(path),
                "next": f"pb worker backup --project-ref {args.project_ref} --record {path} --dump-format {args.backup_format} --label <window and head>"}
    if str(args.record or "").strip():
        entry = backups.record_backup(
            directory,
            args.record,
            args.backup_format,
            label=args.label,
            recorded_by=identity.worker_name,
            pg_restore=backups.pg_restore_command(args.pg_restore),
            for_item=str(getattr(args, "for_item", "") or "").strip(),
        )
        return {"directory": str(directory), "recorded": entry}
    if args.prune:
        return backups.prune_backups(
            directory, all_clear=args.all_clear, pruned_by=identity.worker_name, apply=bool(args.apply)
        )
    return backups.backup_report(directory)


def _automatic_sweep(field: Any, identity: Any, args: argparse.Namespace, trigger: str) -> dict[str, Any]:
    """The sweep that runs without agent memory (W423): never fails the command it follows."""

    try:
        _workspace, config = _sweep_host(args)
        # W423, W753: the automatic triggers apply only once the operator turns
        # auto-apply on for the host (a host setting); until then they report.
        # An agent's own `--sweep --apply` needs no operator decision.
        auto_apply = bool(getattr(config, "workspace_sweep_auto_apply", False))
        result = _workspace_sweep(field, identity, args, apply=auto_apply, only_ended=True)
    except Exception as exc:  # noqa: BLE001 - housekeeping must not break the real command
        return {"trigger": trigger, "state": "failed", "reason": f"{type(exc).__name__}: {exc}"[:300]}
    if result.get("state") in {"apply_refused", "no_workspace"} or result.get("apply_refused"):
        # W423: a refusal is reported as one, never as an empty successful sweep,
        # and a dry run in a folder this agent does not own is that refusal too.
        return {
            "trigger": trigger,
            "state": "apply_refused" if result.get("apply_refused") else result["state"],
            "reason": str(result.get("reason") or result.get("apply_refused") or "no workspace to sweep"),
            "would_remove": list(result.get("would_remove") or []),
        }
    if not auto_apply:
        return {
            "trigger": trigger,
            "state": "report_only",
            "would_remove": list(result.get("would_remove") or []),
            "enable": "pb host configure --workspace-sweep-auto-apply (the operator's decision for this host)",
        }
    return {
        "trigger": trigger,
        "removed": [row["path"] for row in result.get("removed") or []],
        "kept": [{"path": row["path"], "keep": row["keep"]} for row in result.get("kept") or [] if row.get("ended")],
        "failed": result.get("failed") or [],
    }
