"""Project Core console reads served by the relay (W1068 step 2b).

The board passes one read of the Project Core console to a relay that holds the
project's Core: a ``core.view`` control with ``{"request_id", "tool", "input"}``.
The relay runs the package's ``project_viewer`` (MCP over stdio) on this machine
for that one read and hands the MCP ``tools/call`` result back unchanged with
``project.core.view.publish``, or a code and a safe reason with
``project.core.view.fail``. The board stores neither (W1054).

- **Package.** PM Center is the ``pm-center`` wheel, a dependency of pb on the
  platforms it has wheels for, imported as ``pm_center``. ``pm_center.paths()``
  names the programs and the package folder. Without it every read fails
  ``core_view_package_missing``, and the person reads one plain sentence
  (:data:`UPDATE_REASON`); the code names what is wrong.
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
- **One process per read**, killed after :data:`CORE_VIEW_TIMEOUT_SECONDS`.
- **Logs** name the code, step, project, tool, request and commit, never an
  answer, an input or a local path; a failure reason never carries a path.
"""

from __future__ import annotations

import asyncio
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
import stat
import subprocess
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping

import yaml

from ..contract.errors import DomainError
from .knowledge_location import PACKAGE_DATA, knowledge_context

LOGGER = logging.getLogger("project_board.relay.core_view")

CORE_VIEW_KIND = "core.view"
CORE_VIEW_CAPABILITY = "core-view"
PUBLISH_ACTION = "project.core.view.publish"
FAIL_ACTION = "project.core.view.fail"
CORE_VIEW_TIMEOUT_SECONDS = 30
# The resident's warm prepares a whole commit's snapshot in the background, which no person waits for: on 8 Dec 2026
# a full rebuild took 22-29 s on dev-main, and two warms were killed at the read's 30 s before the third finished. A
# warm gets its own limit; a person's read keeps the read's.
WARM_TIMEOUT_SECONDS = 300.0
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
# W1318: project-files.yaml, the project's file list, is read from the same copy on every machine.
CONTEXT_PATHS = (PurePosixPath("data/project.yaml"), PurePosixPath("data/wiki/project"), PurePosixPath("data/skills"),
                 PurePosixPath("data/project-files.yaml"))
# W1190: the package's built-in skills, read where the data place binds its built-ins (``project.yaml`` ``builtins:
# {repository, path}``), never from the public wheel (the operator, 6 Dec 2026, kdcube/applications #1700: "i really
# do not want to make this open source"). Read only when that repository is the one this view is read from, at the
# same commit; a machine without it gets them through W1162 part B.
BUILTINS_SKILLS = PurePosixPath("skills")
_BUILTINS_PATH = re.compile(r"^[A-Za-z0-9@._-]+(?:/[A-Za-z0-9@._-]+)*$")
# Why the built-in skills are not in a view, each also a sentence in the block (W1190).
BUILTINS_REASONS = {
    "builtins_unset": "the data place's project.yaml declares no builtins",
    "builtins_invalid": "the data place's builtins setting is not a plain repository and relative path",
    "builtins_other_repository": "the built-ins are in another repository than this machine's clone of the data place",
    "builtins_skills_absent": "the built-ins have no skills folder at this commit",
}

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
# W1309: the changelog in PM Center, read by New Features and the console's Changelog area. A product's days, one
# day with its neighbours (and its picture when it fits one answer), one chunk of a larger picture, and one chunk of a
# day's short film. Read-only, arguments through unchanged; an answer still passes CORE_VIEW_MAX_ANSWER_BYTES like every
# other read.
CHANGELOG_TOOLS = frozenset({"changelog_days", "changelog_day", "changelog_picture", "changelog_film"})
CORE_VIEW_TOOLS = OP_TOOLS | EMPTY_TOOLS | NATIVE_TOOLS | JOURNAL_TOOLS | CHANGELOG_TOOLS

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
    # The places the project keeps on this machine, named by what changes them (W1165): today the built-in origin's
    # index manifest digest. A machine place has no commit, so a read is warmed again when this changes.
    machine_digest: str = ""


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
# PM Center's programs: the ``pm-center`` distribution, imported as ``pm_center`` (renamed from pb-project-core).
PACKAGE_MODULE = "pm_center"
# What a person reads when this machine's pb cannot serve PM Center (the package missing, incomplete or too old):
# one plain sentence with one action, per the operator's 4 Dec rule ("the whole user experience muse be very clear
# and should not require the technical skill"). The code says which, for the logs and Details.
UPDATE_REASON = "This machine needs an update to show PM Center. Update pb on it, then try again."


