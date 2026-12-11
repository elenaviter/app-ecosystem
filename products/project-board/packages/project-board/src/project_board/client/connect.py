"""W1147: `pb connect <board endpoint> <join id>`, the command behind the board's one copy line.

A person opens "Add your first agent" (or connects a machine for PM Center) on the board, and the board shows one
line: the published install followed by `pb connect` with the board's MCP endpoint and a join id. The join id is
single-use, lives 30 minutes, is bound to that person and project, and can only ask: it grants nothing.

On the machine this command:

1. checks the line (the endpoint's shape and the join id's form) before anything runs;
2. reads what the line is for, from the board's public `project_join_info`: the kind (``worker`` adds an agent,
   ``resident`` connects a machine with no agent) and the project;
3. hands the join to the step for that kind, which runs the device approval with its prompt sent to the board
   (`project_join_report`, reached without a Card) and closes the join with the Card the approval made.

The person sees plain progress lines only: never the join id, a code, a link or an internal address. Every outcome
is logged with its code and a short hash of the join id (`join.join_fingerprint`), never the id.

`pb connect -` reads the line from standard input instead (W1165): the whole copy line as the board shows it, or just
its endpoint and join id. The join id then never sits in the process list, which every user of a shared machine can
read. From a terminal the paste is not shown.
"""

from __future__ import annotations

import asyncio
import os
import platform
import getpass
import json
import logging
import logging.handlers
import re
import shlex
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from ..contract.errors import DomainError
from .join import JOIN_INFO_ROUTE, JOIN_REPORT_ROUTE, checked_join_id, join_fingerprint, join_info, public_answer

logger = logging.getLogger("project_board.relay.connect")

# KDCube serves a bundle's public operations at /bundles/{tenant}/{project}/{bundle}/public/{operation}, next to its
# public MCP at .../public/mcp/<widget>. The board's endpoint in the copy line names both.
_ENDPOINT = re.compile(
    r"^(?P<base>https?://[^/?#]+/api/integrations/bundles/[^/]+/[^/]+/[^/]+/public)/mcp/problem_board/?$"
)
_LOOPBACK = ("localhost", "127.0.0.1", "::1")
LINE_INCOMPLETE = "This line is not complete. Copy the whole line from the board again."
# `pb connect -`: the line comes on standard input. A copy line is a few hundred characters; more is not a line.
STDIN = "-"
_STDIN_LIMIT = 8192
_PASTE_PROMPT = "Paste the line from the board (it is not shown): "
BOARD_UNREACHABLE = "The board isn't answering right now. Run the same line again in a minute."
BOARD_REFUSED = "The board refused this line. Get a new one from the board's Add a machine."
# The platform's 429 (a per-address or per-account limit) and its 503 with a wait (backpressure) are named, with the
# wait's end when the server gives one, so a person never reruns into the same refusal; a 503 without a wait is a
# restart (BOARD_UNREACHABLE). No deadline is ever invented: a 429 without a valid Retry-After says only "wait".
RATE_LIMITED = "The board is limiting requests right now. Run the same line again after {at} UTC."
RATE_LIMITED_NO_TIME = "The board is limiting requests right now. Wait a little, then run the same line again."
BOARD_BUSY = "The board is busy right now. Run the same line again after {at} UTC."


MAX_WAIT_SECONDS = 7 * 24 * 3600   # a week at most, in either header form: anything longer is not a wait


