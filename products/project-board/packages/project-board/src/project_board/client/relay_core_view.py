"""Project Core console reads served by the relay (W1068 step 2b).

The board passes one read of the Project Core console to a relay that holds the
project's Core: a ``core.view`` control with ``{"request_id", "tool", "input"}``.
The relay runs the package's ``project_viewer`` (MCP over stdio) on this machine
for that one read and hands the MCP ``tools/call`` result back unchanged with
``project.core.view.publish``, or a code and a safe reason with
``project.core.view.fail``. The board stores neither (W1054).

- **Package.** Project Core is the ``pm-center`` wheel (PM Center), installed in the
  relay's interpreter. ``pm_center.paths()`` names the programs and the
  package folder. Without it every read fails ``core_view_package_missing``.
- **Where the Core is.** The card's knowledge location, resolved for this agent
  exactly as ``pb worker knowledge-projects`` does (``knowledge_location``). A
  ``git:`` location is read from this agent's clone; ``host:`` from the folder
  on this host. The location is the project root: the folder holding ``data/``.
- **Freshness.** Project Core 0.2.1 has no Git ref selector. For a ``git:``
  location the relay fetches the remote's default branch into the agent's clone
  first, then extracts the Core folder at that commit (``git archive``) into a
  snapshot keyed by the commit, under the relay's own state, never the working
  tree; the commit is the answer's ``source_commit``. A ``host:`` folder has no
  commit and is read in place.
- **No location yet.** The package's own built-in content answers (the
  operator: "Show the package's built-in content until a project's own Core is
  adopted"): the console fixture the package ships (``fixtures/console``) when
  present, else the package's own knowledge base, marked ``demo``.
- **Reads only.** The tool must be one of :data:`CORE_VIEW_TOOLS`, checked here
  whatever the board checked; a write tool is refused and never started.
- **A warm viewer per (project, commit)** (W1136): the first read starts ``project_viewer`` and keeps it; later
  reads at the same commit reuse it as further MCP ``tools/call`` on the same session, one at a time. At most
  :data:`VIEWER_MAX_PER_HOST` stay warm on this machine (the oldest idle one is closed first); one is closed after
  :data:`VIEWER_IDLE_SECONDS` without a read, when its project's commit moves, or when it fails. A read that gets
  no answer within :data:`CORE_VIEW_TIMEOUT_SECONDS` kills its viewer; the next read starts a new one. Every
  start, reuse, close and failure is logged with its code.
- **The committed index.** The package's viewer reads the index committed at the commit and never builds one. A
  missing or stale index is refused on every call as ``core_index_missing`` or ``core_index_stale`` with the
  out-of-date files; the relay fails the read with that code and names the files, and never retries it as a
  timeout.
- **Logs** name the code, step, project, tool, request and commit, never an
  answer, an input or a local path; a failure reason never carries a path.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import fcntl
import hashlib
import importlib
import io
import json
import logging
import os
import re
import shutil
import signal
import stat
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

import yaml

from ..contract.errors import DomainError
from .knowledge_location import PACKAGE_DATA, knowledge_context

LOGGER = logging.getLogger("project_board.relay.core_view")

CORE_VIEW_KIND = "core.view"
CORE_VIEW_CAPABILITY = "core-view"
PUBLISH_ACTION = "project.core.view.publish"
FAIL_ACTION = "project.core.view.fail"
# W1136: a cold viewer at one commit took about 20 s on a live board (the viewer built its index at start); the
# answer itself takes milliseconds. 90 s covers a start plus its first read; a warm viewer answers far inside it.
CORE_VIEW_TIMEOUT_SECONDS = 90
VIEWER_IDLE_SECONDS = 600
VIEWER_MAX_PER_HOST = 4
VIEWER_SWEEP_SECONDS = 60
CORE_INDEX_CODES = frozenset({"core_index_stale", "core_index_missing"})
INDEX_FILES_NAMED = 10
GIT_TIMEOUT_SECONDS = 60
# The board refuses an answer above 1 MiB; one above that is not sent.
CORE_VIEW_MAX_ANSWER_BYTES = 1_048_576
# One MCP line can carry an inline artifact (512 KiB) twice, as structuredContent and its JSON text.
MCP_LINE_LIMIT = 4 * 1024 * 1024
MCP_PROTOCOL_VERSION = "2025-06-18"
REASON_MAX = 500
# A snapshot of an older commit is removed once no read can still be using it.
SNAPSHOT_KEEP_SECONDS = 600
# W1082 track B: the agents' context view. The current view is never removed; one it replaced stays a day, so a
# skill or page a running session loaded from it stays readable.
CONTEXT_KEEP_SECONDS = 24 * 3600
# Only what the agents' context reads, relative to the Core folder; each is archived only when present at the commit.
CONTEXT_PATHS = (PurePosixPath("data/project.yaml"), PurePosixPath("data/wiki/project"), PurePosixPath("data/skills"))

# The viewer's read tools (the package's service README, "Tool calls"). Never experiment_create or another write,
# never viewer_ui (the board renders the pinned wheel's renderer), never project selection.
OP_TOOLS = frozenset({"test_read", "test_history", "experiments_list", "experiment_view", "run_view", "artifact_read"})
EMPTY_TOOLS = frozenset({"viewer_version", "viewer_bootstrap"})
NATIVE_TOOLS = frozenset({
    "knowledge_snapshot", "knowledge_browse", "knowledge_search", "knowledge_read", "knowledge_neighbours",
    "viewer_artifact_chunk",
})
# Journals in PM Center (operator, 5 Dec 2026: "simply do this directly in the knowledge base tree"): the viewer's
# journal reads, a page of entries and one entry. Their arguments go through unchanged, as a native tool's do.
JOURNAL_TOOLS = frozenset({"journal_search", "journal_read"})
CORE_VIEW_TOOLS = OP_TOOLS | EMPTY_TOOLS | NATIVE_TOOLS | JOURNAL_TOOLS

_REQUEST_ID = re.compile(r"^cv_[0-9a-f]{8,64}$")
_PROJECT_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
# A repository label as the card names it (the clone's alias): the viewer's ``repositories`` key.
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Environment the viewer never needs: credentials stay with the relay.
_SECRET_ENV = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|_KEY)$|^(GIT_|GH_|GITHUB_|PB_PROJECT_FILE_)", re.I)
_ASKPASS = (
    "#!/bin/sh\n"
    "# W1068: answers git's prompts from the git child's environment; holds no secret.\n"
    'case "$1" in\n'
    '  Username*) printf "%s\\n" x-access-token ;;\n'
    '  *) printf "%s\\n" "$PB_CORE_VIEW_TOKEN" ;;\n'
    "esac\n"
)
TOKEN_ENV = "PB_CORE_VIEW_TOKEN"


class CoreViewError(Exception):
    """A read that fails with a lower-case ``code``, a safe ``reason`` and the ``step`` it failed at."""

    def __init__(self, code: str, reason: str, *, step: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason[:REASON_MAX]
        self.step = step


@dataclass(frozen=True)
class CoreViewRequest:
    request_id: str
    tool: str
    input: Mapping[str, Any]


@dataclass(frozen=True)
class CoreSource:
    """What the viewer reads: the project root, the commit it was read at, and whether it is built-in content."""

    project_root: Path
    source_commit: str
    builtin: bool
    config_base: Mapping[str, Any]
    # A pinned read (Project Core 0.2.2): the viewer reads the commit's objects itself into ``snapshot_root``.
    source_pins: Mapping[str, Any] | None = None
    repositories: Mapping[str, str] | None = None
    snapshot_root: str = ""


def log_outcome(outcome: str, code: str, step: str, *, project: str, tool: str, request: str, commit: str = "",
                answer_size: int = 0, elapsed_ms: int = 0, worker: str = "", steps: Mapping[str, int] | None = None,
                age_ms: int | None = None) -> None:
    """One line per read (operator, 2 Dec 2026: every outcome is logged with its code).

    Ids, codes, sizes and timings only: never the input, the answer or a local path, at any level. ``worker`` is the
    agent whose channel served the read; ``steps`` the milliseconds of each step it ran (input, location, viewer,
    publish); ``age_ms`` how old the board's control was when this relay picked it up (the wait before ``ms``).
    """

    (LOGGER.info if outcome == "answered" else LOGGER.warning)(
        "Problem Board core view outcome=%s code=%s step=%s project=%s tool=%s request=%s commit=%s bytes=%d ms=%d "
        "worker=%s steps=%s age_ms=%s",
        outcome, code or "-", step, project or "-", tool or "-", request or "-", commit or "-",
        int(answer_size), int(elapsed_ms), worker or "-",
        ",".join(f"{name}:{int(value)}" for name, value in (steps or {}).items()) or "-",
        "-" if age_ms is None else int(age_ms),
    )


def control_age_ms(created_at: Any, *, now: datetime | None = None) -> int | None:
    """Milliseconds since the board created a control (its ``created_at``), or None when it carries none."""

    text = str(created_at or "").strip()
    if not text:
        return None
    try:
        created = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return max(0, int(((now or datetime.now(timezone.utc)) - created).total_seconds() * 1000))


def log_not_consented(exc: Exception, *, project: str, request: str) -> None:
    """Name the operation a Card was never consented for, and the recovery, when the board refuses that way.

    A console answer or failure travels on the project's Card. When that Card does not cover
    ``project.core.view.publish`` or ``project.core.view.fail``, the board can't be told through it, so the
    relay's log is where the reason shows: the operation Hub names, and the consent that extends the Card.
    Codes and operation names only, never Hub's free text.
    """

    if getattr(exc, "code", "") != "delegated_capability_not_granted":
        return
    details = getattr(exc, "details", None)
    ret = details.get("ret") if isinstance(details, Mapping) else None
    wanted = ret.get("requested_capability") if isinstance(ret, Mapping) else None
    operation = ""
    if isinstance(wanted, Mapping):
        operation = str(wanted.get("outer_operation") or wanted.get("operation") or "")
    if not re.fullmatch(r"[a-z][a-z0-9_.]{0,79}", operation):
        operation = "-"
    LOGGER.warning(
        "Problem Board core view card_not_consented operation=%s project=%s request=%s next=extend_card "
        "(extend this Card: pb worker authorize <the project's profile> --device, or for a resident "
        "pb host resident authorize --project-ref <ref> --device; never a new or replaced Card)",
        operation, project or "-", request or "-",
    )


# --- the request ---------------------------------------------------------------------------------------------------

def parse_request(payload: Mapping[str, Any]) -> CoreViewRequest:
    """The control's request id and tool; the tool is checked against the read list here, whatever the board did.

    The input is not taken from here: it comes from :func:`with_input`, whose caller owns where the input arrives
    from (the control payload today; a volatile live channel under the board's custody option B).
    """

    request_id = str(payload.get("request_id") or "")
    if not _REQUEST_ID.fullmatch(request_id):
        raise CoreViewError("core_view_request_invalid", "The console read carries no valid request id.", step="request")
    tool = str(payload.get("tool") or "")
    if tool not in CORE_VIEW_TOOLS:
        raise CoreViewError(
            "core_view_tool_refused",
            "This machine answers only the console's read tools; that tool is not one of them.",
            step="request",
        )
    return CoreViewRequest(request_id=request_id, tool=tool, input={})


INPUT_UNAVAILABLE_REASON = "The request's details did not reach this machine; open the console again."


def with_input(request: CoreViewRequest, raw: Any) -> CoreViewRequest:
    """The request with its input; ``None`` means it never arrived (a tool that takes no input needs none)."""

    if raw is None:
        if request.tool in EMPTY_TOOLS:
            return request
        raise CoreViewError("core_view_input_unavailable", INPUT_UNAVAILABLE_REASON, step="input")
    if not isinstance(raw, Mapping):
        raise CoreViewError("core_view_input_invalid", "The console read's input is not an object.", step="input")
    return CoreViewRequest(request_id=request.request_id, tool=request.tool, input=dict(raw))


# --- the volatile input (W1068, the board's custody decision B) -------------------------------------------------
#
# The coordinator, 3 Dec 2026, on the console's search input; the operator: "we only let it through. but we do not
# touch it". The board pushes the input to the serving relay's live Data Bus session (a Redis PUBLISH, never stored)
# just before the control, which carries only {request_id, tool, input_bytes}. This process holds it in memory for
# a short time, hands it to its read once, and never writes or logs it (codes, request ids and sizes only).

INPUT_EVENT_KIND = "core.view.input"
INPUT_HOOK_PREFIX = "problem-board.core-view-input:"
INPUT_MAX_BYTES = 16 * 1024
INPUT_TTL_SECONDS = 60.0
INPUT_WAIT_SECONDS = 5.0
INPUT_MAX_HELD = 256


def is_input_event(event: Any) -> bool:
    """Whether ``event`` is a ``core.view.input`` push; never raises (the hooks consume what this names)."""

    try:
        data = event.get("data") if isinstance(event.get("data"), Mapping) else event
        return str(data.get("kind") or "") == INPUT_EVENT_KIND
    except Exception:  # noqa: BLE001 - not a mapping, or a hostile one: not a console input
        return False


def input_event(event: Mapping[str, Any]) -> tuple[str, str, str, Any, int] | None:
    """(project_ref, request_id, tool, input, size) of a ``core.view.input`` push, or None for any other event.

    Raises :class:`CoreViewError` for a push of that kind that cannot be held (no request id, oversize, not an
    object); its code is logged, never its content.
    """

    data = event.get("data") if isinstance(event.get("data"), Mapping) else event
    if str(data.get("kind") or "") != INPUT_EVENT_KIND:
        return None
    refs = data.get("refs") if isinstance(data.get("refs"), Mapping) else {}
    request_id = str(refs.get("request_id") or "")
    project_ref = str(refs.get("project_ref") or "")
    if not _REQUEST_ID.fullmatch(request_id) or not project_ref.startswith("work:project:"):
        raise CoreViewError("core_view_input_invalid", "The pushed input names no valid request.", step="input")
    payload = data.get("payload") if isinstance(data.get("payload"), Mapping) else None
    if payload is None or not isinstance(payload.get("input"), Mapping):
        raise CoreViewError("core_view_input_invalid", "The pushed input is not an object.", step="input")
    try:
        size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except Exception:  # noqa: BLE001 - review of #1051: UnicodeError, RecursionError, unserializable values
        raise CoreViewError("core_view_input_invalid", "The pushed input cannot be measured.",
                            step="input") from None
    if size > INPUT_MAX_BYTES:
        raise CoreViewError("core_view_input_too_large", "The pushed input is larger than 16 KB.", step="input")
    return project_ref, request_id, str(payload.get("tool") or "")[:64], dict(payload["input"]), size


class InputStore:
    """Inputs pushed for this process's reads: held in memory only, taken once, expired after a short time.

    One store per process (module-level below), so it outlives the adapters the relay rebuilds every turn.
    """

    def __init__(self, *, ttl: float = INPUT_TTL_SECONDS, max_held: int = INPUT_MAX_HELD,
                 clock: Any = None) -> None:
        import time as _time

        self._ttl = float(ttl)
        self._max_held = int(max_held)
        self._clock = clock or _time.monotonic
        self._held: dict[tuple[str, str], tuple[float, str, Any, int]] = {}
        # Review of #1051: each held input has a timer on the running loop, so it expires on time even when no
        # later put or take arrives; take and drop cancel it.
        self._timers: dict[tuple[str, str], asyncio.TimerHandle] = {}

    def _forget(self, key: tuple[str, str]) -> Any:
        timer = self._timers.pop(key, None)
        if timer is not None:
            timer.cancel()
        return self._held.pop(key, None)

    def _expire(self) -> None:
        now = self._clock()
        for key, (until, _tool, _value, _size) in list(self._held.items()):
            if until <= now:
                self._expire_one(key, until)

    def _expire_one(self, key: tuple[str, str], until: float) -> None:
        """Expire exactly the entry held at ``until`` (a timer may fire a clock tick early; a re-put is not it)."""

        held = self._held.get(key)
        if held is None or held[0] != until:
            return
        self._forget(key)
        LOGGER.warning("Problem Board core view input outcome=expired code=core_view_input_expired "
                       "project=%s request=%s bytes=%d", key[0], key[1], held[3])

    def put(self, project_ref: str, request_id: str, tool: str, value: Any, size: int) -> None:
        self._expire()
        if len(self._held) >= self._max_held and (project_ref, request_id) not in self._held:
            oldest = min(self._held, key=lambda key: self._held[key][0])
            dropped = self._forget(oldest)
            LOGGER.warning("Problem Board core view input outcome=dropped code=core_view_input_store_full "
                           "project=%s request=%s bytes=%d", oldest[0], oldest[1], dropped[3])
        key = (project_ref, request_id)
        self._forget(key)
        until = self._clock() + self._ttl
        self._held[key] = (until, tool, value, size)
        try:
            self._timers[key] = asyncio.get_running_loop().call_later(self._ttl, self._expire_one, key, until)
        except RuntimeError:  # no running loop (a synchronous caller): the next put or take expires it
            pass
        LOGGER.info("Problem Board core view input outcome=held project=%s request=%s bytes=%d",
                    project_ref, request_id, size)

    def drop(self, project_ref: str, request_id: str) -> None:
        self._forget((project_ref, request_id))

    async def take(self, project_ref: str, request_id: str, tool: str, *,
                   wait: float | None = None, step: float = 0.05) -> Any:
        """The input for this read, once; waits briefly (``INPUT_WAIT_SECONDS``) for a push not arrived yet."""

        import time as _time

        deadline = _time.monotonic() + max(0.0, float(INPUT_WAIT_SECONDS if wait is None else wait))
        while True:
            self._expire()
            held = self._forget((project_ref, request_id))
            if held is not None:
                _until, held_tool, value, size = held
                if held_tool != tool:
                    LOGGER.warning("Problem Board core view input outcome=refused code=core_view_input_unavailable "
                                   "reason=tool_mismatch project=%s request=%s bytes=%d", project_ref, request_id,
                                   size)
                    raise CoreViewError("core_view_input_unavailable", INPUT_UNAVAILABLE_REASON, step="input")
                LOGGER.info("Problem Board core view input outcome=taken project=%s request=%s bytes=%d",
                            project_ref, request_id, size)
                return value
            if _time.monotonic() >= deadline:
                LOGGER.warning("Problem Board core view input outcome=missing code=core_view_input_unavailable "
                               "project=%s request=%s", project_ref, request_id)
                raise CoreViewError("core_view_input_unavailable", INPUT_UNAVAILABLE_REASON, step="input")
            await asyncio.sleep(step)


INPUT_STORE = InputStore()

# Review of #1051 (codex-app, 02:39Z): set on every Card's Data Bus client before it connects, so a console input
# pushed before its project's adapter registers (startup, reconnect, a scoped client not ready) is consumed and
# dropped, never left in the generic event queue. A read whose input was dropped fails core_view_input_unavailable.
INPUT_GUARD_KEY = "problem-board.core-view-input-guard"


def guard_input_events(client: Any) -> None:
    """Consume every ``core.view.input`` push on ``client``; log a drop when no adapter of its project holds it."""

    def registered(key: str) -> bool:
        check = getattr(client, "has_event_hook", None)
        return bool(check(key)) if callable(check) else False

    def guard(event: Mapping[str, Any]) -> bool:
        if not is_input_event(event):
            return False
        try:
            parsed = input_event(event)
        except Exception as exc:  # noqa: BLE001 - every console input is consumed, parsable or not
            # The project's adapter logs a refusal it receives; with none registered the guard says it.
            LOGGER.warning("Problem Board core view input outcome=dropped code=%s reason=refused_unregistered",
                           getattr(exc, "code", "") or "core_view_input_invalid")
            return True
        if parsed is None:
            return False
        project_ref, request_id, _tool, _value, size = parsed
        if not registered(f"{INPUT_HOOK_PREFIX}{project_ref}"):
            LOGGER.warning("Problem Board core view input outcome=dropped code=core_view_input_unregistered "
                           "project=%s request=%s bytes=%d", project_ref, request_id, size)
        return True

    setter = getattr(client, "set_event_hook", None)
    if callable(setter):
        setter(INPUT_GUARD_KEY, guard)


def tool_arguments(request: CoreViewRequest) -> dict[str, Any]:
    """The ``tools/call`` arguments the viewer expects (its README, "Tool calls")."""

    if request.tool in EMPTY_TOOLS:
        return {}
    if request.tool in OP_TOOLS:
        # The console page sends the viewer's own call, {request_id, input} (transport.js viewer()), and checks the
        # reply carries its request_id. Pass that call through unchanged: wrapping it again under the board's id
        # made every Lab reply "answer another request" (5 Dec 2026). A bare input is wrapped as before.
        page = request.input
        if set(page) == {"request_id", "input"} and isinstance(page.get("request_id"), str) \
                and isinstance(page.get("input"), Mapping):
            return {"request_id": page["request_id"], "input": dict(page["input"])}
        return {"request_id": request.request_id, "input": dict(request.input)}
    return dict(request.input)


# --- the package ---------------------------------------------------------------------------------------------------

# The package's console fixture (Project Core 0.2.2, W1103): the built-in content, and the sign a package serves.
CONSOLE_FIXTURE = Path("fixtures") / "console"


# The package's one name on this side (the operator, 4 Dec: "pm-center yes"): the distribution ``pm-center`` imported
# as ``pm_center``, from release 0.2.4, its first publication. There is no fallback to an earlier name.
PACKAGE_MODULE = "pm_center"
PACKAGE_DISTRIBUTION = "pm-center"
PACKAGE_MIN_RELEASE = "0.2.4"
PACKAGE_INSTALL = f"{PACKAGE_DISTRIBUTION} {PACKAGE_MIN_RELEASE} or later"


def package_paths() -> dict[str, str]:
    """``pm_center.paths()``, or ``core_view_package_missing`` naming what to install."""

    try:
        module = importlib.import_module(PACKAGE_MODULE)
    except ImportError as exc:
        raise CoreViewError(
            "core_view_package_missing",
            f"PM Center (the {PACKAGE_DISTRIBUTION} package) is not installed in this machine's pb; install "
            f"{PACKAGE_INSTALL} into the interpreter pb runs from and restart the relay.",
            step="package",
        ) from exc
    try:
        found = module.paths()
    except Exception as exc:  # noqa: BLE001 - KnowledgeUnavailable carries the code; anything else is the package's
        detail = str(getattr(exc, "code", "") or type(exc).__name__)[:80]
        raise CoreViewError(
            "core_view_package_incomplete",
            f"The PM Center install on this machine is incomplete ({detail}); reinstall {PACKAGE_DISTRIBUTION}.",
            step="package",
        ) from exc
    if not found.get("project_viewer") or not found.get("package_root"):
        raise CoreViewError("core_view_package_incomplete", "The Project Core install names no viewer.", step="package")
    if _console_fixture(Path(found["package_root"])) is None:
        # W1068 (found on a live host, 3 Dec): Project Core 0.2.1 ships no console fixture, and its viewer refuses
        # the package itself as a project (unsafe_path). So this relay requires a readable console fixture
        # (0.2.2 or later) before it advertises core-view.
        raise CoreViewError(
            "core_view_package_too_old",
            "This machine's Project Core cannot serve the console (it ships no console fixture); install "
            f"{PACKAGE_INSTALL} into the interpreter pb runs from and restart the relay.",
            step="package",
        )
    return dict(found)


def _console_fixture(package_root: Path) -> Mapping[str, Any] | None:
    """The package's console fixture settings (``viewer.json``, a JSON object), or None when absent or unreadable.

    The one check behind both the core-view capability and the built-in source, so they never disagree.
    """

    try:
        shipped = json.loads((package_root / CONSOLE_FIXTURE / "viewer.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return shipped if isinstance(shipped, Mapping) else None


_PACKAGE_REFUSALS_LOGGED: set[str] = set()


def package_available() -> bool:
    """Whether the relay may advertise ``core-view``: a Project Core that can serve the console is installed.

    A refusal is logged once per code per process, so a relay that cannot serve says why.
    """

    try:
        package_paths()
    except CoreViewError as exc:
        if exc.code not in _PACKAGE_REFUSALS_LOGGED:
            _PACKAGE_REFUSALS_LOGGED.add(exc.code)
            LOGGER.warning("Problem Board core view not advertised code=%s step=package", exc.code)
        return False
    return True


# --- where the project's Core is ----------------------------------------------------------------------------------

def project_folder(workspace: str, project_ref: str, *, per_project: bool) -> str:
    """The folder holding this project's clones for this agent (W1060), as ``pb worker knowledge-projects`` reads it."""

    if not workspace or not per_project:
        return workspace
    from .host_config import project_workspace_folder

    return project_workspace_folder(workspace, project_ref)


def core_location(field: Any, project_id: str, *, workspace: str, alias: str, per_project: bool) -> dict[str, Any]:
    """The ``knowledge_*`` fields for one project, the same as ``pb worker knowledge-projects`` (W1063/W1065)."""

    try:
        knowledge = field.read_project_knowledge(project_id)
    except (DomainError, OSError):
        knowledge = {"known": False}
    if not knowledge.get("known"):
        return {"knowledge_state": "unknown", "knowledge_location": ""}
    try:
        files = field.read_project_files(project_id)
    except (DomainError, OSError):
        files = {}
    folder = project_folder(workspace, f"work:project:{project_id}", per_project=per_project)
    return knowledge_context(folder, {"files": files.get("files") or [], "knowledge": knowledge}, alias)


def serves_some_core(field: Any, worker_name: str, *, workspace: str, alias: str,
                     per_project: Callable[[str], bool]) -> bool:
    """Whether one attended project has a Core location this machine can read (state ``present``)."""

    try:
        worker = field.read_worker(worker_name)
    except (DomainError, OSError):
        return False
    for project_ref in sorted({str(r) for r in worker.get("attended_project_refs") or [] if str(r or "").strip()}):
        project_id = project_ref.removeprefix("work:project:")
        if not _PROJECT_ID.fullmatch(project_id):
            continue
        try:
            location = core_location(field, project_id, workspace=workspace, alias=alias,
                                     per_project=per_project(project_ref))
        except (DomainError, OSError):
            continue
        if location.get("knowledge_state") == "present":
            return True
    return False


# --- the snapshot ---------------------------------------------------------------------------------------------------

# The only transport a Core fetch may use (git's GIT_ALLOW_PROTOCOL), enforced after any url rewrite.
GIT_ALLOWED_PROTOCOLS = "https"
# Tests only: a local bare repository standing in for github.com through url.insteadOf. Empty when shipped.
TEST_REWRITE_TARGETS: frozenset[str] = frozenset()


async def _git(args: list[str], *, cwd: Path, token: str = "", askpass: Path | None = None,
               output: bool = True) -> bytes:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GIT_") and key not in ("GH_TOKEN", "GITHUB_TOKEN")}
    # No SSH transport, ever: a fetch uses the Card's GitHub key over HTTPS or fails (W416: never a deploy key or
    # the host's own key), even if a url.insteadOf rule would rewrite the origin.
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0",
                "GIT_SSH_COMMAND": "false",
                # Review of #1051: the transport is enforced at execution, whatever a url rewrite says.
                "GIT_ALLOW_PROTOCOL": GIT_ALLOWED_PROTOCOLS})
    if token and askpass is not None:
        env.update({"GIT_ASKPASS": str(askpass), TOKEN_ENV: token})
    process = await asyncio.create_subprocess_exec(
        # The clone's own credential helper never answers: the relay's key, or none.
        "git", "-c", "credential.helper=", "-c", "core.askPass=", "-c", "core.fsmonitor=false", *args,
        cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE if output else asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), GIT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.wait()
        raise CoreViewError("core_view_git_timeout", f"git {args[0]} did not finish within {GIT_TIMEOUT_SECONDS} s.",
                            step="snapshot") from exc
    except asyncio.CancelledError:
        # Review of #1051: a cancelled read kills and reaps its git child too, never leaving it running.
        if process.returncode is None:
            process.kill()
        await asyncio.shield(process.wait())
        raise
    if process.returncode != 0:
        raise CoreViewError(f"core_view_{'fetch' if args[0] in {'fetch', 'ls-remote'} else 'git'}_failed",
                            f"git {args[0]} failed in the Core's clone on this machine.", step="snapshot")
    return out or b""


