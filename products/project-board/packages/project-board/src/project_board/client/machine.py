"""W1174: this machine's own Card on the board, and the commands that use it.

A person's machine joins the board once, with no project: its **machine Card** (the board's ``machine`` authorization
profile, scope ``work:profile:machine``) is approved by the person on Connection Hub's device page, and the machine
then registers itself with ``machine.register``. The board makes the machine row, owned by the Card's user. Which
projects the machine serves is the person's choice on the board (the Resources pool); from the terminal, the machine
can only ask (``machine.attach.request``), and the person confirms on the board.

Two ways in, both through `pb connect`:

* **terminal first,** ``pb connect <board>``: the device flow prints Connection Hub's link and code here, the person
  approves, and the machine registers;
* **board first,** ``pb connect <board> <join id>`` with a line from the board's "Add a machine": the prompt goes to
  the board (``project_join_report``) as for agents, and ``machine.register`` closes the join.

The Card's operations are on ``work:machine:self``: ``machine.register``, ``machine.attachments.list`` and
``machine.attach.request``; the board's live gate decides each. The machine Card is a multi-resource Card on the
board's endpoint, like the resident Card: no project is part of it, and the board decides every project call.

Every outcome is logged with its code; the Card's credential never leaves Connection Hub's native custody, and no
join id or device code is printed or logged here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit

from ..contract.errors import DomainError

logger = logging.getLogger("project_board.relay.machine")

MACHINE_SCOPE = "work:profile:machine"
MACHINE_OBJECT = "work:machine:self"
REGISTER_ACTION = "machine.register"
ATTACHMENTS_ACTION = "machine.attachments.list"
ATTACH_ACTION = "machine.attach.request"
RECORD_FILENAME = "machine.json"
RECORD_SCHEMA = "problem-board.machine.v1"
NOT_CONNECTED = "This machine isn't connected to the board yet. Run pb connect with the board's address first."

# (config, profile, action, object_ref, payload) -> the board's answer; raises DomainError with the board's code.
Coordinate = Callable[[Any, str, str, str, Mapping[str, Any]], Awaitable[Any]]


def _log(outcome: str, code: str, **fields: Any) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items())
    (logger.info if not code else logger.warning)("Problem Board machine outcome=%s code=%s%s", outcome, code or "-",
                                                  extra)


def machine_profile_name(host_id: str, profile_scope: str) -> str:
    digest = hashlib.sha256(f"{host_id}\0{profile_scope}\0machine".encode("utf-8")).hexdigest()[:12]
    return f"problem-board-machine-{digest}"


def machine_client_metadata(config: Any) -> dict[str, Any]:
    """Public correlation facts only: Connection Hub shows them on its device page and never treats them as authority.
    ``kdcube_machine_label`` is how the approval page names the machine."""

    return {
        "kdcube_app_id": config.bundle_id,
        "kdcube_credential_use": "multi_resource",
        "kdcube_target_id": config.target_id,
        "kdcube_machine_id": config.host_id,
        "kdcube_machine_label": config.host_label,
        "kdcube_relay_id": config.relay_id,
        "kdcube_authorization_profile": "machine",
    }


def machine_client_name(config: Any) -> str:
    """The name Connection Hub shows for this machine's Card: the machine's own name (W1174 walk: not an id, and no
    product suffix)."""

    return str(config.host_label or config.host_id)


# --- the record beside the host config --------------------------------------------------------------------------

def record_path(config_path: str | Path) -> Path:
    return Path(config_path).expanduser().resolve().parent / RECORD_FILENAME


def read_record(config_path: str | Path) -> dict[str, Any]:
    """This machine's Card record, or {} when the machine has none."""

    path = record_path(config_path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        _log("refused", "work_machine_record_unreadable", step="record")
        raise DomainError("work_machine_record_unreadable",
                          "This machine's board record can't be read. Run pb connect with the board's address again.",
                          status=409) from None
    if not isinstance(value, dict) or value.get("schema") != RECORD_SCHEMA or not value.get("profile"):
        _log("refused", "work_machine_record_unreadable", step="record")
        raise DomainError("work_machine_record_unreadable",
                          "This machine's board record can't be read. Run pb connect with the board's address again.",
                          status=409)
    return value


def write_record(config_path: str | Path, **fields: Any) -> dict[str, Any]:
    """Write the record owner-only, atomically, keeping fields an earlier write set."""

    path = record_path(config_path)
    current: dict[str, Any] = {}
    try:
        current = read_record(config_path)
    except DomainError:
        current = {}
    value = {**current, **{k: v for k, v in fields.items() if v is not None}, "schema": RECORD_SCHEMA}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".machine.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True, indent=2)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return value


# --- the machine Card ---------------------------------------------------------------------------------------------

async def authorize_machine_profile(
    config_path: str | Path,
    *,
    wait_seconds: float = 600.0,
    device: bool = True,
    device_presenter: Any = None,
    replace_card: bool = False,
    announce: Any = None,
) -> dict[str, Any]:
    """This machine's Card, approved by the person on Connection Hub's device page.

    With ``device_presenter`` the device prompt goes there (the board, for a board-first join); without it the link
    and code are printed here (terminal first). A Card this machine already holds and can prove is reused, unless
    ``replace_card``: the board removed the machine, so that Card is revoked and retired and a new one is approved.
    ``announce`` is called just before a new approval starts, so nothing promises a link that won't come.
    """

    from .host_config import HostRelayConfig

    path = Path(config_path).expanduser().resolve()
    config = HostRelayConfig.load(path)
    try:
        from connection_hub.caller.paths import StatePaths
        from connection_hub.caller.services import build_caller_services
    except ImportError as exc:
        raise DomainError("connection_hub_client_not_installed",
                          "The Project Board host command requires the connection-hub[client] package.",
                          status=500) from exc
    paths = (StatePaths(config.connection_hub_state_root) if config.connection_hub_state_root is not None
             else StatePaths.default())
    services = build_caller_services(paths=paths)
    profile_name = machine_profile_name(config.host_id, config.profile_scope)
    existing = services.profiles.get(profile_name)
    if existing is not None and replace_card:
        # W1174 walk: the Remove dialog promises a new approval on this machine; the removed Card can't come back.
        try:
            await services.profile_service.disconnect(profile_name)
        except Exception as exc:  # noqa: BLE001 - named, never the credential
            _log("refused", "work_machine_card_replace_failed", step="card",
                 cause=str(getattr(exc, "code", "") or type(exc).__name__))
            raise DomainError(
                "work_machine_card_replace_failed",
                "This machine was removed from the board, and its old approval couldn't be withdrawn here. "
                "Run the same line again in a minute.", status=409, details={"profile": profile_name}) from exc
        _log("retired", "work_machine_removed", step="card")
        existing = None
    if existing is not None:
        if existing.endpoint.rstrip("/") != config.endpoint.rstrip("/"):
            _log("refused", "work_relay_profile_endpoint_mismatch", step="card")
            raise DomainError("work_relay_profile_endpoint_mismatch",
                              "This machine's Card points at a different board.", status=409,
                              details={"profile": profile_name})
        try:
            await services.profile_service.probe_profile(profile_name)
        except Exception as exc:  # noqa: BLE001 - named, never the credential
            _log("refused", "work_machine_reauthorization_required", step="card",
                 cause=str(getattr(exc, "code", "") or type(exc).__name__))
            raise DomainError(
                "work_machine_reauthorization_required",
                "This machine's Card could not be proved. Remove the machine on the board, then run pb connect again.",
                status=409, details={"profile": profile_name}) from exc
        write_record(path, profile=profile_name, host_id=config.host_id)
        _log("reused", "", step="card")
        return {"action": "already_authorized", "profile": profile_name, "access_id": existing.access_id}
    oauth = services.oauth_profile_sessions
    if oauth is None:
        raise DomainError("oauth_profiles_unavailable",
                          "OAuth-backed caller profiles are unavailable in this process.", status=500)
    options: dict[str, Any] = {}
    if device:
        options["device"] = True
        if device_presenter is not None:
            options["device_presenter"] = device_presenter
        else:
            from .authorization import _device_authorization_presenter
            options["device_presenter"] = _device_authorization_presenter
    if callable(announce):
        announce()
    try:
        result = await oauth.authorize(
            name=profile_name,
            endpoint=config.endpoint,
            scope=MACHINE_SCOPE,
            client_name=machine_client_name(config),
            client_metadata=machine_client_metadata(config),
            timeout_seconds=max(30.0, min(float(wait_seconds), 1800.0)),
            **options,
        )
    except Exception as exc:
        from .authorization import _connection_hub_error
        failure = _connection_hub_error(exc)
        _log("failed", str(getattr(failure, "code", "") or type(exc).__name__), step="card")
        raise failure from exc
    write_record(path, profile=profile_name, host_id=config.host_id)
    access_id = str(result.profile.access_id or "")
    _log("authorized", "", step="card")
    return {"action": "authorized", "profile": profile_name, "access_id": access_id}


# --- the board calls ----------------------------------------------------------------------------------------------

async def _coordinate(config: Any, profile: str, action: str, object_ref: str, payload: Mapping[str, Any]) -> Any:
    from .cli import _coordinate_direct  # lazy: cli imports this module

    return await _coordinate_direct(config=config, channel=SimpleNamespace(profile=profile), action=action,
                                    object_ref=object_ref, payload=dict(payload))


def _answer(response: Any, action: str) -> dict[str, Any]:
    """The operation's own answer: the board's governed envelope carries it under "object" (W1174 walk: reading the
    envelope itself left every machine serving no project); an older wrapper used "result"; a bare answer is used as
    it is."""

    if not isinstance(response, Mapping):
        return {}
    answer: Mapping[str, Any] = response
    if isinstance(answer.get("result"), Mapping):
        answer = answer["result"]
    if isinstance(answer.get("object"), Mapping) and ("ok" in answer or "operation" in answer):
        answer = answer["object"]
    return dict(answer)


async def call(config_path: str | Path, action: str, payload: Mapping[str, Any], *,
               coordinate: Coordinate | None = None, profile: str = "") -> dict[str, Any]:
    """One governed call with this machine's Card on ``work:machine:self``; the board's refusal raised with its code."""

    from .host_config import HostRelayConfig

    config = HostRelayConfig.load(Path(config_path).expanduser().resolve())
    card = profile or str(read_record(config_path).get("profile") or "")
    if not card:
        _log("refused", "work_machine_not_connected", step=action)
        raise DomainError("work_machine_not_connected", NOT_CONNECTED, status=409)
    try:
        response = await (coordinate or _coordinate)(config, card, action, MACHINE_OBJECT, payload)
    except DomainError as exc:
        _log("refused", exc.code, step=action)
        raise
    _log("done", "", step=action)
    return _answer(response, action)


async def register(config_path: str | Path, *, join_id: str = "", coordinate: Coordinate | None = None,
                   profile: str = "") -> dict[str, Any]:
    """``machine.register``: the board makes or updates this machine's row; a join id closes a board-first join."""

    from .host_config import HostRelayConfig

    config = HostRelayConfig.load(Path(config_path).expanduser().resolve())
    payload: dict[str, Any] = {"host_id": config.host_id, "host_label": config.host_label or config.host_id}
    if join_id:
        payload["join_id"] = join_id
    answer = await call(config_path, REGISTER_ACTION, payload, coordinate=coordinate, profile=profile)
    write_record(config_path, registered_at=str((answer.get("machine") or {}).get("registered_at")
                                               or datetime.now(timezone.utc).isoformat()))
    return answer


def board_address(endpoint: str) -> str:
    """The board's own address (its origin), which a board-relative path from the board is joined to."""

    parts = urlsplit(str(endpoint or ""))
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


async def attachments(config_path: str | Path, *, coordinate: Coordinate | None = None) -> dict[str, Any]:
    return await call(config_path, ATTACHMENTS_ACTION, {}, coordinate=coordinate)


async def attach_request(config_path: str | Path, project_ref: str, *,
                         coordinate: Coordinate | None = None) -> dict[str, Any]:
    """Ask to serve a project; only the machine's owner confirms it on the board. Returns the link they open."""

    from .host_config import HostRelayConfig

    project = str(project_ref or "").strip()
    if not project.startswith("work:project:"):
        _log("refused", "work_machine_project_invalid", step=ATTACH_ACTION)
        raise DomainError("work_machine_project_invalid", "Name the project as work:project:<id>.", status=400)
    answer = await call(config_path, ATTACH_ACTION, {"project_ref": project}, coordinate=coordinate)
    config = HostRelayConfig.load(Path(config_path).expanduser().resolve())
    return {**answer, "confirm_link": confirm_link(answer, config.endpoint)}


def confirm_link(answer: Mapping[str, Any], endpoint: str) -> str:
    """The link the owner opens: the board's own absolute ``confirm_url`` (on the endpoint's origin only) when it sends
    one, else its board-relative
    ``confirm_path`` (a path or a query such as ``?machine_request=<token>``) joined to the board's origin. Only an
    https link (or plain http to this machine itself) is printed."""

    url = str(answer.get("confirm_url") or "").strip()
    if url and board_address(url) != board_address(endpoint):
        # The terminal never prints a link to another site than the board's own.
        _log("refused", "work_machine_confirm_link_invalid", step=ATTACH_ACTION)
        return ""
    if not url:
        path = str(answer.get("confirm_path") or "").strip()
        if not path:
            return ""
        base = board_address(endpoint)
        url = base + (path if path.startswith(("/", "?")) else "/" + path)
        if path.startswith("?"):
            url = base + "/" + path
    parts = urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        _log("refused", "work_machine_confirm_link_invalid", step=ATTACH_ACTION)
        return ""
    return url


# --- presence: the relay reads its attachments at least once a minute -----------------------------------------------

PRESENCE_SECONDS = 50.0   # the board shows a machine On while it has read its attachments within 180 s


class Presence:
    """Keeps this machine On in the board's Resources pool: the relay reads ``machine.attachments.list`` with the
    machine Card about once a minute, off the relay's cycle (a slow board never holds the cycle). A machine with no
    machine Card does nothing. The last answer is kept for the relay; every outcome is logged with its code, and a
    repeated failure is logged once until it recovers."""

    def __init__(self, *, clock: Callable[[], float] | None = None,
                 on_answer: Callable[[Any, str, Mapping[str, Any]], None] | None = None) -> None:
        import time

        self._clock = clock or time.monotonic
        # W1177: the relay hands the answer's agent_requests to the machine's agent runner.
        self._on_answer = on_answer
        self._last = float("-inf")
        self._task: Any = None
        self._failing = ""
        self.projects: list[str] = []

    def tick(self, host: Any, config_path: str | Path, call: Callable[..., Awaitable[Any]]) -> Any:
        """Start one read when it is due and none is running; returns the started task, or None."""

        import asyncio

        if self._task is not None and not self._task.done():
            return None
        if self._clock() - self._last < PRESENCE_SECONDS:
            return None
        try:
            record = read_record(config_path)
        except DomainError:
            return None
        profile = str(record.get("profile") or "")
        if not profile:
            return None
        self._last = self._clock()
        self._task = asyncio.get_running_loop().create_task(self._read(host, profile, call))
        return self._task

    async def _read(self, host: Any, profile: str, call: Callable[..., Awaitable[Any]]) -> None:
        try:
            answer = _answer(await call(host, SimpleNamespace(profile=profile), ATTACHMENTS_ACTION, MACHINE_OBJECT, {}),
                             ATTACHMENTS_ACTION)
        except Exception as exc:  # noqa: BLE001 - every outcome is logged; the next tick tries again
            code = str(getattr(exc, "code", "") or type(exc).__name__)
            if code != self._failing:
                _log("failed", code, step="presence")
            self._failing = code
            return
        self.projects = [str(p.get("project_ref") or "") for p in (answer.get("projects") or [])
                         if isinstance(p, Mapping) and p.get("project_ref")]
        if self._failing:
            _log("recovered", "", step="presence", was=self._failing)
        self._failing = ""
        if self._on_answer is not None:
            try:
                self._on_answer(host, profile, answer)
            except Exception as exc:  # noqa: BLE001 - presence never stops for the runner
                _log("failed", str(getattr(exc, "code", "") or type(exc).__name__), step="agent_requests")

    async def aclose(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()


# --- the terminal commands ----------------------------------------------------------------------------------------

def config_for(config: str = "", *, targets: Callable[[], list[Mapping[str, Any]]] | None = None) -> str:
    """The host config to use: the one named, else the only one on this machine."""

    if config:
        return config
    from .first_run import configured_targets

    readable = [t for t in (targets or configured_targets)() if t.get("readable")]
    if len(readable) == 1:
        return str(readable[0]["config"])
    if not readable:
        _log("refused", "work_machine_not_connected", step="config")
        raise DomainError("work_machine_not_connected", NOT_CONNECTED, status=409)
    _log("refused", "work_machine_config_ambiguous", step="config", boards=len(readable))
    raise DomainError("work_machine_config_ambiguous",
                      "This machine is connected to more than one board. Name one with --config.", status=409)


def machines_text(answer: Mapping[str, Any], label: str) -> str:
    projects = [p for p in (answer.get("projects") or []) if isinstance(p, Mapping)]
    if not projects:
        return f"{label} is connected to the board and serves no project yet. Attach it to a project on the board."
    lines = [f"{label} serves {len(projects)} project{'s' if len(projects) != 1 else ''}:"]
    # The project's name for the person; its reference only when the board sent no name (pb machines --format json).
    lines += [f"  {p.get('title') or p.get('project_ref')}" for p in projects]
    return "\n".join(lines)


def machines_command(config: str = "", *, attach: str = "", out: Any = None,
                     coordinate: Coordinate | None = None, as_json: bool = False) -> int:
    """`pb machines` (and `pb machine projects`): what this machine serves; with ``attach``, ask to serve a project."""

    import asyncio

    from .host_config import HostRelayConfig

    stream = out or sys.stdout

    def say(text: str) -> None:
        stream.write(text + "\n")
        stream.flush()

    try:
        path = config_for(config)
        host = HostRelayConfig.load(Path(path).expanduser().resolve())
        label = host.host_label or host.host_id
        if attach:
            answer = asyncio.run(attach_request(path, attach, coordinate=coordinate))
            link = answer.get("confirm_link") or ""
            say(f"Asked to serve {attach}. Open this link on the board to confirm it:\n  {link}" if link
                else f"Asked to serve {attach}. Confirm it on the board.")
            return 0
        answer = asyncio.run(attachments(path, coordinate=coordinate))
        if as_json:
            say(json.dumps({"ok": True, "machine": {"host_id": host.host_id, "label": label},
                            "projects": answer.get("projects") or []}, sort_keys=True, default=str))
            return 0
        say(machines_text(answer, label))
    except DomainError as exc:
        say(str(exc))
        return 1
    return 0


__all__ = [
    "ATTACHMENTS_ACTION", "ATTACH_ACTION", "MACHINE_OBJECT", "confirm_link", "MACHINE_SCOPE", "REGISTER_ACTION", "attach_request",
    "attachments", "authorize_machine_profile", "board_address", "call", "config_for", "machine_client_metadata",
    "machine_profile_name", "machines_command", "machines_text", "Presence", "read_record", "register", "write_record",
]