def retry_after_seconds(value: Any) -> int | None:
    """Seconds from a Retry-After header (delta-seconds or an HTTP date), or None when absent, unreadable, in the past,
    or longer than MAX_WAIT_SECONDS. Only ASCII digits count as delta-seconds."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if re.fullmatch(r"[0-9]{1,9}", text):
            seconds = int(text)
        else:
            import email.utils
            import datetime as _dt
            import time as _time
            when = email.utils.parsedate_to_datetime(text)
            if when.tzinfo is None:  # "-0000" parses as a naive time; it is UTC, not the host's zone
                when = when.replace(tzinfo=_dt.timezone.utc)
            seconds = int(when.timestamp() - _time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return seconds if 0 <= seconds <= MAX_WAIT_SECONDS else None


def _wait_refusal(status: int, wait: int | None) -> DomainError:
    import time as _time
    if wait is None:   # only a 429 comes here without a wait
        return DomainError("work_connect_rate_limited", RATE_LIMITED_NO_TIME, status=429)
    at = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime(_time.time() + wait))   # the date too: a wait can cross midnight
    if status == 429:
        return DomainError("work_connect_rate_limited", RATE_LIMITED.format(at=at), status=429,
                           details={"retry_after_seconds": wait})
    return DomainError("work_connect_board_busy", BOARD_BUSY.format(at=at), status=503,
                       details={"retry_after_seconds": wait})

# A refusal whose own sentence does not say what to do next gets this one (reviewer notes on #1123, 5 Dec 2026).
NEXT_STEP = {
    "work_join_not_prompted": "This machine is already connected; add it from Team on the board.",
    "work_join_report_failed": "Copy the line from the board again and paste it.",
}
# W1174 walk: the device approval's own outcomes, said as what the person does (the code stays in the log).
DEVICE_STEP = {
    "oauth_device_expired": "The approval link expired before it was used. Run the same line again for a new link.",
    "oauth_device_access_denied": "The approval was declined. Nothing changed on this machine; run the line again if "
                                  "that was a mistake.",
}
CONNECT_LOG = "connect.log"
CONNECT_LOG_BYTES = 1_000_000

# (url, json body) -> the decoded JSON answer; raises OSError when the board cannot be reached.
PostJson = Callable[[str, Mapping[str, Any]], Any]


@dataclass(frozen=True)
class Line:
    """The two values of a copy line, checked."""

    endpoint: str
    public_base: str
    join_id: str

    @property
    def join(self) -> str:
        return join_fingerprint(self.join_id)


def _log(outcome: str, code: str, join: str, **fields: Any) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items())
    (logger.info if not code else logger.warning)(
        "Problem Board connect outcome=%s code=%s join=%s%s", outcome, code or "-", join, extra)


def read_line(endpoint: str, join_id: str) -> Line:
    """The board endpoint and join id from the copy line, refused before any call when either is malformed."""

    value = str(endpoint or "").strip()
    match = _ENDPOINT.fullmatch(value)
    parts = urllib.parse.urlsplit(value) if match else None
    if parts is not None and parts.scheme == "http" and parts.hostname not in _LOOPBACK:
        match = None   # the join id would travel in clear: plain http only to this machine itself
    if match is None:
        _log("refused", "work_connect_endpoint_invalid", "-", step="line")
        raise DomainError("work_connect_endpoint_invalid", LINE_INCOMPLETE, status=400)
    return Line(endpoint=value.rstrip("/"), public_base=match.group("base"), join_id=checked_join_id(join_id))


def line_from_text(text: str) -> tuple[str, str]:
    """The endpoint and join id from a pasted line: the board's copy line, or just its two values.

    The copy line is the board's install, then `<bootstrap>/bin/pb connect '<endpoint>' '<join id>'`: the two words
    after its last `connect` are the values. Anything else that is not exactly two words is refused, without echoing
    what was read.
    """

    try:
        words = shlex.split(str(text or "")[:_STDIN_LIMIT])
    except ValueError:   # an unclosed quote: a line cut short
        words = []
    if "connect" in words:
        words = words[len(words) - words[::-1].index("connect"):]
    if len(words) != 2:
        _log("refused", "work_connect_line_incomplete", "-", step="stdin")
        raise DomainError("work_connect_line_incomplete", LINE_INCOMPLETE, status=400)
    return words[0], words[1]


def read_stdin_line(stdin: Any = None) -> str:
    """The pasted line: from a terminal without echo, otherwise from the pipe, bounded."""

    stream = stdin if stdin is not None else sys.stdin
    if stdin is None and stream is not None and stream.isatty():
        return getpass.getpass(_PASTE_PROMPT)
    return stream.read(_STDIN_LIMIT) if stream is not None else ""


def post_json(url: str, body: Mapping[str, Any]) -> Any:
    request = urllib.request.Request(
        url,
        data=json.dumps(dict(body)).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return json.loads(reply.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        # A public operation answers its refusals inside a 200; any other status is the platform's, read if JSON.
        # A 429 is the platform's limit, and a 503 with Retry-After its backpressure: both are named, with the server's
        # time when it gives one.
        wait = retry_after_seconds((exc.headers or {}).get("Retry-After"))
        if exc.code == 429 or (exc.code == 503 and wait is not None):
            _log("refused", "work_connect_rate_limited" if exc.code == 429 else "work_connect_board_busy", "-",
                 step="call", status=str(exc.code))
            raise _wait_refusal(exc.code, wait) from None
        # W1174 walk: while the board restarts, the platform answers 5xx or a bare {"detail": ...}: the board isn't
        # answering, which is not a bad answer from it.
        if exc.code >= 500:
            raise OSError(f"http {exc.code}") from None
        try:
            body = json.loads(exc.read().decode("utf-8") or "{}")
        except ValueError:
            raise OSError(f"http {exc.code}") from None
        if isinstance(body, dict) and set(body) <= {"detail"}:
            if exc.code == 404:   # the board's routes aren't loaded yet
                raise OSError(f"http {exc.code}")
            # claude-e-main: a refusal is not a restart; running the line again in a minute would loop.
            _log("refused", "work_connect_board_refused", "-", step="call", status=str(exc.code))
            raise DomainError("work_connect_board_refused", BOARD_REFUSED, status=exc.code)
        return body


def public_call(line: Line, operation: str, payload: Mapping[str, Any], *, post: PostJson = post_json) -> Any:
    """One call to the board's public operation, without a Card: the operation's answer, which the caller reads with
    `join.public_answer` (a refusal comes back with HTTP 200, so only the body tells). The platform wraps it in an
    envelope keyed by the operation's name (``{"status": "ok", ..., "<operation>": {...}}``); that inner object is the
    answer. A body without the envelope is returned as it is."""

    try:
        body = post(f"{line.public_base}/{operation}", payload)
    except (OSError, ValueError) as exc:
        status = str(exc)[5:] if str(exc).startswith("http ") else ""
        _log("failed", "work_connect_board_unreachable", line.join, step=operation, error=type(exc).__name__,
             status=status or "-")
        raise DomainError("work_connect_board_unreachable", BOARD_UNREACHABLE, status=503) from None
    if isinstance(body, dict) and isinstance(body.get(operation), dict):
        return body[operation]
    return body


# The step for one kind: (line, info, say) -> the step's result. `say` prints one progress line for the person.
# W1174: a ``machine`` line names no project, so ``info["project_ref"]`` is "" for it.
Step = Callable[[Line, Mapping[str, Any], Callable[[str], None]], Awaitable[Mapping[str, Any]]]


async def connect(
    line: Line,
    *,
    steps: Mapping[str, Step],
    say: Callable[[str], None],
    post: PostJson = post_json,
    machine_only: bool = False,
) -> dict[str, Any]:
    """Read what the line is for, then run the step for its kind. The join id never leaves in the result."""

    say("Checking the line from the board…")
    body = await asyncio.to_thread(public_call, line, JOIN_INFO_ROUTE, {"join_id": line.join_id}, post=post)
    info = join_info(body, join=line.join)
    kind = info.kind
    if machine_only and kind != "machine":
        _log("refused", "work_connect_no_service_machine_required", line.join, step="info", kind=kind)
        raise DomainError("work_connect_no_service_machine_required",
                          "Run pb connect --no-service with the board address or an Add a machine line.",
                          status=400)
    if kind not in steps:
        _log("refused", "work_connect_kind_unsupported", line.join, step="info", kind=kind)
        raise DomainError("work_connect_kind_unsupported",
                          "This version of pb can't use this line. Update pb and run the line again.", status=409)
    try:
        result = dict(await steps[kind](line, {"kind": kind, "project_ref": info.project_ref}, say))
    except DomainError as exc:
        if exc.code in NEXT_STEP:
            raise DomainError(exc.code, NEXT_STEP[exc.code], status=exc.status) from None
        raise
    result.pop("join_id", None)
    _log("done", "", line.join, step=kind)
    return {**result, "kind": kind, "project_ref": info.project_ref, "join": line.join}


def report_call(line: Line, *, post: PostJson = post_json) -> Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]]:
    """The `report` that `join.authorize_with_join` sends its one prompt through: public, without a Card."""

    async def report(payload: Mapping[str, Any]) -> dict[str, Any]:
        # Off the event loop: the device flow keeps polling the Hub while the board takes the report.
        body = await asyncio.to_thread(public_call, line, JOIN_REPORT_ROUTE, payload, post=post)
        return public_answer(body, step="report", join=line.join)

    return report


# --- the worker step: an agent session on this machine joins the project ---------------------------------------

WORKSPACES = "~/.kdcube/pb/workspaces"
NO_AGENT = "Paste this line to the agent you want on this board, so it runs the line in its own session."
ATTACH_WAIT_SECONDS = 180.0   # well under the board's 5-minute grace after the Hub's device expiry
ATTACH_RETRY_SECONDS = 10.0
ATTACH_TIMEOUT = ("This machine was approved but did not reach the board in time. Run the line again from a new "
                  "copy on the board.")


def _slug(text: str, fallback: str) -> str:
    value = re.sub(r"[^a-z0-9-]+", "-", str(text or "").lower()).strip("-")[:40]
    return value or fallback


@dataclass
class Machine:
    """What the worker step does on this machine, each part replaceable in tests.

    ``pb`` runs one pb command and returns its result (raising its refusal); setup and enrollment go through the same
    commands a person or agent would run (`pb setup`, `pb worker listen`, `pb relay-service`), so their rules stay in
    one place. ``authorize`` is `join.authorize_with_join`; ``complete`` makes the governed direct call with the
    channel's Card.
    """

    pb: Callable[..., Mapping[str, Any]]
    targets: Callable[[], list[Mapping[str, Any]]]
    channel_profile: Callable[[str], str]
    authorize: Callable[..., Awaitable[Mapping[str, Any]]]
    complete: Callable[..., Awaitable[Any]]
    session: Callable[[], Any]
    hostname: Callable[[], str]
    # (config, project_ref) -> (host_id, the resident Card's profile name) for this machine and that project.
    resident_profile: Callable[[str, str], tuple[str, str]] = lambda _config, _project: ("", "")
    # This pb's own released version when it runs from a plain install (the board's line installs into a plain
    # environment), or "" when it already runs from a managed release or from source.
    release_version: Callable[[], str] = lambda: ""
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    workspaces: str = WORKSPACES
    # W1174: (config, join_id) -> the board's machine.register answer, with this machine's Card.
    register: Callable[[str, str], Awaitable[Mapping[str, Any]]] = None  # type: ignore[assignment]
    # W1174 walk: (usable, detail) of this machine's password store, read before anything is printed or installed.
    password_store: Callable[[], tuple[bool, str]] = lambda: (True, "")
    # (method, url) -> (status, headers, body): one request with no cookie or token, never following a redirect.
    fetch: Callable[[str, str], tuple[int, Mapping[str, str], bytes]] = lambda method, url: _fetch(method, url)
    system: Callable[[], str] = lambda: ""
    # W1174: (config) -> this machine's Card, the device link and code printed here (terminal first).
    # (config, *, announce=None, replace_card=False) -> the Card step's answer (action, profile).
    authorize_machine: Callable[..., Awaitable[Mapping[str, Any]]] = None  # type: ignore[assignment]
    # W1177, one machine with many users: the machine Cards already here, the next other person's host id, and the
    # withdrawal of a new Card the board refused.
    machine_cards: Callable[[str], list[Mapping[str, str]]] = lambda config: []
    next_slot: Callable[[str], str] = lambda config: ""
    withdraw_slot: Callable[[str, str], Awaitable[None]] = None  # type: ignore[assignment]
    card_stands: Callable[[str], Awaitable[Any]] = None  # type: ignore[assignment]   # a read with the first Card
    # W1177 tmux at Add a machine: (program) -> its path or None; (question) -> the person's yes, False when no one can
    # answer (the line came on standard input); (argv) -> exit code of one install the person agreed to;
    # () -> /etc/os-release's text, for the install line Linux gets.
    which: Callable[[str], str | None] = lambda name: __import__("shutil").which(name)
    ask: Callable[[str], bool] = lambda question: _ask_yes(question)
    install: Callable[[list[str]], int] = lambda argv: _run_install(argv)
    os_release: Callable[[], str] = lambda: _read_os_release()


def _config_for(line: Line, machine: Machine, say: Callable[[str], None]) -> tuple[str, str]:
    """This machine's relay config for the board in the line, and the machine's name on the board.

    A config already there is reused with the name it was set up with, so the approval shows the same name the board
    lists the machine under (W1174 walk: a reused relay registered its old label while the approval showed another)."""

    for target in machine.targets():
        if target.get("readable") and str(target.get("endpoint") or "").rstrip("/") == line.endpoint:
            _log("reused", "", line.join, step="setup")
            return str(target["config"]), str(target.get("host_label") or target.get("host_id") or machine.hostname())
    say("Connecting this machine to the board…")
    # `pb setup` refuses an approved root that does not exist yet, and a new machine has none: make it, owner-only.
    root = Path(machine.workspaces).expanduser()
    if not root.is_dir():
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        _log("created", "", line.join, step="workspaces")
    host = machine.hostname()
    board = urllib.parse.urlsplit(line.endpoint).hostname or "board"
    result = machine.pb("setup", "--endpoint", line.endpoint, "--target-id", _slug(board, "board"),
                        "--host-id", _slug(host, "machine"), "--host-label", host or "This machine",
                        "--allow-root", str(root))
    _log("set_up", "", line.join, step="setup")
    return str(result["config"]), host or "This machine"


def _release_active(line: Line, machine: Machine, config: str, say: Callable[[str], None]) -> None:
    """A managed release is active before the relay is installed: the relay runs from it, and later updates go through
    `pb source` like on every other machine.

    The board's line installs pb into a plain environment, so on a brand-new computer no release is active and
    `pb relay-service install` would refuse (work_client_release_environment_missing) before the approval was ever
    asked for (W1174). This activates the release of this pb's own version, the documented release path. A machine
    that already has an active release keeps it."""

    source = machine.pb("source", "status", "--config", config)
    if str((source.get("active_release") or {}).get("release_id") or ""):
        _log("release_active", "", line.join, step="release")
        return
    version = machine.release_version()
    if not version:
        # pb runs from source, not a release: the relay install says what to do, as it does today.
        _log("skipped", "work_connect_release_version_unknown", line.join, step="release")
        return
    say("Installing Project Board on this machine…")
    machine.pb("source", "use-release", "--expect-version", version, "--config", config)
    _log("release_activated", "", line.join, step="release", version=version)


def _relay_running(line: Line, machine: Machine, config: str, say: Callable[[str], None]) -> None:
    """The relay service carries this machine's Cards to the board: installed and running before the approval.

    Installing it here is the person's own step: they pasted the board's line, and the line says it installs the
    relay (docs/add-a-machine.md)."""

    status = machine.pb("relay-service", "status", "--config", config)
    if not status.get("installed"):
        _release_active(line, machine, config, say)
        machine.pb("relay-service", "install", "--config", config)
        _log("relay_installed", "", line.join, step="relay")
    elif not status.get("running"):
        machine.pb("relay-service", "start", "--config", config)
        _log("relay_started", "", line.join, step="relay")
    else:
        _log("relay_running", "", line.join, step="relay")


# W1177 (the operator, 6 Dec 2026: "this is onboarding stuff. how new user will get this"): agents started from the
# board run in tmux, so Add a machine checks it. On a Mac with Homebrew it offers to install it, in the person's own
# terminal; on Linux it gives the install line and never runs sudo. The machine connects either way.
TMUX_ASK = "Agents started from the board run in tmux, which isn't installed. Install it with Homebrew now? [y/N] "
TMUX_INSTALLED = "tmux is installed."
TMUX_MAC = "Agents started from the board need tmux. Install it with: brew install tmux"
TMUX_LINUX = "Agents started from the board need tmux. Install it with: {line}"


def _ask_yes(question: str) -> bool:
    if not sys.stdin.isatty():   # `pb connect -` read the line from standard input: no one can answer here
        return False
    try:
        return input(question).strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def _run_install(argv: list[str]) -> int:
    import subprocess

    try:
        return subprocess.run(argv, check=False, timeout=900).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


def _read_os_release() -> str:
    try:
        return Path("/etc/os-release").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _tmux_ready(machine: Machine, say: Callable[[str], None], join: str) -> None:
    from .prerequisites import _linux_family, _package_line

    if machine.which("tmux"):
        _log("present", "", join, step="tmux")
        return
    if machine.system() == "Darwin":
        if machine.which("brew") and machine.ask(TMUX_ASK):
            if machine.install(["brew", "install", "tmux"]) == 0 and machine.which("tmux"):
                _log("installed", "", join, step="tmux")
                say(TMUX_INSTALLED)
                return
            _log("refused", "work_connect_tmux_install_failed", join, step="tmux")
        else:
            _log("skipped", "work_connect_tmux_missing", join, step="tmux")
        say(TMUX_MAC)
        return
    _log("skipped", "work_connect_tmux_missing", join, step="tmux")
    say(TMUX_LINUX.format(line=_package_line(_linux_family(machine.os_release()), "tmux")))


def worker_step(machine: Machine, *, post: PostJson = post_json) -> Step:
    """The `worker` kind: this agent session enrolls, its approval goes to the board, and it joins once attached."""

    async def step(line: Line, info: Mapping[str, Any], say: Callable[[str], None]) -> Mapping[str, Any]:
        try:
            machine.session()
        except DomainError:
            _log("refused", "work_connect_agent_session_required", line.join, step="session")
            raise DomainError("work_connect_agent_session_required", NO_AGENT, status=409) from None
        config, label = _config_for(line, machine, say)
        machine.pb("worker", "listen", "--config", config)
        profile = machine.channel_profile(config)
        project_ref = str(info["project_ref"])
        _relay_running(line, machine, config, say)

        async def attached() -> None:
            # The board knows this agent only once the relay attaches with the new Card (its worker.publish), so
            # complete is retried on work_join_mismatch until then, within the board's grace. The board answers a
            # repeat of a confirmed join the same, so the flow's own complete after this is harmless.
            waited = 0.0
            while True:
                try:
                    await machine.complete(config, profile, project_ref, {"join_id": line.join_id})
                    return
                except DomainError as exc:
                    if exc.code != "work_join_mismatch":
                        raise
                if waited >= ATTACH_WAIT_SECONDS:
                    _log("refused", "work_join_attach_timeout", line.join, step="attach", waited=int(waited))
                    raise DomainError("work_join_attach_timeout", ATTACH_TIMEOUT, status=504)
                await machine.sleep(ATTACH_RETRY_SECONDS)
                waited += ATTACH_RETRY_SECONDS

        say("Asking the board to approve this machine…")
        result = await machine.authorize(
            config, profile_name=profile, join_id=line.join_id, machine_label=label,
            report=report_call(line, post=post), kind="worker", project_ref=project_ref,
            complete=lambda payload: machine.complete(config, profile, project_ref, payload),
            before_complete=attached)
        say("Approved. This agent joins the project now.")
        return {"joined": bool(result.get("joined")), "config": config}

    return step


def resident_step(machine: Machine, *, post: PostJson = post_json) -> Step:
    """The `resident` kind: this machine, with no agent, takes its resident Card for the project (to serve PM Center).
    The board answers its completion by the Card alone, so no attach wait is needed."""

    async def step(line: Line, info: Mapping[str, Any], say: Callable[[str], None]) -> Mapping[str, Any]:
        config, label = _config_for(line, machine, say)
        _relay_running(line, machine, config, say)
        project_ref = str(info["project_ref"])
        host_id, profile = machine.resident_profile(config, project_ref)
        say("Asking the board to approve this machine…")
        result = await machine.authorize(
            config, join_id=line.join_id, machine_label=label, report=report_call(line, post=post),
            kind="resident", project_ref=project_ref, host_id=host_id,
            complete=lambda payload: machine.complete(config, profile, project_ref, payload))
        say("Approved. This machine is connected.")
        return {"joined": bool(result.get("joined")), "config": config}

    return step


SHARED_LOGIN = ("Other accounts use this machine too. Every account's agents here run as this machine's one login, "
                "so they can read each other's files on it.")


def approved_sentence(answer: Any) -> str:
    """The machine's last sentence once the board approved it, from register's answer. A machine joined from a
    project's own line works on that project at once, so the sentence names it ("Approved. This machine works
    on Showcase."). A board that sends no titles gets the count; a machine on no project is sent to the Resources pool."""
    answer = answer if isinstance(answer, Mapping) else {}
    projects = [p for p in (answer.get("projects") or []) if p]
    titles = [" ".join(str(t or "").split()) for t in (answer.get("project_titles") or [])]
    if not projects:
        return "Approved. This machine is on the board; choose its projects in the Resources pool."
    if len(titles) == len(projects) and all(titles):
        names = titles[0] if len(titles) == 1 else ", ".join(titles[:-1]) + " and " + titles[-1]
        return f"Approved. This machine works on {names}."
    return f"Approved. This machine is on the board and serves {len(projects)} project{'s' if len(projects) != 1 else ''}."