def _github_repository(url: str) -> str:
    """``owner/name`` (lower case) of a GitHub URL, else "" (the key and the card name repositories this way)."""

    from .github_key import repository_name

    return repository_name(str(url or "").strip()).lower()


def _askpass(state_root: Path) -> Path:
    path = state_root / ".askpass.sh"
    if not path.exists() or path.read_text(encoding="utf-8") != _ASKPASS:
        state_root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(_ASKPASS, encoding="utf-8")
        temporary.chmod(stat.S_IRWXU)
        os.replace(temporary, path)
    return path


def _extract(archive: bytes, target: Path) -> None:
    """A ``git archive`` tar into ``target``: regular files and folders only, nothing outside it."""

    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for member in tar.getmembers():
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts:
                raise CoreViewError("core_view_snapshot_invalid", "The Core's archive names a path outside it.",
                                    step="snapshot")
            destination = (root / Path(*name.parts)).resolve() if name.parts else root
            if destination != root and root not in destination.parents:
                raise CoreViewError("core_view_snapshot_invalid", "The Core's archive names a path outside it.",
                                    step="snapshot")
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                destination.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                with open(destination, "wb") as handle:
                    shutil.copyfileobj(source, handle)  # type: ignore[arg-type]
                if member.mode & 0o111:
                    destination.chmod(0o755)
            # Links and devices in a knowledge folder are skipped: the viewer reads files.