def package_paths() -> dict[str, str]:
    """``pm_center.paths()``, or a ``core_view_package_*`` refusal whose reason is :data:`UPDATE_REASON`."""

    try:
        module = importlib.import_module(PACKAGE_MODULE)
    except ImportError as exc:
        raise CoreViewError("core_view_package_missing", UPDATE_REASON, step="package") from exc
    try:
        found = module.paths()
    except Exception as exc:  # noqa: BLE001 - KnowledgeUnavailable carries the code; anything else is the package's
        detail = str(getattr(exc, "code", "") or type(exc).__name__)[:80]
        LOGGER.warning("Problem Board PM Center package outcome=refused code=core_view_package_incomplete "
                       "step=package detail=%s", detail)
        raise CoreViewError("core_view_package_incomplete", UPDATE_REASON, step="package") from exc
    if not found.get("project_viewer") or not found.get("package_root"):
        raise CoreViewError("core_view_package_incomplete", UPDATE_REASON, step="package")
    if _console_fixture(Path(found["package_root"])) is None:
        # W1068 (found on a live host, 3 Dec): Project Core 0.2.1 ships no console fixture, and its viewer refuses
        # the package itself as a project (unsafe_path). So this relay requires a readable console fixture
        # (0.2.2 or later) before it advertises core-view.
        raise CoreViewError("core_view_package_too_old", UPDATE_REASON, step="package")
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
    # W1190: the built-ins' data folder in this view (its ``skills/`` and ``skills/verified.yaml``), or None with
    # the reason in ``builtins_code``; ``builtins_place`` names it as ``<repository>:<path>``.
    builtins_root: Path | None = None
    builtins_code: str = "builtins_unset"
    builtins_place: str = ""


def host_context_snapshot(*, folder: Path, allowed_roots: Iterable[str], state_root: Path,
                          project_id: str) -> CoreContext:
    """Copy the project context from a folder approved by the local host."""
    try:
        folder = folder.expanduser().resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError):
        raise CoreViewError("core_view_location_missing",
                            "The project's folder isn't on this machine yet.", step="location") from None
    if not folder.is_dir():
        raise CoreViewError("core_view_location_missing",
                            "The project's folder isn't on this machine yet.", step="location")
    roots = [Path(root).expanduser().resolve() for root in allowed_roots if root]
    if not any(folder.is_relative_to(root) for root in roots):
        raise CoreViewError("core_view_location_outside_roots",
                            "The card's host folder is outside this machine's approved roots.", step="location")

    project_state = state_root / "context" / project_id
    project_state.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".host.", dir=project_state) as temporary:
        building = Path(temporary)
        digest = hashlib.sha256()
        for relative in CONTEXT_PATHS:
            source = folder / relative
            if not source.exists() or source.resolve() != source:
                continue
            candidates = [source]
            if source.is_dir():
                candidates.extend(sorted(source.rglob("*")))
            for candidate in candidates:
                path = candidate.relative_to(folder)
                if candidate.is_symlink() or candidate.resolve() != candidate:
                    continue
                target = building / path
                if candidate.is_file():
                    data = candidate.read_bytes()
                    digest.update(str(path).encode() + b"\0" + hashlib.sha256(data).digest())
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
        key = "host-" + digest.hexdigest()
        target = project_state / key
        with _locked(project_state / ".lock"):
            if not target.is_dir():
                building.rename(target)
    return CoreContext(data_root=target / PACKAGE_DATA, view_root=target, commit="", branch="")