def machine_step(machine: Machine, *, post: PostJson = post_json, no_service: bool = False) -> Step:
    """W1174, the ``machine`` kind: this machine takes its own Card on the board (no project, no agent), approved by
    the person from the board, and ``machine.register`` closes the join. Which projects it serves is chosen on the
    board."""

    async def step(line: Line, info: Mapping[str, Any], say: Callable[[str], None]) -> Mapping[str, Any]:
        config, label = _config_for(line, machine, say)
        if not no_service:
            _relay_running(line, machine, config, say)
        _tmux_ready(machine, say, line.join)
        slot = await _another_person(line, machine, config)
        if not slot:
            say("Asking the board to approve this machine…")
            answered: dict[str, Any] = {}

            async def register_machine(payload: Mapping[str, Any]) -> Any:
                answer = await machine.register(config, str(payload.get("join_id") or ""))
                if isinstance(answer, Mapping):
                    answered.update(answer)
                return answer

            result = await machine.authorize(
                config, join_id=line.join_id, machine_label=label, report=report_call(line, post=post),
                kind="machine", complete=register_machine)
            say(approved_sentence(answered))
            return {"joined": bool(result.get("joined")), "config": config}
        # W1177: this machine is already on the board for another account; the line's account gets its own Card and row.
        say("This machine is already on the board for another account. Asking the board to add it for you too…")
        registered: dict[str, Any] = {}

        async def register_slot(payload: Mapping[str, Any]) -> Any:
            answer = await machine.register(config, str(payload.get("join_id") or ""), slot_host=slot)
            if isinstance(answer, Mapping):
                registered.update(answer)
            return answer

        try:
            result = await machine.authorize(
                config, join_id=line.join_id, machine_label=label, report=report_call(line, post=post),
                kind="machine", machine_slot=slot, complete=register_slot)
        except DomainError as exc:
            if exc.code == "work_machine_already_yours":
                await machine.withdraw_slot(config, slot)
                _log("refused", exc.code, line.join, step="machine")
                raise DomainError(exc.code, "You're already on this machine, so nothing changed.", status=409) from None
            raise
        # W1301 (the operator, 9 Dec 10:32:55Z: "its simply per account. you get in account and register the machine.
        # aftre that the machine is registered n your account."): the registration works at once, no other account
        # approves it. The shared login is told, and holds nothing (her 10:43:41Z: "yes i understand that if agents run
        # on the same machine they can read the files of each other. for sure").
        say(approved_sentence(registered))
        say(SHARED_LOGIN)
        _log("done", "", line.join, step="machine", another_person=True)
        return {"joined": bool(result.get("joined")), "config": config}

    return step