def _prune(project_state: Path, keep: str) -> None:
    now = time.time()
    for entry in project_state.iterdir() if project_state.is_dir() else []:
        if entry.name == keep or not entry.is_dir():
            continue
        try:
            if now - entry.stat().st_mtime > SNAPSHOT_KEEP_SECONDS:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


FETCH_FRESH_SECONDS = 30.0
_clock = time.monotonic  # the read cache's clock, replaceable in tests without touching the event loop's
# Network and git failures only: a read keeps the last good commit through these. A refusal about the copy itself
# (an unlisted or rewritten origin, not HTTPS, the Core missing at the commit) is never masked.
_TRANSIENT_FETCH_CODES = frozenset({"core_view_fetch_failed", "core_view_git_failed", "core_view_git_timeout"})
_FETCHED: dict[tuple[str, str, str, str], tuple[str, str, float]] = {}
_FETCH_LOCKS: dict[tuple[str, ...], asyncio.Lock] = {}


async def _fetch_newest_for_reads(*, clone: Path, core_path: str, state_root: Path, project_id: str,
                                  token: Callable[[], Awaitable[str]] | None, expected_repository: str,
                                  ) -> tuple[str, str]:
    """(commit, branch) for PM Center reads, fetched at most once per ``FETCH_FRESH_SECONDS`` for one clone, repository and folder.

    Only the read path (``git_pin``) uses this; the resident's and the agents' context snapshots keep their own
    throttles. A PM Center click is a read: it needs a recent commit, not a network fetch of its own. Each read used to run
    ``ls-remote`` and ``fetch`` against GitHub (about 2 s of a 3-5 s read, 4 Dec 2026); now a burst of clicks
    shares one fetch, concurrent reads wait for the same one, and a new commit is seen within the window. A failed
    fetch is never kept: after a network or git failure the last good commit keeps serving, logged with
    ``core_view_fetch_failed_serving_last``; a refusal about the copy itself is never masked.
    """

    key = (str(Path(clone).resolve()), str(expected_repository or "").lower(), str(core_path or ""), project_id)
    kept = _FETCHED.get(key)
    if kept is not None and _clock() - kept[2] < FETCH_FRESH_SECONDS:
        return kept[0], kept[1]
    # One lock per event loop: an asyncio lock belongs to the loop that first waits on it.
    lock = _FETCH_LOCKS.setdefault((*key, str(id(asyncio.get_running_loop()))), asyncio.Lock())
    async with lock:
        kept = _FETCHED.get(key)
        if kept is not None and _clock() - kept[2] < FETCH_FRESH_SECONDS:
            return kept[0], kept[1]
        try:
            commit, branch = await _fetch_newest(
                clone=clone, core_path=core_path, state_root=state_root, project_id=project_id, token=token,
                expected_repository=expected_repository)
        except CoreViewError as exc:
            if kept is None or exc.code not in _TRANSIENT_FETCH_CODES:
                raise
            # Review of #1106: the last good commit keeps serving; its time is left as it was, so the next read
            # tries again.
            LOGGER.warning("core view fetch outcome=serving_last code=core_view_fetch_failed_serving_last cause=%s "
                           "project=%s commit=%s kept_age_ms=%d", exc.code, project_id, kept[0][:12],
                           int((_clock() - kept[2]) * 1000))
            return kept[0], kept[1]
        _FETCHED[key] = (commit, branch, _clock())
        return commit, branch