def _context_key(expected_repository: str, core_path: str, commit: str) -> str:
    # Review of the B2 design: a view is the repository, the Core folder and the commit together, so a location
    # switch at the same commit never reuses another folder's view.
    # W1190: "views2" views also carry the built-in skills, so a view built before them is never reused.
    identity = f"views2\n{expected_repository.lower()}\n{PurePosixPath(core_path)}".encode("utf-8")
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


# W1305: the Card's files in the view, each as its body only (W1318), under the view's own folder.
VIEW_FILES = ".project-files"
_FRONT_MATTER = re.compile(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
_FILE_PATH = re.compile(r"^[A-Za-z0-9@._+-]+(?:/[A-Za-z0-9@._+-]+)*$")


def file_body(text: str) -> str:
    """A project file's text without its front matter (W1318): what an agent reads, not what a program reads."""

    match = _FRONT_MATTER.match(text)
    return text[match.end():].lstrip("\r\n") if match else text


def view_file_body(view: CoreContext, clone: Path, path: str) -> tuple[Path | None, str]:
    """W1305: the body of ``path`` of the view's repository at the view's commit, kept in the view; (None, code).

    Read from the clone's objects at that commit (the view's own fetch put them there), never from its working
    tree, and written once into the view, which is pinned to that commit: a later read reuses it, and the view's
    prune removes it with the view. The caller holds the workspace lock.
    """

    if not _FILE_PATH.fullmatch(path) or ".." in PurePosixPath(path).parts:
        return None, "project_file_path_invalid"
    target = view.view_root / VIEW_FILES / Path(*PurePosixPath(path).parts)
    if target.is_file():
        return target, ""
    try:
        shown = subprocess.run(["git", "-C", str(clone), "show", f"{view.commit}:{path}"], capture_output=True,
                               timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, "project_file_read_failed"
    if shown.returncode != 0:
        return None, "project_file_not_at_commit"
    try:
        text = shown.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None, "project_file_not_text"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(file_body(text))
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target, ""


# W1190 C: how often a relay looks for a newer commit of an agent's data place, and the file it notes it in.
CONTEXT_CHECK_SECONDS = 600
NEWEST_FILE = "newest"


def note_newest(state_root: Path, project_id: str, commit: str) -> bool:
    """Note the data place's newest commit beside the agent's context views (W1190 C); False when it has none.

    Written only where ``pb worker context`` already keeps a view, so a workspace pb never wrote into stays empty
    (W779). The file holds the commit alone, replaced in one step.
    """

    project_state = state_root / "context" / project_id
    if not _PROJECT_ID.fullmatch(project_id) or not _COMMIT.fullmatch(commit) or not project_state.is_dir():
        return False
    target = project_state / NEWEST_FILE
    try:
        if target.read_text(encoding="utf-8").strip() == commit:
            return True
    except OSError:
        pass
    temporary = project_state / f".{NEWEST_FILE}.{os.getpid()}.tmp"
    temporary.write_text(commit + "\n", encoding="utf-8")
    os.replace(temporary, target)
    return True


def context_behind(state_root: Path, project_id: str) -> tuple[str, str] | None:
    """(the current view's commit, the newest one noted) when the agent's context is behind its data place, else None.

    None too when either is unknown: no view yet, nothing noted, or a file pb did not write.
    """

    if not _PROJECT_ID.fullmatch(project_id):
        return None
    project_state = state_root / "context" / project_id
    try:
        key = (project_state / "current").read_text(encoding="utf-8").strip()
        newest = (project_state / NEWEST_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if key.startswith("host-"):
        return None
    seen = key.rpartition("-")[2]
    if not _COMMIT.fullmatch(seen) or not _COMMIT.fullmatch(newest) or seen == newest:
        return None
    return seen, newest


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
    builtins_path, builtins_code, builtins_place = await _builtins_at(clone, commit, relative)
    if not (target / ".complete").is_file():
        present: list[str] = []
        wanted = [relative / path for path in CONTEXT_PATHS]
        if builtins_path is not None:
            wanted.append(builtins_path / BUILTINS_SKILLS)
        for path in wanted:
            # Review of the B2 design: git archive aborts on a path the commit lacks, so name only those it has.
            listed = await _git(["ls-tree", "--name-only", commit, "--", str(path)], cwd=clone)
            if listed.strip():
                present.append(str(path))
        archive = await _git(["archive", "--format=tar", commit, "--", *present], cwd=clone) if present else None
        project_state.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(_build_view, archive, project_state, commit, target)
    if still_applies is not None and not await asyncio.to_thread(still_applies):
        raise CoreViewError("core_view_location_changed",
                            "The project's Core location changed during this read; run pb worker context again.",
                            step="publish")
    builtins_root = None
    if builtins_path is not None:
        if (target / Path(*builtins_path.parts) / BUILTINS_SKILLS).is_dir():
            builtins_root = target / Path(*builtins_path.parts)
        else:
            builtins_code = "builtins_skills_absent"
    return CoreContext(data_root=target / Path(*relative.parts) / PACKAGE_DATA, view_root=target, commit=commit,
                       branch=branch, builtins_root=builtins_root, builtins_code="" if builtins_root else builtins_code,
                       builtins_place=builtins_place)


async def _builtins_at(clone: Path, commit: str, core: PurePosixPath) -> tuple[PurePosixPath | None, str, str]:
    """Where the data place binds its built-ins at ``commit`` (W1190): (their path in this clone, or None; the code
    when None; ``<repository>:<path>`` as declared).

    Read from the commit's ``project.yaml``, never the working tree. Only a built-ins repository that is this clone's
    own (its folder name is the data place's repository alias) is read, at the same commit; a path that is not a
    plain relative path is refused.
    """

    try:
        text = (await _git(["show", f"{commit}:{core / PACKAGE_DATA / 'project.yaml'}"], cwd=clone)).decode(
            "utf-8", errors="replace")
        settings = yaml.safe_load(text)
    except (CoreViewError, yaml.YAMLError):
        return None, "builtins_unset", ""
    builtins = settings.get("builtins") if isinstance(settings, Mapping) else None
    if not isinstance(builtins, Mapping):
        return None, "builtins_unset", ""
    repository = str(builtins.get("repository") or "").strip()
    path = str(builtins.get("path") or "").strip().strip("/")
    place = f"{repository}:{path}"
    if not _LABEL.fullmatch(repository) or not _BUILTINS_PATH.fullmatch(path) or {".", ".."} & set(path.split("/")):
        return None, "builtins_invalid", place
    if repository != clone.name:
        return None, "builtins_other_repository", place
    return PurePosixPath(path), "", place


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


def reuse_only_supported() -> bool:
    """Whether the installed Project Core's viewer can read only what is prepared (``snapshot_reuse_only``, W1166).

    The operator, 5 Dec 2026: "the read must always only read." The viewer decodes its configuration strictly, so the
    field is sent only to a viewer whose ``capabilities()`` names it.
    """

    try:
        module = importlib.import_module(PACKAGE_MODULE)
        return "snapshot_reuse_only" in tuple(getattr(module, "capabilities", lambda: ())())
    except Exception:  # noqa: BLE001 - an unreadable probe means an older viewer: the field is not sent
        return False


_MACHINE_PROBE_LOGGED = False


def machine_supported() -> bool:
    """Whether the installed Project Core's viewer resolves places kept on one of the project's machines (its
    ``machine`` configuration, W1165). The viewer decodes its configuration strictly, so the field is sent only to a
    viewer whose ``capabilities()`` names it."""

    global _MACHINE_PROBE_LOGGED
    try:
        module = importlib.import_module(PACKAGE_MODULE)
        return "machine" in tuple(getattr(module, "capabilities", lambda: ())())
    except Exception as exc:  # noqa: BLE001 - an unreadable probe means an older viewer: the field is not sent
        # Said once: a guide kept on this machine would otherwise be refused with no hint why (review of #1179).
        if not _MACHINE_PROBE_LOGGED:
            _MACHINE_PROBE_LOGGED = True
            LOGGER.warning("Problem Board core view outcome=unsupported code=capabilities_unreadable step=probe "
                           "capability=machine error=%s", type(exc).__name__)
        return False


def builtins_origin_supported() -> bool:
    """Whether the installed Project Core's knowledge program indexes a built-in origin kept on a machine
    (``index-update --builtins --origin``, W1165): its ``capabilities()`` names ``builtins_origin``."""

    try:
        module = importlib.import_module(PACKAGE_MODULE)
        return "builtins_origin" in tuple(getattr(module, "capabilities", lambda: ())())
    except Exception:  # noqa: BLE001 - an unreadable probe means an older program: the origin is not indexed here
        return False


def onboard_supported() -> bool:
    """Whether the installed PM Center has ``knowledge onboard`` (W1174 part 1), named ``onboard`` in its
    ``capabilities()``. An older package has no such operation, so the relay never runs it there."""

    try:
        module = importlib.import_module(PACKAGE_MODULE)
        return "onboard" in tuple(getattr(module, "capabilities", lambda: ())())
    except Exception:  # noqa: BLE001 - an unreadable probe means an older package: no onboarding
        return False


def index_out_supported() -> bool:
    """Whether the installed PM Center keeps a machine folder's index in the serving machine's own folder (W1165):
    ``knowledge index-update/index-check --index-out`` and the viewer's ``index_out``/``index_generation`` settings,
    named ``index_out`` in its ``capabilities()``. An older package refuses the unknown flag and setting, so it is
    never sent them; it keeps indexing a plain folder in place."""

    try:
        module = importlib.import_module(PACKAGE_MODULE)
        return "index_out" in tuple(getattr(module, "capabilities", lambda: ())())
    except Exception:  # noqa: BLE001 - an unreadable probe means an older package: the old route
        return False


def index_host_supported() -> bool:
    """Whether the installed Project Core's knowledge program takes ``index-update --host`` (W1162): its
    ``capabilities()`` names ``index_host``. An older program refuses an unknown flag, so it is never sent one."""

    try:
        module = importlib.import_module(PACKAGE_MODULE)
        return "index_host" in tuple(getattr(module, "capabilities", lambda: ())())
    except Exception:  # noqa: BLE001 - an unreadable probe means an older program: the flag is not sent
        return False


def snapshot_not_ready(answer: Mapping[str, Any]) -> bool:
    """Whether a viewer's answer says the project's prepared copy is not ready yet (a read-only viewer built nothing)."""

    content = answer.get("structuredContent") if isinstance(answer, Mapping) else None
    return bool(answer.get("isError")) and isinstance(content, Mapping) and content.get("code") == "core_view_snapshot_not_ready"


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
    # The settings schema's default is true: a project that doesn't name it shows its tests. Left unset, the viewer
    # hid every test (W1166: Quickstart's scenarios read 0 in PM Center).
    config["tests_visible"] = viewer["tests_visible"] if isinstance(viewer.get("tests_visible"), bool) else True
    sources = viewer.get("sources")
    if isinstance(sources, list):
        config["sources"] = [dict(row) for row in sources if isinstance(row, Mapping)]
    return config


def not_set_up_supported() -> bool:
    """Whether the installed viewer takes ``not_set_up`` (W1219 step 2b): its ``capabilities()`` names
    ``not_set_up_mode``."""

    try:
        module = importlib.import_module(PACKAGE_MODULE)
        return "not_set_up_mode" in tuple(getattr(module, "capabilities", lambda: ())())
    except Exception:  # noqa: BLE001 - an older viewer would refuse the key: it keeps today's behaviour
        return False


_NOT_SET_UP_LOGGED = ""   # the board copy whose not_set_up outcome was last logged at INFO


def builtin_source(package_root: Path, *, snapshot_root: str | Path = "") -> CoreSource:
    """What a project with no PM Center location is served.

    W1219 step 2b (the keeper's design, 8 Dec 2026: "a viewer mode, not a fixture"): when the installed viewer takes
    ``not_set_up`` and this machine holds the board's copy of the built-ins, the viewer serves no project scope, only
    the board's own pages, and the console says PM Center isn't set up. Otherwise (an older viewer, or no copy yet)
    the package's console fixture, as before (0.2.2 and later; ``package_paths`` refuses a package without one,
    core_view_package_too_old)."""

    global _NOT_SET_UP_LOGGED
    board = builtins_fallback_folder() if not_set_up_supported() else ""
    if board and snapshot_root:
        # One folder per copy (claude-test's review of #1333): a newer copy never prunes a folder a read still uses.
        folder = Path(snapshot_root) / Path(board).parent.name[:16]
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            _NOT_SET_UP_LOGGED = ""   # the next success is said at INFO, so the log shows the recovery (claude-test)
            LOGGER.warning("Problem Board core view outcome=failed code=core_view_not_set_up_folder step=source error=%s",
                           type(exc).__name__)
        else:
            # Every console read asks for its source: the outcome is logged at INFO once per copy in use, then at DEBUG
            # (it was ~2,800 identical INFO lines a day on dev-main, 8 Dec 2026); a failure above is logged every time.
            level = logging.INFO if _NOT_SET_UP_LOGGED != board else logging.DEBUG
            _NOT_SET_UP_LOGGED = board
            LOGGER.log(level, "Problem Board core view outcome=not_set_up code=- step=source builtins=machine_copy "
                              "copy=%s", Path(board).parent.name[:12])
            return CoreSource(project_root=Path(board), source_commit="", builtin=True,
                              config_base={"not_set_up": True, "builtins_fallback": board},
                              snapshot_root=str(folder))
    fixture = package_root / CONSOLE_FIXTURE
    shipped = _console_fixture(package_root)
    if shipped is None:
        raise CoreViewError("core_view_package_too_old", UPDATE_REASON, step="package")
    base = {key: value for key, value in shipped.items() if key not in {"package_root", "project_root", "native"}}
    return CoreSource(project_root=fixture, source_commit="", builtin=True, config_base={**base, "demo": True})


# The pins the viewer takes (its ``SourcePins``: core and results). It decodes its configuration strictly, so any
# other key ends it at start ("unknown field"); a linked repository is read from ``repositories`` instead.
VIEWER_PIN_KEYS = ("core", "results")


# W1219: where this machine keeps the board's copy of PM Center's built-ins (builtins_cache), set by the relay when it
# starts; None outside a relay.
BUILTINS_ROOT: Path | None = None


def builtins_fallback_supported() -> bool:
    """Whether the installed viewer takes ``builtins_fallback`` (W1219): its ``capabilities()`` names it."""

    try:
        module = importlib.import_module(PACKAGE_MODULE)
        return "builtins_fallback" in tuple(getattr(module, "capabilities", lambda: ())())
    except Exception:  # noqa: BLE001 - an older viewer would refuse the key: it is not sent
        return False


def builtins_fallback_folder() -> str:
    """The data folder of the board's built-ins this machine holds, when the viewer takes it; else ""."""

    if BUILTINS_ROOT is None or not builtins_fallback_supported():
        return ""
    from .builtins_cache import current_folder

    folder = current_folder(BUILTINS_ROOT)
    return str(folder) if folder is not None and (folder / "builtins-index" / "manifest.json").is_file() else ""


def viewer_config(source: CoreSource, package_root: Path, *, reuse_only: bool = False) -> dict[str, Any]:
    config = {**dict(source.config_base), "package_root": str(package_root), "project_root": str(source.project_root)}
    fallback = builtins_fallback_folder()
    if fallback and not source.builtin:
        # W1219: the board's built-ins serve the built-in branch when the project's own setting gives none this
        # machine can read; the project's setting wins whenever it resolves (the viewer decides, and logs which).
        config["builtins_fallback"] = fallback
    if reuse_only and not source.builtin and (source.source_pins or source.snapshot_root):
        # (claude-test's review of #1333) the not-set-up view has no commit or machine digest, so no background warm
        # prepares it: a person's read builds its small scaffold itself rather than waiting for one that never comes
        # a person's read only reads what the background build prepared; it never copies or derives (W1166)
        config["snapshot_reuse_only"] = True
    if source.source_pins:
        pins = {key: dict(value) for key, value in dict(source.source_pins).items()
                if key in VIEWER_PIN_KEYS and isinstance(value, Mapping)}
        config.update(source_pins=pins, repositories=dict(source.repositories or {}),
                      snapshot_root=source.snapshot_root)
    elif source.snapshot_root:
        # W1165: a project folder kept on this machine is read in place; the viewer keeps the layout it derives from
        # the folder's committed index in this folder of the resident's own, never in the person's folder
        config["snapshot_root"] = source.snapshot_root
    return config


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


_INDEX_SHA = re.compile(r"^[0-9a-f]{64}$")


def _bootstrap_index(result: Mapping[str, Any]) -> Any:
    """The index pin a ``viewer_bootstrap`` result names (structured, or its JSON text), else None. Only a pin of the
    viewer's own shape is passed on: a relative path with no ``..`` and a 64-hex sha256 (a note on #1323)."""

    pin = _bootstrap_pin(result)
    if not isinstance(pin, Mapping):
        return None
    path, sha = str(pin.get("path") or ""), str(pin.get("sha256") or "")
    parts = PurePosixPath(path).parts
    if not path or path.startswith("/") or ".." in parts or not _INDEX_SHA.fullmatch(sha):
        LOGGER.warning("Problem Board core view outcome=refused code=core_view_index_invalid step=viewer")
        return None
    return {"path": path, "sha256": sha}


def _bootstrap_pin(result: Mapping[str, Any]) -> Any:
    """The raw ``index`` a ``viewer_bootstrap`` result carries, else None."""

    content = result.get("structuredContent")
    if not isinstance(content, Mapping):
        for block in result.get("content") or []:
            if isinstance(block, Mapping) and block.get("type") == "text":
                try:
                    content = json.loads(str(block.get("text") or ""))
                except ValueError:
                    content = None
                break
    return content.get("index") if isinstance(content, Mapping) else None


async def call_viewer(executable: str, config_path: Path, tool: str, arguments: Mapping[str, Any], *,
                      cwd: Path, timeout: float | None = None, fill_index: bool = False) -> dict[str, Any]:
    """One ``tools/call`` over MCP stdio; the result object unchanged. The process is killed on timeout.

    ``fill_index`` (W1218): a knowledge read that names no index pin (an agent's ``pb worker knowledge``, which can't
    know it) gets the one this viewer serves, read with ``viewer_bootstrap`` first in the same session, as the
    console reads it once and sends it with every read."""

    timeout = CORE_VIEW_TIMEOUT_SECONDS if timeout is None else timeout

    try:
        process = await asyncio.create_subprocess_exec(
            executable, "--config", str(config_path), cwd=str(cwd), env=_viewer_env(),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=MCP_LINE_LIMIT,
        )
    except OSError as exc:
        raise CoreViewError("core_view_viewer_start_failed", "The Project Core viewer could not be started.",
                            step="viewer") from exc
    assert process.stdin is not None and process.stdout is not None

    def send(message: Mapping[str, Any]) -> None:
        process.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8"))  # type: ignore[union-attr]

    async def exchange() -> dict[str, Any]:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "problem-board-relay", "version": "1"}}})
        await process.stdin.drain()  # type: ignore[union-attr]
        initialized = await _read_response(process.stdout, 1)  # type: ignore[arg-type]
        if "error" in initialized:
            raise CoreViewError("core_view_viewer_error", "The Project Core viewer refused to start the session.",
                                step="viewer")
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        call_arguments = dict(arguments)
        number = 2
        if fill_index:
            send({"jsonrpc": "2.0", "id": number, "method": "tools/call",
                  "params": {"name": "viewer_bootstrap", "arguments": {}}})
            await process.stdin.drain()  # type: ignore[union-attr]
            booted = await _read_response(process.stdout, number)  # type: ignore[arg-type]
            index = _bootstrap_index(booted.get("result") or {}) if isinstance(booted.get("result"), Mapping) else None
            if index is None:
                raise CoreViewError("core_view_index_unknown",
                                    "PM Center on this machine named no index to read; try again in a moment.",
                                    step="viewer")
            call_arguments["index"] = index
            number = 3
        send({"jsonrpc": "2.0", "id": number, "method": "tools/call",
              "params": {"name": tool, "arguments": call_arguments}})
        await process.stdin.drain()  # type: ignore[union-attr]
        return await _read_response(process.stdout, number)  # type: ignore[arg-type]

    try:
        response = await asyncio.wait_for(exchange(), timeout)
    except asyncio.TimeoutError as exc:
        raise CoreViewError("core_view_timeout", f"The Project Core viewer did not answer within {int(timeout)} s.",
                            step="viewer") from exc
    except (BrokenPipeError, ConnectionResetError, asyncio.LimitOverrunError, ValueError) as exc:
        raise CoreViewError("core_view_viewer_exited", "The Project Core viewer ended before it answered.",
                            step="viewer") from exc
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
    if "error" in response:
        error = response["error"] if isinstance(response["error"], Mapping) else {}
        number = error.get("code")
        raise CoreViewError("core_view_viewer_error",
                            f"The Project Core viewer refused the read (JSON-RPC error {number}).", step="viewer")
    result = response.get("result")
    if not isinstance(result, Mapping):
        raise CoreViewError("core_view_viewer_error", "The Project Core viewer's answer is not an MCP result.",
                            step="viewer")
    return dict(result)