async def _another_person(line: Line, machine: Machine, config: str) -> str:
    """W1177: the host id for another person on this machine, or "" when this machine has no machine Card yet, or
    its Card was removed on the board (then the first person approves it again, as before).

    The first person's Card is only used here to ask the board whether it still stands; nothing of it is changed."""

    if not machine.machine_cards(config):
        return ""
    try:
        await machine.card_stands(config)   # a read only (machine.attachments.list): nothing of it is written
    except DomainError as exc:
        if exc.code == "work_machine_removed":
            return ""
        raise
    slot = machine.next_slot(config)
    _log("another_person", "", line.join, step="machine")
    return slot


# ---- the board's own address (W1174, KDCube W180) -------------------------------------------------------------------
# A person knows the address they open the board with, not its endpoint. KDCube answers
# GET /sites/<alias>/.well-known/application, before any sign-in, for a site that opts in
# (ui.main_view.site.discovery.mcp_endpoint), with the endpoint's path on the same origin.
ADDRESS_NOT_FOUND = "This board can't be found from its address yet. Paste the line from the board's Add a machine instead."
DEFAULT_SITE_ALIAS = "project-board"
DISCOVERY_PATH = "/sites/{alias}/.well-known/application"
_SITE_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_FETCH_LIMIT = 65536


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:   # a 3xx comes back as itself
        return None