async def _fetch_newest(*, clone: Path, core_path: str, state_root: Path, project_id: str,
                        token: Callable[[], Awaitable[str]] | None, expected_repository: str) -> tuple[str, str]:
    """(commit, branch): the remote default branch's newest commit, fetched over the verified address only."""

    if not _PROJECT_ID.fullmatch(project_id):
        raise CoreViewError("core_view_project_invalid", "The project id is not a plain identifier.", step="snapshot")
    # The configured address itself (not "remote get-url", which applies url.insteadOf rewrites).
    origin = (await _git(["config", "--get", "remote.origin.url"], cwd=clone)).decode("utf-8", errors="replace").strip()
    if not origin.startswith("https://"):
        raise CoreViewError("core_view_origin_not_https",
                            "This machine's copy of the Core is not connected over HTTPS with the owner's key; run "
                            "pb worker connect-project for this project, then open the console again.",
                            step="snapshot")
    if not expected_repository and _github_repository(origin):
        # A GitHub origin the card does not list is never fetched (nothing to bind the destination to).
        raise CoreViewError("core_view_origin_unlisted",
                            "The project card lists no GitHub repository for this machine's copy of the Core; ask "
                            "the project admin to add it.", step="snapshot")
    if expected_repository and _github_repository(origin) != expected_repository.lower():
        # Review of #1051: the clone's origin must be the exact repository the project card approves.
        raise CoreViewError("core_view_origin_mismatch",
                            "This machine's copy of the Core points at another repository than the project card "
                            "lists; run pb worker connect-project for this project.", step="snapshot")
    # Review of #1051: the destination git will actually use (after any url.insteadOf rewrite) must be github.com
    # over HTTPS naming the card's repository; the configured value alone is not what git dials.
    effective = (await _git(["remote", "get-url", "origin"], cwd=clone)).decode("utf-8", errors="replace").strip()
    if expected_repository and effective not in TEST_REWRITE_TARGETS and (
            not effective.startswith("https://github.com/")
            or _github_repository(effective) != expected_repository.lower()):
        raise CoreViewError("core_view_origin_mismatch",
                            "This machine's copy of the Core is rewritten to another destination than the project "
                            "card lists; run pb worker connect-project for this project.", step="snapshot")
    # Review of #1051: the network calls dial the verified address itself, never the name "origin", and git must
    # resolve that address to itself under the same configuration, so nothing rewrites it a second time.
    resolved = (await _git(["ls-remote", "--get-url", effective], cwd=clone)).decode("utf-8", errors="replace").strip()
    if resolved != effective:
        raise CoreViewError("core_view_origin_mismatch",
                            "This machine's git rewrites the Core's address again; remove the url rewrite for it "
                            "and run pb worker connect-project for this project.", step="snapshot")
    secret = await token() if token is not None else ""
    askpass = _askpass(state_root) if secret else None
    head = (await _git(["ls-remote", "--symref", effective, "HEAD"], cwd=clone, token=secret, askpass=askpass)).decode(
        "utf-8", errors="replace")
    match = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", head, re.M)
    if match is None:
        raise CoreViewError("core_view_no_default_branch", "The Core's repository names no default branch.",
                            step="snapshot")
    branch = match.group(1)
    await _git(["fetch", "--quiet", effective, f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
               cwd=clone, token=secret, askpass=askpass)
    commit = (await _git(["rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}"], cwd=clone)).decode().strip()
    if not _COMMIT.fullmatch(commit):
        raise CoreViewError("core_view_git_failed", "The default branch did not resolve to a commit.", step="snapshot")
    if not core_path:
        # W1082 v3: a linked repository is read whole; there is no Core folder to require.
        return commit, branch
    listed = await _git(["ls-tree", "-d", "--name-only", commit, "--", str(PurePosixPath(core_path))], cwd=clone)
    if not listed.strip():
        raise CoreViewError(
            "core_view_core_missing_at_commit",
            f"The project's Core folder is not on {branch} at {commit[:12]}; push it, or correct the card's "
            "knowledge location.", step="snapshot")
    return commit, branch


async def git_snapshot(*, clone: Path, core_path: str, state_root: Path, project_id: str,
                       token: Callable[[], Awaitable[str]] | None = None,
                       expected_repository: str = "") -> tuple[Path, str]:
    """The Core folder at the remote default branch's newest commit, extracted under ``state_root``; and the commit.

    The route for a Project Core without pinned reads (0.2.1); :func:`git_pin` replaces it from 0.2.2.
    """

    commit, _branch = await _fetch_newest(clone=clone, core_path=core_path, state_root=state_root,
                                          project_id=project_id, token=token,
                                          expected_repository=expected_repository)
    project_state = state_root / "snapshots" / project_id
    target = project_state / commit
    relative = PurePosixPath(core_path)
    if not (target / ".complete").is_file():
        archive = await _git(["archive", "--format=tar", commit, "--", str(relative)], cwd=clone)
        project_state.mkdir(parents=True, exist_ok=True)
        building = Path(tempfile.mkdtemp(prefix=f".{commit[:12]}.", dir=project_state))
        try:
            await asyncio.to_thread(_extract, archive, building)
            (building / ".complete").write_text(commit + "\n", encoding="utf-8")
            try:
                os.rename(building, target)
            except OSError:
                if not (target / ".complete").is_file():
                    raise
        finally:
            shutil.rmtree(building, ignore_errors=True)
    os.utime(target)
    await asyncio.to_thread(_prune, project_state, commit)
    return target / Path(*relative.parts), commit


@dataclass(frozen=True)
class CoreContext:
    """The Core's context view for the agents: its ``data/`` folder at one commit of the default branch."""

    data_root: Path   # ``<view>/<core path>/data``; may be absent when the commit has no data/ (not initialized)
    view_root: Path   # the view folder itself
    commit: str
    branch: str


def _context_key(expected_repository: str, core_path: str, commit: str) -> str:
    # Review of the B2 design: a view is the repository, the Core folder and the commit together, so a location
    # switch at the same commit never reuses another folder's view.
    identity = f"{expected_repository.lower()}\n{PurePosixPath(core_path)}".encode("utf-8")
    return f"{hashlib.sha256(identity).hexdigest()[:16]}-{commit}"


def _prune_context(project_state: Path, keep: str) -> None:
    """Remove views replaced more than a day ago, and abandoned partial builds; never the current one."""

    now = time.time()
    for entry in project_state.iterdir() if project_state.is_dir() else []:
        if entry.name == keep or not entry.is_dir():
            continue
        try:
            replaced = entry / ".replaced"
            since = replaced.stat().st_mtime if replaced.is_file() else entry.stat().st_mtime
            if now - since > CONTEXT_KEEP_SECONDS:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _mark_current(project_state: Path, key: str) -> None:
    current = project_state / "current"
    try:
        previous = current.read_text(encoding="utf-8").strip()
    except OSError:
        previous = ""
    # A view that is current again (a revert) is no longer on its way out.
    (project_state / key / ".replaced").unlink(missing_ok=True)
    if previous == key:
        return
    if previous and "/" not in previous and (project_state / previous).is_dir():
        # The replaced view's day starts now, not when it was built.
        (project_state / previous / ".replaced").write_text(key + "\n", encoding="utf-8")
    temporary = project_state / f".current.{os.getpid()}.tmp"
    temporary.write_text(key + "\n", encoding="utf-8")
    os.replace(temporary, current)


@contextlib.contextmanager
def _locked(path: Path):
    """An exclusive lock on ``path`` (a lock file), held by this process until the block ends."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


context_lock = _locked


@contextlib.contextmanager
def directory_lock(directory: Path):
    """An exclusive lock on an existing folder itself, creating nothing in it (review of #1065, W779: a workspace
    pb writes nothing into stays empty)."""

    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _build_view(archive: bytes | None, project_state: Path, commit: str, target: Path) -> None:
    """Extract one view and publish it by rename, with its cleanup in the same worker.

    Review of #1065: the build runs entirely in this thread, so a cancelled read can never remove the build folder
    while the extraction is still writing into it; the thread finishes, then removes what it did not publish.
    """

    building = Path(tempfile.mkdtemp(prefix=f".{commit[:12]}.", dir=project_state))
    try:
        if archive is not None:
            _extract(archive, building)
        (building / ".complete").write_text(commit + "\n", encoding="utf-8")
        try:
            os.rename(building, target)
        except OSError:
            if not (target / ".complete").is_file():
                raise
    finally:
        shutil.rmtree(building, ignore_errors=True)


def protect_context(view: CoreContext) -> None:
    """Keep ``view`` safe from pruning for a full retention interval from now, before anything refers to it.

    Review of #1065: the workspace's instructions and links may point at ``view`` before (or without) it becoming
    current, so its retention runs from this exposure: any old replacement mark is cleared and its time is renewed,
    under the project's lock so no prune runs in between.
    """

    project_state = view.view_root.parent
    with _locked(project_state / ".lock"):
        (view.view_root / ".replaced").unlink(missing_ok=True)
        os.utime(view.view_root)


def publish_context(view: CoreContext) -> None:
    """Make ``view`` the current one and prune replaced views, under the project's lock.

    Review of #1065: called synchronously by the workspace's publication, only after its instructions and links
    point at ``view``. A cancelled or failed publication therefore never ages a view the workspace still refers to,
    and overlapping publications never interleave the current and replaced markers.
    """

    project_state, key = view.view_root.parent, view.view_root.name
    with _locked(project_state / ".lock"):
        _mark_current(project_state, key)
        _prune_context(project_state, key)


async def context_snapshot(*, clone: Path, core_path: str, state_root: Path, project_id: str,
                           token: Callable[[], Awaitable[str]] | None = None,
                           expected_repository: str = "",
                           still_applies: Callable[[], bool] | None = None) -> CoreContext:
    """The agents' context view (W1082 track B): the Core's settings, project area and skills at the remote default
    branch's newest commit, through the same resolver as the console (:func:`_fetch_newest`).

    Every call resolves afresh, so a merge is read on the next ``pb worker context``. It never reads the working
    tree, and a refusal is raised with its ``core_view_*`` code for the caller to show; nothing falls back.
    It only builds the view: the caller publishes it with :func:`publish_context` once the workspace refers to it.
    ``still_applies`` is asked once the view is built; False refuses it (``core_view_location_changed``).
    """

    commit, branch = await _fetch_newest(clone=clone, core_path=core_path, state_root=state_root,
                                         project_id=project_id, token=token,
                                         expected_repository=expected_repository)
    relative = PurePosixPath(core_path)
    project_state = state_root / "context" / project_id
    key = _context_key(expected_repository, core_path, commit)
    target = project_state / key
    if not (target / ".complete").is_file():
        present: list[str] = []
        for path in CONTEXT_PATHS:
            # Review of the B2 design: git archive aborts on a path the commit lacks, so name only those it has.
            listed = await _git(["ls-tree", "--name-only", commit, "--", str(relative / path)], cwd=clone)
            if listed.strip():
                present.append(str(relative / path))
        archive = await _git(["archive", "--format=tar", commit, "--", *present], cwd=clone) if present else None
        project_state.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(_build_view, archive, project_state, commit, target)
    if still_applies is not None and not await asyncio.to_thread(still_applies):
        raise CoreViewError("core_view_location_changed",
                            "The project's Core location changed during this read; run pb worker context again.",
                            step="publish")
    return CoreContext(data_root=target / Path(*relative.parts) / PACKAGE_DATA, view_root=target, commit=commit,
                       branch=branch)


async def git_pin(*, clone: Path, core_path: str, state_root: Path, project_id: str, label: str,
                  token: Callable[[], Awaitable[str]] | None = None, expected_repository: str = "") -> CoreSource:
    """The Core pinned at the remote default branch's newest commit, for a viewer that reads Git objects itself.

    Project Core 0.2.2 (applications #1237, viewer/service/README.md "Read at Git commits"): the relay fetches and
    names ``{repository, commit, path}``; the viewer copies those objects into ``snapshot_root`` and refuses
    writes. Nothing is extracted here, and the working tree is never read: the project's settings come from the
    commit too.
    """

    if not _LABEL.fullmatch(label or ""):
        raise CoreViewError("core_view_location_invalid", "The Core's repository alias is not a plain label.",
                            step="snapshot")
    commit, _branch = await _fetch_newest_for_reads(clone=clone, core_path=core_path, state_root=state_root,
                                                    project_id=project_id, token=token,
                                                    expected_repository=expected_repository)
    relative = PurePosixPath(core_path)
    settings: dict[str, Any] = {}
    for candidate in (relative / PACKAGE_DATA / "project.yaml", relative / "project.yaml"):
        try:
            text = (await _git(["show", f"{commit}:{candidate}"], cwd=clone)).decode("utf-8", errors="replace")
        except CoreViewError:
            continue
        try:
            value = yaml.safe_load(text)
        except yaml.YAMLError:
            value = None
        settings = dict(value) if isinstance(value, Mapping) else {}
        break
    snapshot_root = state_root / "pins" / project_id
    snapshot_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(snapshot_root, 0o700)
    return CoreSource(
        project_root=(clone / Path(*relative.parts)).resolve(), source_commit=commit, builtin=False,
        config_base=_config_from_settings(settings),
        source_pins={"core": {"repository": label, "commit": commit, "path": str(relative)}},
        repositories={label: str(clone.resolve())}, snapshot_root=str(snapshot_root.resolve()),
    )


def pins_supported() -> bool:
    """Whether the installed Project Core reads at Git commits (its ``capabilities()`` names ``source_pins``).

    The probe codex-infra set for 0.2.2; a package without the function (0.2.1) keeps the archive route.
    """

    try:
        module = importlib.import_module(PACKAGE_MODULE)
        return "source_pins" in tuple(getattr(module, "capabilities", lambda: ())())
    except Exception:  # noqa: BLE001 - an unreadable probe is the older route, never a failed read
        return False


# --- the source and the viewer's configuration ----------------------------------------------------------------------

def _project_settings(project_root: Path) -> dict[str, Any]:
    """The project's ``project.yaml`` (under ``data/``, else at the root), or {}."""

    for candidate in (project_root / PACKAGE_DATA / "project.yaml", project_root / "project.yaml"):
        try:
            value = yaml.safe_load(candidate.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        return dict(value) if isinstance(value, Mapping) else {}
    return {}


def project_config(project_root: Path) -> dict[str, Any]:
    """The reader binding from the project's own ``viewer`` settings (knowledge/model.md, the ``viewer`` section).

    Never ``native``: the relay serves reads, so Save stays off. No ``index``/``profile`` pin: the viewer builds
    the index in a private copy when none is pinned (the package author, W1068).
    """

    return _config_from_settings(_project_settings(project_root))


def _config_from_settings(settings: Mapping[str, Any]) -> dict[str, Any]:
    viewer = settings.get("viewer") if isinstance(settings.get("viewer"), Mapping) else {}
    knowledge = settings.get("knowledge") if isinstance(settings.get("knowledge"), Mapping) else {}
    audiences = viewer.get("audiences") or knowledge.get("audiences") or ["public"]
    config: dict[str, Any] = {
        "audiences": [str(item) for item in audiences if str(item or "").strip()] or ["public"],
        "allow_unclassified": bool(viewer.get("allow_unclassified", False)),
        "prepare_pages": True,
    }
    if isinstance(viewer.get("tests_visible"), bool):
        config["tests_visible"] = viewer["tests_visible"]
    sources = viewer.get("sources")
    if isinstance(sources, list):
        config["sources"] = [dict(row) for row in sources if isinstance(row, Mapping)]
    return config


def builtin_source(package_root: Path) -> CoreSource:
    """The package's built-in content: its console fixture (0.2.2 and later; ``package_paths`` refuses a package
    without one, core_view_package_too_old)."""

    fixture = package_root / CONSOLE_FIXTURE
    shipped = _console_fixture(package_root)
    if shipped is None:
        raise CoreViewError(
            "core_view_package_too_old",
            f"This machine's PM Center ships no readable console fixture; install {PACKAGE_INSTALL}.",
            step="package",
        )
    base = {key: value for key, value in shipped.items() if key not in {"package_root", "project_root", "native"}}
    return CoreSource(project_root=fixture, source_commit="", builtin=True, config_base={**base, "demo": True})


# The pins the viewer takes (its ``SourcePins``: core and results). It decodes its configuration strictly, so any
# other key ends it at start ("unknown field"); a linked repository is read from ``repositories`` instead.
VIEWER_PIN_KEYS = ("core", "results")


def viewer_config(source: CoreSource, package_root: Path, ui_root: Path | None = None) -> dict[str, Any]:
    """The viewer's configuration: the package, the project, and the package's built console when it ships apart.

    The wheel ships the built console beside the package folder (``paths()["ui_root"]``); without ``ui_root``
    the viewer looks for it inside the package and ``viewer_version`` answers ``asset_unavailable``.
    """

    config = {**dict(source.config_base), "package_root": str(package_root), "project_root": str(source.project_root)}
    if ui_root is not None:
        config["ui_root"] = str(ui_root)
    if source.source_pins:
        pins = {key: dict(value) for key, value in dict(source.source_pins).items()
                if key in VIEWER_PIN_KEYS and isinstance(value, Mapping)}
        config.update(source_pins=pins, repositories=dict(source.repositories or {}),
                      snapshot_root=source.snapshot_root)
    return config


def _ui_root(paths: Mapping[str, str]) -> Path | None:
    """The package's built console folder, when ``paths()`` names one (every wheel since 0.2.1 does)."""

    value = str(paths.get("ui_root") or "")
    return Path(value) if value else None


# --- the viewer ----------------------------------------------------------------------------------------------------

def _viewer_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not _SECRET_ENV.search(key)}


async def _read_response(stdout: asyncio.StreamReader, wanted: int) -> dict[str, Any]:
    while True:
        line = await stdout.readline()
        if not line:
            raise CoreViewError("core_view_viewer_exited", "The Project Core viewer ended before it answered.",
                                step="viewer")
        try:
            message = json.loads(line)
        except ValueError:
            continue  # a stray line is not a JSON-RPC message
        if isinstance(message, Mapping) and message.get("id") == wanted and ("result" in message or "error" in message):
            return dict(message)


def log_viewer(event: str, code: str, *, project: str, commit: str, reason: str = "", viewers: int = 0) -> None:
    """One line per warm-viewer event (W1136): start, reuse, close or failure, with its code. Ids only."""

    (LOGGER.info if event in {"start", "reuse", "close"} else LOGGER.warning)(
        "Problem Board core view viewer event=%s code=%s project=%s commit=%s reason=%s viewers=%d",
        event, code or "-", project or "-", (commit or "-")[:12], reason or "-", int(viewers),
    )


def _config_digest(executable: str, config: Mapping[str, Any]) -> str:
    text = json.dumps({"executable": executable, "config": config}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _jsonrpc_error(response: Mapping[str, Any]) -> CoreViewError:
    error = response["error"] if isinstance(response.get("error"), Mapping) else {}
    return CoreViewError("core_view_viewer_error",
                         f"The Project Core viewer refused the read (JSON-RPC error {error.get('code')}).", step="viewer")


def _safe_relative(value: Any) -> str:
    text = str(value or "").strip()
    if not text or text.startswith(("/", "\\")) or ".." in PurePosixPath(text).parts or re.match(r"^[A-Za-z]:", text):
        return ""
    return text[:200]


def index_refusal(result: Mapping[str, Any]) -> CoreViewError | None:
    """The viewer's refusal of a missing or stale committed index (agreed with the package author, W1136), else None.

    ``{"isError": true, "structuredContent": {"code": "core_index_stale", "files": [...], "more": n}}``; until the
    package names it in ``structuredContent``, the bare code in the text is recognised too."""

    if result.get("isError") is not True:
        return None
    structured = result.get("structuredContent") if isinstance(result.get("structuredContent"), Mapping) else {}
    code = str(structured.get("code") or "")
    if code not in CORE_INDEX_CODES:
        text = " ".join(str(part.get("text") or "") for part in result.get("content") or () if isinstance(part, Mapping))
        found = re.search(r"\b(core_index_stale|core_index_missing)\b", text)
        if not found:
            return None
        code, structured = found.group(1), {}
    if code == "core_index_missing":
        return CoreViewError(code, "This project's Core has no committed index: build it and commit it.", step="index")
    files = [name for name in (_safe_relative(item) for item in structured.get("files") or ()) if name]
    try:
        more = max(0, int(structured.get("more") or 0))
    except (TypeError, ValueError):
        more = 0
    more += max(0, len(files) - INDEX_FILES_NAMED)
    named = ", ".join(files[:INDEX_FILES_NAMED])
    if str(structured.get("reason") or "") == "format":
        reason = "This project's committed index is in an older format: rebuild it and commit it."
    else:
        reason = "This project's committed index is out of date: rebuild it and commit it."
    if named:
        reason += f" Out of date: {named}" + (f" and {more} more." if more else ".")
    return CoreViewError(code, reason, step="index")


_REFUSAL_CODE = re.compile(r"^[a-z][a-z0-9_]{2,79}$")
_REFUSAL_TEXT = re.compile(r"valid result: ([a-z][a-z0-9_]{2,79}): ")


def refusal_code(result: Mapping[str, Any]) -> str:
    """The code of a viewer's tool refusal (``isError``), for the log and the page; ``viewer_refused`` without one.

    The package's refusal names it in ``structuredContent.code``; an older viewer only in its text, as
    ``Tool could not produce a valid result: <code>: <message>`` (a package failure prints ``code: message``)."""

    structured = result.get("structuredContent") if isinstance(result.get("structuredContent"), Mapping) else {}
    code = str(structured.get("code") or "")
    if _REFUSAL_CODE.fullmatch(code):
        return code
    for part in result.get("content") or ():
        if isinstance(part, Mapping):
            found = _REFUSAL_TEXT.search(str(part.get("text") or ""))
            if found:
                return found.group(1)
    return "viewer_refused"


STDERR_TAIL_LINES = 8
STDERR_LINE_MAX = 300
# A viewer's stderr is its own diagnostics (codes, paths, timings); anything shaped like a credential is masked
# before a line is kept for the log.
_SECRETISH = re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|(?i:bearer)\s+\S+|"
                        r"(?i:token|password|secret)[=:]\s*\S+|https?://[^\s/@]+@)")


def _stderr_line(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace").rstrip()
    return _SECRETISH.sub("[masked]", text)[:STDERR_LINE_MAX]


async def _drain_stderr(stream: Any, tail: "collections.deque[str]") -> None:
    """Read a viewer's stderr to its end, keeping its last lines; a full pipe never blocks the viewer."""

    if stream is None:
        return
    with contextlib.suppress(Exception):
        while True:
            line = await stream.readline()
            if not line:
                return
            text = _stderr_line(line)
            if text:
                tail.append(text)


class _Viewer:
    """One warm ``project_viewer``: an initialized MCP stdio session, its config file, and one read at a time."""

    def __init__(self, *, key: tuple[str, str, str], project: str, commit: str, process: Any, config_path: Path,
                 loop: asyncio.AbstractEventLoop, now: float) -> None:
        self.key, self.project, self.commit = key, project, commit
        self.process, self.config_path, self.loop = process, config_path, loop
        self.lock = asyncio.Lock()
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL_LINES)
        self.stderr_drain: asyncio.Future[Any] | None = None
        self.next_id = 2
        self.last_used = now
        self.closed = False

    def usable(self) -> bool:
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        return not self.closed and self.process.returncode is None and current is self.loop

    def send(self, message: Mapping[str, Any]) -> None:
        self.process.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8"))

    def close(self) -> None:
        """Close stdin, kill and reap in the background; never raises."""

        if self.closed:
            return
        self.closed = True
        if self.loop.is_closed():
            # Its event loop has ended (a relay restart inside one process, or a test): end it by its exact pid.
            pid = getattr(self.process, "pid", None)
            if pid and self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError, ChildProcessError, OSError):
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
            self.config_path.unlink(missing_ok=True)
            return
        with contextlib.suppress(Exception):
            if self.process.stdin is not None:
                self.process.stdin.close()
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                self.process.kill()
        with contextlib.suppress(RuntimeError):
            if asyncio.get_running_loop() is self.loop:
                self._reaper = self.loop.create_task(self._reap())
        self.config_path.unlink(missing_ok=True)

    async def _reap(self) -> None:
        """Wait for the process and read its stdout to the end, so its pipes close on this loop."""

        async def finish() -> None:
            if self.process.stdout is not None:
                await self.process.stdout.read()
            await self.process.wait()
            if self.stderr_drain is not None:
                await self.stderr_drain

        with contextlib.suppress(Exception):
            await asyncio.wait_for(finish(), 5)

    async def aclose(self) -> None:
        self.close()
        reaper = getattr(self, "_reaper", None)
        with contextlib.suppress(Exception):
            if asyncio.get_running_loop() is self.loop:
                await (reaper if reaper is not None else self._reap())


class ViewerPool:
    """The warm viewers of this machine (W1136), keyed by (project, commit, config digest)."""

    def __init__(self, *, max_viewers: int | None = None, idle_seconds: float | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._max = max_viewers
        self._idle = idle_seconds
        self._clock = clock
        self._viewers: dict[tuple[str, str, str], _Viewer] = {}
        self._sweeper: asyncio.TimerHandle | None = None
        self._guards: dict[int, Any] = {}

    async def _loop_guard(self) -> Any:
        """An async generator the running loop tracks: its loop's shutdown (``asyncio.run``'s end, or the relay's)
        finalizes it, and its viewers are closed and reaped on that loop before the loop closes."""

        loop = asyncio.get_running_loop()
        try:
            yield
        finally:
            self._guards.pop(id(loop), None)
            for viewer in [v for v in self._viewers.values() if v.loop is loop]:
                self._drop(viewer, "loop_shutdown")
                await viewer.aclose()

    async def _guard_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if id(loop) in self._guards:
            return
        guard = self._loop_guard()
        await guard.__anext__()
        self._guards[id(loop)] = guard

    @property
    def max_viewers(self) -> int:
        return VIEWER_MAX_PER_HOST if self._max is None else self._max

    @property
    def idle_seconds(self) -> float:
        return VIEWER_IDLE_SECONDS if self._idle is None else self._idle

    def __len__(self) -> int:
        return len(self._viewers)

    def _drop(self, viewer: _Viewer, reason: str, *, code: str = "") -> None:
        if self._viewers.get(viewer.key) is viewer:
            del self._viewers[viewer.key]
        viewer.close()
        log_viewer("close" if not code else "failed", code or "core_view_viewer_closed", project=viewer.project,
                   commit=viewer.commit, reason=reason, viewers=len(self._viewers))

    def sweep(self) -> None:
        """Close idle, ended and foreign-loop viewers."""

        now = self._clock()
        for viewer in list(self._viewers.values()):
            if viewer.lock.locked():
                continue
            if viewer.closed or viewer.process.returncode is not None:
                self._drop(viewer, "exited", code="core_view_viewer_exited")
            elif not viewer.usable():
                self._drop(viewer, "loop_ended")
            elif now - viewer.last_used >= self.idle_seconds:
                self._drop(viewer, "idle")

    def _arm(self) -> None:
        if self._sweeper is not None or not self._viewers:
            return
        loop = asyncio.get_running_loop()

        def tick() -> None:
            self._sweeper = None
            self.sweep()
            if self._viewers:
                with contextlib.suppress(RuntimeError):
                    self._arm()

        self._sweeper = loop.call_later(VIEWER_SWEEP_SECONDS, tick)

    def close_all(self, reason: str = "shutdown") -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            self._sweeper = None
        for viewer in list(self._viewers.values()):
            self._drop(viewer, reason)

    async def aclose_all(self, reason: str = "shutdown") -> None:
        """Close every viewer and wait for each to end (on its own event loop)."""

        viewers = list(self._viewers.values())
        self.close_all(reason)
        for viewer in viewers:
            await viewer.aclose()

    def _make_room(self, project: str, commit: str) -> None:
        for viewer in list(self._viewers.values()):
            if viewer.project == project and commit and viewer.commit and viewer.commit != commit \
                    and not viewer.lock.locked():
                self._drop(viewer, "commit_moved")
        while len(self._viewers) >= self.max_viewers:
            idle = [v for v in self._viewers.values() if not v.lock.locked()]
            if not idle:
                return  # every warm viewer is answering: this read starts one more and the cap applies next time
            self._drop(min(idle, key=lambda v: v.last_used), "host_cap")

    async def _start(self, key: tuple[str, str, str], *, executable: str, config: Mapping[str, Any], project: str,
                     commit: str, cwd: Path, deadline: float) -> _Viewer:
        cwd.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(prefix=f"viewer-{key[2]}.", suffix=".json", dir=cwd)
        config_path = Path(name)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(dict(config), stream)
        try:
            process = await asyncio.create_subprocess_exec(
                executable, "--config", str(config_path), cwd=str(cwd), env=_viewer_env(),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=MCP_LINE_LIMIT,
            )
        except OSError as exc:
            config_path.unlink(missing_ok=True)
            log_viewer("failed", "core_view_viewer_start_failed", project=project, commit=commit, reason="spawn",
                       viewers=len(self._viewers))
            raise CoreViewError("core_view_viewer_start_failed", "The Project Core viewer could not be started.",
                                step="viewer") from exc
        viewer = _Viewer(key=key, project=project, commit=commit, process=process, config_path=config_path,
                         loop=asyncio.get_running_loop(), now=self._clock())
        viewer.stderr_drain = asyncio.ensure_future(_drain_stderr(process.stderr, viewer.stderr_tail))
        await self._guard_loop()
        try:
            viewer.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": "problem-board-relay", "version": "1"}}})
            await process.stdin.drain()
            initialized = await asyncio.wait_for(_read_response(process.stdout, 1), max(0.1, deadline - time.monotonic()))
            if "error" in initialized:
                raise CoreViewError("core_view_viewer_error", "The Project Core viewer refused to start the session.",
                                    step="viewer")
            viewer.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException as exc:
            await viewer.aclose()
            code = exc.code if isinstance(exc, CoreViewError) else (
                "core_view_timeout" if isinstance(exc, asyncio.TimeoutError) else "core_view_viewer_exited")
            log_viewer("failed", code, project=project, commit=commit, reason="initialize", viewers=len(self._viewers))
            # Why it ended, from the viewer itself: its exit status and its last stderr lines (masked, bounded).
            LOGGER.warning("Problem Board core view viewer stderr project=%s commit=%s exit=%s error=%s lines=%s",
                           project or "-", (commit or "-")[:12], process.returncode, type(exc).__name__,
                           " | ".join(viewer.stderr_tail) or "-")
            if isinstance(exc, asyncio.TimeoutError):
                raise CoreViewError("core_view_timeout", f"The Project Core viewer did not answer within "
                                    f"{int(CORE_VIEW_TIMEOUT_SECONDS)} s.", step="viewer") from exc
            if isinstance(exc, (BrokenPipeError, ConnectionResetError, asyncio.LimitOverrunError, ValueError)):
                raise CoreViewError("core_view_viewer_exited", "The Project Core viewer ended before it answered.",
                                    step="viewer") from exc
            raise
        self._viewers[key] = viewer
        log_viewer("start", "", project=project, commit=commit, viewers=len(self._viewers))
        self._arm()
        return viewer

    async def call(self, *, executable: str, config: Mapping[str, Any], project: str, commit: str, cwd: Path,
                   tool: str, arguments: Mapping[str, Any], timeout: float | None = None) -> dict[str, Any]:
        """One read: a warm viewer's ``tools/call`` result, unchanged; a stale index is a :class:`CoreViewError`."""

        timeout = CORE_VIEW_TIMEOUT_SECONDS if timeout is None else timeout
        deadline = time.monotonic() + timeout
        self.sweep()
        key = (project, commit, _config_digest(executable, config))
        viewer = self._viewers.get(key)
        if viewer is not None and not viewer.usable():
            self._drop(viewer, "exited", code="core_view_viewer_exited")
            viewer = None
        if viewer is None:
            self._make_room(project, commit)
            viewer = await self._start(key, executable=executable, config=config, project=project, commit=commit,
                                       cwd=cwd, deadline=deadline)
        else:
            log_viewer("reuse", "", project=project, commit=commit, viewers=len(self._viewers))
        try:
            await asyncio.wait_for(viewer.lock.acquire(), max(0.1, deadline - time.monotonic()))
        except asyncio.TimeoutError as exc:
            # Another read holds this viewer for the whole window: this read times out, the viewer stays warm.
            log_viewer("failed", "core_view_timeout", project=project, commit=commit, reason="busy",
                       viewers=len(self._viewers))
            raise CoreViewError("core_view_timeout", f"The Project Core viewer did not answer within {int(timeout)} s.",
                                step="viewer") from exc
        try:
            if not viewer.usable():
                self._drop(viewer, "exited", code="core_view_viewer_exited")
                raise CoreViewError("core_view_viewer_exited", "The Project Core viewer ended before it answered.",
                                    step="viewer")
            wanted = viewer.next_id
            viewer.next_id += 1
            viewer.send({"jsonrpc": "2.0", "id": wanted, "method": "tools/call",
                         "params": {"name": tool, "arguments": dict(arguments)}})
            await viewer.process.stdin.drain()
            response = await asyncio.wait_for(_read_response(viewer.process.stdout, wanted),
                                              max(0.1, deadline - time.monotonic()))
        except asyncio.TimeoutError as exc:
            self._drop(viewer, "timeout", code="core_view_timeout")
            await viewer.aclose()
            raise CoreViewError("core_view_timeout", f"The Project Core viewer did not answer within {int(timeout)} s.",
                                step="viewer") from exc
        except CoreViewError as exc:
            self._drop(viewer, "exited", code=exc.code)
            await viewer.aclose()
            raise
        except (BrokenPipeError, ConnectionResetError, asyncio.LimitOverrunError, ValueError) as exc:
            self._drop(viewer, "exited", code="core_view_viewer_exited")
            await viewer.aclose()
            raise CoreViewError("core_view_viewer_exited", "The Project Core viewer ended before it answered.",
                                step="viewer") from exc
        except BaseException:
            # Cancelled mid-read: the session's next answer would be this one, so the viewer cannot be reused.
            self._drop(viewer, "cancelled", code="core_view_viewer_cancelled")
            raise
        finally:
            if viewer.lock.locked():
                viewer.lock.release()
        viewer.last_used = self._clock()
        if "error" in response:
            raise _jsonrpc_error(response)
        result = response.get("result")
        if not isinstance(result, Mapping):
            raise CoreViewError("core_view_viewer_error", "The Project Core viewer's answer is not an MCP result.",
                                step="viewer")
        refusal = index_refusal(result)
        if refusal is not None:
            # The viewer stays warm: its index is per commit, and a fixing commit starts a new viewer.
            log_viewer("refused", refusal.code, project=project, commit=commit, reason="index",
                       viewers=len(self._viewers))
            raise refusal
        if result.get("isError") is True:
            # Any other refusal is the viewer's own answer, published unchanged; its code is logged here and named
            # for the page in ``_meta.refusal_code`` (W1082: the page and the log show the same code).
            code = refusal_code(result)
            log_viewer("refused", code, project=project, commit=commit, reason="tool", viewers=len(self._viewers))
            meta = dict(result["_meta"]) if isinstance(result.get("_meta"), Mapping) else {}
            return {**dict(result), "_meta": {**meta, "refusal_code": code}}
        return dict(result)


VIEWERS = ViewerPool()


async def call_viewer(executable: str, config_path: Path, tool: str, arguments: Mapping[str, Any], *,
                      cwd: Path, timeout: float | None = None) -> dict[str, Any]:
    """One ``tools/call`` on a fresh viewer that is closed afterwards (kept for callers outside the warm pool)."""

    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    pool = ViewerPool(max_viewers=1)
    try:
        return await pool.call(executable=executable, config=config, project="", commit="", cwd=cwd, tool=tool,
                               arguments=arguments, timeout=timeout)
    finally:
        for viewer in list(pool._viewers.values()):  # noqa: SLF001
            await viewer.aclose()
        pool.close_all("one_shot")


def answer_bytes(answer: Mapping[str, Any]) -> int:
    return len(json.dumps(answer, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8"))


async def answer_read(request: CoreViewRequest, source: CoreSource, paths: Mapping[str, str], *, state_root: Path,
                      timeout: float | None = None, project: str = "") -> dict[str, Any]:
    """Answer one read against ``source`` from the warm viewer for its (project, commit); checked for size."""

    package_root = Path(paths["package_root"])
    state_root.mkdir(parents=True, exist_ok=True)
    answer = await VIEWERS.call(executable=paths["project_viewer"],
                                config=viewer_config(source, package_root, _ui_root(paths)),
                                project=project or str(source.project_root), commit=source.source_commit,
                                cwd=state_root, tool=request.tool, arguments=tool_arguments(request), timeout=timeout)
    if answer_bytes(answer) > CORE_VIEW_MAX_ANSWER_BYTES:
        raise CoreViewError("core_view_answer_too_large",
                            "This page of the console is larger than the board passes; ask for a smaller page.",
                            step="answer")
    return answer


__all__ = [
    "CORE_INDEX_CODES", "CORE_VIEW_CAPABILITY", "CORE_VIEW_KIND", "CORE_VIEW_TIMEOUT_SECONDS", "CORE_VIEW_TOOLS",
    "FAIL_ACTION", "VIEWERS", "VIEWER_IDLE_SECONDS", "VIEWER_MAX_PER_HOST", "ViewerPool", "index_refusal", "log_viewer", "refusal_code",
    "PUBLISH_ACTION", "CoreContext", "CoreSource", "CoreViewError", "CoreViewRequest", "answer_read", "builtin_source",
    "context_lock", "context_snapshot", "directory_lock", "core_location", "protect_context", "publish_context", "git_pin", "guard_input_events", "is_input_event", "git_snapshot", "log_outcome", "package_available", "package_paths", "parse_request", "pins_supported",
    "project_config", "serves_some_core", "tool_arguments", "with_input",
]