def answer_bytes(answer: Mapping[str, Any]) -> int:
    return len(json.dumps(answer, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8"))


async def answer_read(request: CoreViewRequest, source: CoreSource, paths: Mapping[str, str], *, state_root: Path,
                      timeout: float | None = None, reuse_only: bool = False) -> dict[str, Any]:
    """Run the viewer for one read against ``source``; the MCP result, checked for size."""

    package_root = Path(paths["package_root"])
    state_root.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f"viewer-{request.request_id}.", suffix=".json", dir=state_root)
    config_path = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(viewer_config(source, package_root, reuse_only=reuse_only), stream)
        arguments = tool_arguments(request)
        answer = await call_viewer(paths["project_viewer"], config_path, request.tool, arguments,
                                   cwd=state_root, timeout=timeout,
                                   fill_index=request.tool in NATIVE_TOOLS and request.tool != "knowledge_snapshot"
                                   and request.tool != "viewer_artifact_chunk" and "index" not in arguments)
    finally:
        config_path.unlink(missing_ok=True)
    if answer_bytes(answer) > CORE_VIEW_MAX_ANSWER_BYTES:
        raise CoreViewError("core_view_answer_too_large",
                            "This page of the console is larger than the board passes; ask for a smaller page.",
                            step="answer")
    return answer


__all__ = [
    "CORE_VIEW_CAPABILITY", "CORE_VIEW_KIND", "CORE_VIEW_TIMEOUT_SECONDS", "CORE_VIEW_TOOLS", "FAIL_ACTION",
    "PUBLISH_ACTION", "CoreContext", "CoreSource", "CoreViewError", "CoreViewRequest", "answer_read", "builtin_source",
    "context_behind", "context_lock", "context_snapshot", "note_newest", "directory_lock", "core_location", "protect_context", "publish_context", "git_pin", "guard_input_events", "is_input_event", "git_snapshot", "log_outcome", "package_available", "package_paths", "parse_request", "pins_supported", "reuse_only_supported", "snapshot_not_ready",
    "project_config", "serves_some_core", "tool_arguments", "with_input",
]