def _fetch(method: str, url: str) -> tuple[int, Mapping[str, str], bytes]:
    """One request carrying no cookie or token (this opener has no cookie jar) and following no redirect."""

    body = b"{}" if method == "POST" else None
    request = urllib.request.Request(url, data=body, method=method,
                                     headers={"Accept": "application/json", "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=15) as reply:
            return int(reply.status), dict(reply.headers.items()), reply.read(_FETCH_LIMIT)
    except urllib.error.HTTPError as exc:
        return int(exc.code), dict((exc.headers or {}).items()), exc.read(_FETCH_LIMIT)


def _not_found(code: str, step: str) -> DomainError:
    _log("refused", code, "-", step=step)
    return DomainError(code, ADDRESS_NOT_FOUND, status=404)


def _endpoint_path(value: Any, origin: urllib.parse.SplitResult) -> str:
    """The endpoint's path from the answer, only as a path on the address's own origin."""

    text = str(value or "")
    parts = urllib.parse.urlsplit(text)
    if parts.scheme or parts.netloc:
        # An absolute value is followed only when it names the very origin the person gave (claude-e-main).
        if (parts.scheme, parts.netloc.lower()) != (origin.scheme, origin.netloc.lower()):
            raise _not_found("work_connect_board_address_mismatch", "discover")
        text = parts.path
    decoded = urllib.parse.unquote(text)
    if (not text.startswith("/") or "//" in text or "\\" in decoded or "?" in text or "#" in text
            or any(segment in ("..", ".") for segment in decoded.split("/"))):
        raise _not_found("work_connect_board_address_invalid", "discover")
    return text


def discover_endpoint(address: str, *, fetch: Callable[[str, str], tuple[int, Mapping[str, str], bytes]]) -> str:
    """The board's endpoint from the address a person opens it with: ``https://<host>`` or ``…/sites/<alias>/…``.

    Read from the platform's discovery route on that same origin, then checked: it must have the endpoint's shape and
    answer with its sign-in challenge before any approval link is shown."""

    parts = urllib.parse.urlsplit(str(address or "").strip())
    secure = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK)
    if not secure or not parts.hostname or "@" in parts.netloc:
        _log("refused", "work_connect_endpoint_invalid", "-", step="line")
        raise DomainError("work_connect_endpoint_invalid", LINE_INCOMPLETE, status=400)
    path = [segment for segment in parts.path.split("/") if segment]
    if not path:
        alias = DEFAULT_SITE_ALIAS
    elif path[0] == "sites" and len(path) > 1 and _SITE_ALIAS.match(path[1]):
        alias = path[1]
    else:
        _log("refused", "work_connect_endpoint_invalid", "-", step="line")
        raise DomainError("work_connect_endpoint_invalid", LINE_INCOMPLETE, status=400)
    origin = parts._replace(path="", query="", fragment="")
    base = urllib.parse.urlunsplit(origin)
    try:
        status, _headers, body = fetch("GET", base + DISCOVERY_PATH.format(alias=alias))
    except OSError:
        _log("refused", "work_connect_board_unreachable", "-", step="discover")
        raise DomainError("work_connect_board_unreachable", BOARD_UNREACHABLE, status=503) from None
    if status != 200:
        raise _not_found("work_connect_board_address_unsupported", "discover")
    try:
        answer = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _not_found("work_connect_board_address_invalid", "discover") from None
    if not isinstance(answer, Mapping):
        raise _not_found("work_connect_board_address_invalid", "discover")
    if answer.get("mcp_endpoint_path"):
        endpoint_path = _endpoint_path(answer.get("mcp_endpoint_path"), origin)
    else:   # the spec's earlier answer: the app's public base, and the board's endpoint under it
        endpoint_path = _endpoint_path(answer.get("public_base"), origin).rstrip("/") + "/mcp/problem_board"
    endpoint = base + endpoint_path
    if not _ENDPOINT.fullmatch(endpoint):
        raise _not_found("work_connect_board_address_invalid", "discover")
    try:
        status, headers, _body = fetch("POST", endpoint)
    except OSError:
        _log("refused", "work_connect_board_unreachable", "-", step="challenge")
        raise DomainError("work_connect_board_unreachable", BOARD_UNREACHABLE, status=503) from None
    challenge = {key.lower(): value for key, value in headers.items()}.get("www-authenticate", "")
    if status != 401 or not challenge:
        raise _not_found("work_connect_board_address_invalid", "challenge")
    _log("discovered", "", "-", step="discover")
    return endpoint


async def connect_machine(endpoint: str, *, machine: Machine, say: Callable[[str], None],
                          no_service: bool = False) -> dict[str, Any]:
    """W1174, terminal first: `pb connect <board>` with no line. Connection Hub's link and code are shown here, the
    person approves on their own device, and the machine registers with its new Card."""

    value = str(endpoint or "").strip()
    if not _ENDPOINT.fullmatch(value):
        value = discover_endpoint(value, fetch=machine.fetch)   # the address the person opens the board with
    match = _ENDPOINT.fullmatch(value)
    parts = urllib.parse.urlsplit(value) if match else None
    if parts is not None and parts.scheme == "http" and parts.hostname not in _LOOPBACK:
        match = None
    if match is None:
        _log("refused", "work_connect_endpoint_invalid", "-", step="line")
        raise DomainError("work_connect_endpoint_invalid", LINE_INCOMPLETE, status=400)
    line = Line(endpoint=value.rstrip("/"), public_base=match.group("base"), join_id="")
    config, label = _config_for(line, machine, say)
    if not no_service:
        _relay_running(line, machine, config, say)
    _tmux_ready(machine, say, "-")
    def announce() -> None:   # only when a link will come: a Card this machine holds is reused without one
        say("Approve this machine on your own device: open the link below and enter the code.")

    card = await machine.authorize_machine(config, announce=announce)
    try:
        answer = await machine.register(config, "")
    except DomainError as exc:
        if exc.code != "work_machine_removed" or card.get("action") != "already_authorized":
            raise
        # W1174 walk: removed on the board, so the old Card can't bring it back; a new approval does, as the
        # Remove dialog promises.
        say("This machine was removed from the board, so it needs a new approval.")
        await machine.authorize_machine(config, announce=announce, replace_card=True)
        answer = await machine.register(config, "")
    say(approved_sentence(answer))
    _log("done", "", "-", step="machine")
    return {"joined": True, "config": config, "kind": "machine"}


# --- this machine ------------------------------------------------------------------------------------------------

def _pb_command() -> list[str]:
    """The pb that is running now, so setup and enrollment run in the same release as this command."""

    import os
    import shutil
    import sys

    invoked = sys.argv[0] if sys.argv and os.path.basename(sys.argv[0]) == "pb" else ""
    return [invoked or shutil.which("pb") or "pb"]


def run_pb(*args: str) -> Mapping[str, Any]:
    """One pb command's result; its refusal raised with its own code and sentence."""

    import subprocess

    done = subprocess.run([*_pb_command(), "--format", "json", *args], capture_output=True, text=True, timeout=900)
    # pb's JSON output: the success envelope on stdout, a refusal's on stderr.
    for stream in (done.stdout, done.stderr):
        try:
            envelope = json.loads(stream or "null")
        except ValueError:
            continue
        if isinstance(envelope, Mapping) and envelope.get("ok") is True:
            return dict(envelope.get("result") or {})
        if isinstance(envelope, Mapping) and isinstance(envelope.get("error"), Mapping):
            error = envelope["error"]
            raise DomainError(str(error.get("code") or "work_connect_step_failed"),
                              str(error.get("message") or "A setup step on this machine failed."),
                              status=int(error.get("status") or 409))
    _log("failed", "work_connect_step_failed", "-", step=args[0] if args else "-", exit=done.returncode)
    raise DomainError("work_connect_step_failed", "A setup step on this machine failed. Run the line again.",
                      status=500)


def friendly_hostname(*, system: Callable[[], str] | None = None, read: Callable[[str], str] | None = None,
                      run: Callable[[list[str]], str] | None = None) -> str:
    """The name a person gave this machine, where the system keeps one; else its host name (W1174 walk).

    macOS keeps it as the Computer Name, Linux as PRETTY_HOSTNAME in /etc/machine-info. Every probe is bounded and a
    failure falls back to the host name."""

    import socket
    import subprocess

    def _read(path: str) -> str:
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read()
        except OSError:
            return ""

    def _run(command: list[str]) -> str:
        try:
            return subprocess.run(command, capture_output=True, text=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    name = ""
    kind = (system or platform.system)()
    if kind == "Darwin":
        name = (run or _run)(["scutil", "--get", "ComputerName"]).strip()
    elif kind == "Linux":
        for row in (read or _read)("/etc/machine-info").splitlines():
            key, _, value = row.partition("=")
            if key.strip() == "PRETTY_HOSTNAME":
                name = value.strip().strip('"').strip("'")
    if not name:
        name = socket.gethostname()
        name = name[:-6] if name.endswith(".local") else name
    return " ".join(name.split())[:80]


def local_machine() -> Machine:
    import socket
    from types import SimpleNamespace

    from .agent_session import resolve_agent_session
    from .first_run import configured_targets
    from .host_config import HostRelayConfig
    from .join import JOIN_COMPLETE_ACTION, authorize_with_join
    from .relay_resident import resident_profile_name

    def channel_profile(config: str) -> str:
        identity = resolve_agent_session()
        host = HostRelayConfig.load(config)
        channel = next((item for item in host.workers if item.worker_name == identity.worker_name), None)
        if channel is None:
            raise DomainError("work_relay_worker_not_enrolled", "This agent session did not enroll on this machine.",
                              status=409)
        return str(channel.profile)

    def resident_profile(config: str, project_ref: str) -> tuple[str, str]:
        host = HostRelayConfig.load(config)
        return str(host.host_id), resident_profile_name(host.host_id, host.profile_scope, project_ref)

    async def complete(config: str, profile: str, project_ref: str, payload: Mapping[str, Any]) -> Any:
        from .cli import _coordinate_direct  # lazy: cli imports this module

        return await _coordinate_direct(config=HostRelayConfig.load(config), channel=SimpleNamespace(profile=profile),
                                        action=JOIN_COMPLETE_ACTION, object_ref=project_ref, payload=dict(payload))

    def hostname() -> str:
        return friendly_hostname()

    def release_version() -> str:
        from .source_control import installed_release_source

        try:
            source = installed_release_source()
        except DomainError:
            return ""
        # A pb inside a managed release names its release id; only a plain released install needs one activated.
        if str(source.get("mode") or "") != "released" or source.get("release_id"):
            return ""
        return str(source.get("version") or "")

    async def register(config: str, join_id: str, slot_host: str = "") -> Mapping[str, Any]:
        from .machine import register as machine_register

        return await machine_register(config, join_id=join_id, slot_host=slot_host)

    def machine_cards(config: str) -> list[Mapping[str, str]]:
        from .machine import cards

        return cards(config)

    def next_slot(config: str) -> str:
        from .machine import next_slot as slot_for

        return slot_for(config, HostRelayConfig.load(config).host_id)

    async def card_stands(config: str) -> Any:
        from .machine import attachments as machine_attachments

        return await machine_attachments(config)

    async def withdraw_slot(config: str, slot: str) -> None:
        from .machine import withdraw_machine_profile

        await withdraw_machine_profile(config, slot_host=slot)

    async def authorize_machine(config: str, *, announce: Callable[[], None] | None = None,
                                replace_card: bool = False) -> Mapping[str, Any]:
        from .machine import authorize_machine_profile

        return await authorize_machine_profile(config, device=True, announce=announce, replace_card=replace_card)

    return Machine(pb=run_pb, targets=configured_targets, channel_profile=channel_profile,
                   authorize=authorize_with_join, complete=complete, session=resolve_agent_session,
                   hostname=hostname, resident_profile=resident_profile, release_version=release_version,
                   register=register, authorize_machine=authorize_machine,
                   machine_cards=machine_cards, next_slot=next_slot, withdraw_slot=withdraw_slot,
                   card_stands=card_stands,
                   password_store=_local_password_store, system=platform.system)


def _local_password_store() -> tuple[bool, str]:
    from .prerequisites import _keyring_state  # noqa: PLC0415 - the same bounded probe pb status uses

    return _keyring_state()


STORE_LOCKED = ("This machine's password store is locked, so Project Board can't keep this machine's approval safely "
                "yet. Unlock it (log in on the machine's own screen, or unlock Login in Passwords and Keys), then paste "
                "the line again. On a machine you reach over ssh, pb status shows how to unlock it there.")
STORE_MISSING = ("This machine has no password store, which Project Board needs to keep this machine's approval safely. "
                 "Install one (for example gnome-keyring, or turn on KeePassXC's Secret Service), log out and in "
                 "again, then paste the line again.")
STORE_MAC = "The login keychain is locked. Unlock it (sign in to this account on the Mac), then paste the line again."


def _password_store_ready(machine: Machine) -> None:
    """W1174 walk: the approval link is shown only when this machine can keep the Card it brings."""

    usable, detail = machine.password_store()
    if usable:
        return
    text = str(detail or "")
    if machine.system() == "Darwin":
        code, sentence = "work_connect_password_store_locked", STORE_MAC
    elif "locked" in text or "does not answer" in text or "no default store" in text:
        code, sentence = "work_connect_password_store_locked", STORE_LOCKED
    else:
        code, sentence = "work_connect_password_store_missing", STORE_MISSING
    _log("refused", code, "-", step="password_store")
    raise DomainError(code, sentence, status=409)


def connect_command(endpoint: str, join_id: str = "", *, machine: Machine | None = None, out: Any = None,
                    post: PostJson = post_json, stdin: Any = None, no_service: bool = False) -> int:
    """`pb connect`: plain progress lines for the person, then one sentence; exit 0 when joined.

    With ``endpoint`` "-" the line is read from standard input (``stdin`` in tests) and ``join_id`` must be empty.
    """

    stream = out or sys.stderr

    def say(text: str) -> None:
        stream.write(text + "\n")
        stream.flush()

    # The person's own terminal (no `out` given): log lines go to a file, the sentences stay on the line.
    root, level = logging.getLogger(), logging.getLogger().level
    handler = _log_to_file() if out is None else None
    try:
        return _connect_command(endpoint, join_id, machine=machine, say=say, post=post, stdin=stdin, no_service=no_service)
    finally:
        if handler is not None:
            root.removeHandler(handler)
            handler.close()
            root.setLevel(level)


def _log_to_file() -> logging.Handler:
    """W1174 walk: every outcome is logged, and only the sentences reach the person's terminal.

    Log lines (codes, the device poll's "not approved yet" answers) go to an owner-only file under the client's own
    folder. With no file, they go nowhere visible rather than onto the person's line."""

    from .host_config import client_runtime_root

    root = logging.getLogger()
    try:
        folder = client_runtime_root() / "problem-board" / "logs"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(folder, 0o700)  # mkdir's mode does not tighten a folder that already exists
        path = folder / CONNECT_LOG
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.close(descriptor)
        # Bounded: one run is a few dozen lines, so 1 MB with one older copy keeps many runs and never grows.
        handler: logging.Handler = logging.handlers.RotatingFileHandler(path, maxBytes=CONNECT_LOG_BYTES,
                                                                         backupCount=1, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    except OSError:
        handler = logging.NullHandler()
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    return handler


def _connect_command(endpoint: str, join_id: str, *, machine: Machine | None, say: Callable[[str], None],
                     post: PostJson, stdin: Any, no_service: bool) -> int:
    try:
        if str(endpoint or "").strip() == STDIN:
            if str(join_id or "").strip():
                _log("refused", "work_connect_line_incomplete", "-", step="stdin")
                raise DomainError("work_connect_line_incomplete", LINE_INCOMPLETE, status=400)
            try:
                endpoint, join_id = line_from_text(read_stdin_line(stdin))
            except EOFError:
                endpoint, join_id = line_from_text("")
        place = machine or local_machine()
        _password_store_ready(place)
        if not str(join_id or "").strip():
            # A board address alone connects this machine on its own Card.
            result = asyncio.run(connect_machine(endpoint, machine=place, say=say, no_service=no_service))
        else:
            line = read_line(endpoint, join_id)
            steps = {"worker": worker_step(place, post=post), "resident": resident_step(place, post=post),
                     "machine": machine_step(place, post=post, no_service=no_service)}
            result = asyncio.run(connect(line, steps=steps, say=say, post=post, machine_only=no_service))
        if no_service and result.get("joined"):
            command = shlex.join([*_pb_command(), "relay", "--config", str(result["config"])])
            say(f"Start the relay in the foreground: {command}")
    except DomainError as exc:
        say(DEVICE_STEP.get(exc.code, str(exc)))
        return 1
    except KeyboardInterrupt:
        say("Stopped. Nothing was joined; copy a new line from the board to try again.")
        return 130
    return 0


__all__ = ["STDIN", "Line", "Machine", "connect", "connect_command", "line_from_text", "local_machine", "post_json",
           "public_call", "read_line", "read_stdin_line",
           "report_call", "resident_step", "run_pb", "worker_step"]
