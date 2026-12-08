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
import re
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
# W1177, one machine with many users: each other person on this machine has their own machine Card, kept in a file of
# its own, so the first person's record is never rewritten.
USERS_FILENAME = "machine-users.json"
USERS_SCHEMA = "problem-board.machine-users.v1"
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


def users_path(config_path: str | Path) -> Path:
    return Path(config_path).expanduser().resolve().parent / USERS_FILENAME


def read_users(config_path: str | Path) -> list[dict[str, str]]:
    """The other people's machine Cards on this machine (W1177): ``{profile, host_id}`` each; [] when none."""

    path = users_path(config_path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        _log("refused", "work_machine_record_unreadable", step="users")
        raise DomainError("work_machine_record_unreadable",
                          "This machine's board record can't be read. Run pb connect with the board's address again.",
                          status=409) from None
    if not isinstance(value, dict) or value.get("schema") != USERS_SCHEMA or not isinstance(value.get("users"), list):
        _log("refused", "work_machine_record_unreadable", step="users")
        raise DomainError("work_machine_record_unreadable",
                          "This machine's board record can't be read. Run pb connect with the board's address again.",
                          status=409)
    return [{"profile": str(u.get("profile") or ""), "host_id": str(u.get("host_id") or "")}
            for u in value["users"] if isinstance(u, dict) and u.get("profile") and u.get("host_id")]


def _write_users(config_path: str | Path, users: list[dict[str, str]]) -> None:
    path = users_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".machine-users.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"schema": USERS_SCHEMA, "users": users}, handle, sort_keys=True, indent=2)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def add_user(config_path: str | Path, *, profile: str, host_id: str) -> None:
    users = [u for u in read_users(config_path) if u["host_id"] != host_id and u["profile"] != profile]
    _write_users(config_path, [*users, {"profile": profile, "host_id": host_id}])


def remove_user(config_path: str | Path, *, host_id: str) -> None:
    users = read_users(config_path)
    if any(u["host_id"] == host_id for u in users):
        _write_users(config_path, [u for u in users if u["host_id"] != host_id])


def cards(config_path: str | Path) -> list[dict[str, str]]:
    """Every machine Card on this machine, the first person's first: ``{profile, host_id}`` each (W1177)."""

    record = read_record(config_path)
    first = str(record.get("profile") or "")
    out = [{"profile": first, "host_id": str(record.get("host_id") or "")}] if first else []
    try:
        return out + read_users(config_path)
    except DomainError:
        return out   # the other people's file is unreadable: the first person's Card still works


def next_slot(config_path: str | Path, host_id: str) -> str:
    """The host id for the next other person on this machine: ``<machine>-<n>``, n from 2, never one already used."""

    taken = {u["host_id"] for u in read_users(config_path)}
    n = 2
    while f"{host_id}-{n}" in taken:
        n += 1
    return f"{host_id}-{n}"[:63]


# --- the machine Card ---------------------------------------------------------------------------------------------

async def authorize_machine_profile(
    config_path: str | Path,
    *,
    wait_seconds: float = 600.0,
    device: bool = True,
    device_presenter: Any = None,
    replace_card: bool = False,
    announce: Any = None,
    slot_host: str = "",
) -> dict[str, Any]:
    """This machine's Card, approved by the person on Connection Hub's device page.

    With ``device_presenter`` the device prompt goes there (the board, for a board-first join); without it the link
    and code are printed here (terminal first). A Card this machine already holds and can prove is reused, unless
    ``replace_card``: the board removed the machine, so that Card is revoked and retired and a new one is approved.
    ``announce`` is called just before a new approval starts, so nothing promises a link that won't come.

    With ``slot_host`` (W1177) this is another person's own Card on a machine that already has one: a new Card under
    that host id, kept in the other people's file. The first person's Card and record are never read for it or
    changed.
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
    profile_name = machine_profile_name(slot_host or config.host_id, config.profile_scope)
    existing = services.profiles.get(profile_name)
    if slot_host and existing is not None:
        # a slot's Card left from an earlier try is never someone's now: withdraw it, so this approval is the person's
        await services.profile_service.disconnect(profile_name)
        _log("retired", "work_machine_slot_stale", step="card")
        existing = None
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
    if slot_host:
        add_user(path, profile=profile_name, host_id=slot_host)
    else:
        write_record(path, profile=profile_name, host_id=config.host_id)
    access_id = str(result.profile.access_id or "")
    _log("authorized", "", step="card")
    return {"action": "authorized", "profile": profile_name, "access_id": access_id}


# W1177 decision B (the operator, 7 Dec 2026 about 11:20Z: "B"): a machine Card that lacks a newer machine operation is
# updated by the person, once, from the board. The new Card is approved under a new profile name next to the old one,
# proven with machine.register, and only then does it replace the old one (claude-e-main's point 1: never lose the old
# Card first). The device prompt's link and code go only to the presenter the relay gives, never to a file or a log.
ACCESS_UPDATE_DECLINED = "work_machine_access_update_declined"
ACCESS_UPDATE_EXPIRED = "work_machine_access_update_expired"
ACCESS_UPDATE_FAILED = "work_machine_access_update_failed"
_ACCESS_UPDATE_CODES = {"oauth_device_access_denied": ACCESS_UPDATE_DECLINED,
                        "oauth_device_expired": ACCESS_UPDATE_EXPIRED}
# An access update's profile name: the base name, then .u<UTC time> (only that exact suffix is ever cut or swept;
# claude-e-main's review of #1284: a plain split would also cut a name like mac.user1).
_UPDATE_SUFFIX = re.compile(r"\.u\d{14}$")


def _caller_services(config: Any) -> Any:
    from connection_hub.caller.paths import StatePaths
    from connection_hub.caller.services import build_caller_services

    paths = (StatePaths(config.connection_hub_state_root) if config.connection_hub_state_root is not None
             else StatePaths.default())
    return build_caller_services(paths=paths)


async def approve_access_update(config_path: str | Path, *, profile: str, presenter: Any,
                                wait_seconds: float = 900.0) -> dict[str, Any]:
    """A new Card for this machine Card's person, approved on their device, under a new profile name; the old Card is
    not touched. Refuses with work_machine_access_update_declined, _expired or _failed."""

    import asyncio

    from .host_config import HostRelayConfig

    config = HostRelayConfig.load(Path(config_path).expanduser().resolve())
    services = _caller_services(config)
    oauth = services.oauth_profile_sessions
    if oauth is None or not profile:
        raise DomainError(ACCESS_UPDATE_FAILED, "This machine's access can't be updated here.", status=500)
    # a name Connection Hub accepts (letters, digits, '.', '_', '-'; at most 64): the base name, then .u<UTC time>
    new_profile = f"{_UPDATE_SUFFIX.sub('', profile)}.u{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    _log("access_update", "", step="approval_started")
    try:
        result = await oauth.authorize(
            name=new_profile, endpoint=config.endpoint, scope=MACHINE_SCOPE,
            client_name=machine_client_name(config), client_metadata=machine_client_metadata(config),
            timeout_seconds=max(30.0, min(float(wait_seconds), 1800.0)), device=True, device_presenter=presenter)
    except asyncio.TimeoutError as exc:
        _log("access_update", ACCESS_UPDATE_EXPIRED, step="approval")
        raise DomainError(ACCESS_UPDATE_EXPIRED, "The approval wasn't given in time.", status=408) from exc
    except Exception as exc:  # noqa: BLE001 - every outcome is named by its code, never a credential
        cause = str(getattr(exc, "code", "") or type(exc).__name__)
        code = _ACCESS_UPDATE_CODES.get(cause, ACCESS_UPDATE_FAILED)
        _log("access_update", code, step="approval", cause=cause)
        await _disconnect_quietly(services, new_profile)
        raise DomainError(code, "This machine's access wasn't updated.", status=409) from exc
    _log("access_update", "", step="approved")
    return {"profile": new_profile, "access_id": str(result.profile.access_id or "")}


async def sweep_access_update_orphans(config_path: str | Path) -> int:
    """At relay start: withdraw an access update's new Card that a crash left between approval and swap (approved,
    named by neither the machine's record nor another person's row). Returns how many (claude-e-main, #1284)."""

    from .host_config import HostRelayConfig

    path = Path(config_path).expanduser().resolve()
    try:
        named = {row["profile"] for row in cards(path)}
        services = _caller_services(HostRelayConfig.load(path))
        orphans = [profile.name for profile in services.profiles.list()
                   if str(profile.name).startswith("problem-board-machine-") and _UPDATE_SUFFIX.search(profile.name)
                   and profile.name not in named]
    except Exception as exc:  # noqa: BLE001 - logged by code; the relay goes on
        _log("failed", str(getattr(exc, "code", "") or type(exc).__name__), step="access_update_sweep")
        return 0
    for name in orphans:
        await _disconnect_quietly(services, name)
    if orphans:
        _log("access_update", "", step="orphans_withdrawn", count=len(orphans))
    return len(orphans)


async def finish_access_update(config_path: str | Path, *, old_profile: str, new_profile: str,
                               slot_host: str = "") -> None:
    """After the new Card has read: the machine's record names it, and the old Card is withdrawn."""

    from .host_config import HostRelayConfig

    path = Path(config_path).expanduser().resolve()
    if slot_host:
        remove_user(path, host_id=slot_host)
        add_user(path, profile=new_profile, host_id=slot_host)
    else:
        write_record(path, profile=new_profile)
    config = HostRelayConfig.load(path)
    await _disconnect_quietly(_caller_services(config), old_profile)
    _log("access_update", "", step="swapped")


async def discard_access_update(config_path: str | Path, *, new_profile: str) -> None:
    """A new Card that couldn't be proven is withdrawn; the old one stays."""

    from .host_config import HostRelayConfig

    config = HostRelayConfig.load(Path(config_path).expanduser().resolve())
    await _disconnect_quietly(_caller_services(config), new_profile)


async def _disconnect_quietly(services: Any, profile: str) -> None:
    try:
        if services.profiles.get(profile) is not None:
            await services.profile_service.disconnect(profile)
    except Exception as exc:  # noqa: BLE001 - logged by code; never the credential
        _log("failed", str(getattr(exc, "code", "") or type(exc).__name__), step="access_update_disconnect")


async def withdraw_machine_profile(config_path: str | Path, *, slot_host: str) -> None:
    """Withdraw another person's Card on this machine (W1177): the board refused it (already on this machine), so it
    is disconnected and taken out of the other people's file. The first person's Card is never touched."""

    from .host_config import HostRelayConfig

    path = Path(config_path).expanduser().resolve()
    config = HostRelayConfig.load(path)
    from connection_hub.caller.paths import StatePaths
    from connection_hub.caller.services import build_caller_services

    paths = (StatePaths(config.connection_hub_state_root) if config.connection_hub_state_root is not None
             else StatePaths.default())
    services = build_caller_services(paths=paths)
    profile_name = machine_profile_name(slot_host, config.profile_scope)
    try:
        if services.profiles.get(profile_name) is not None:
            await services.profile_service.disconnect(profile_name)
        _log("withdrawn", "", step="card")
    except Exception as exc:  # noqa: BLE001 - named, never the credential
        _log("failed", str(getattr(exc, "code", "") or type(exc).__name__), step="card_withdraw")
    remove_user(path, host_id=slot_host)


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
                   profile: str = "", slot_host: str = "") -> dict[str, Any]:
    """``machine.register``: the board makes or updates this machine's row; a join id closes a board-first join.

    With ``slot_host`` (W1177) another person's Card registers their own row on this machine: that host id, with
    ``machine_key`` naming the machine. The first person's record is not written."""

    from .host_config import HostRelayConfig

    config = HostRelayConfig.load(Path(config_path).expanduser().resolve())
    payload: dict[str, Any] = {"host_id": slot_host or config.host_id,
                               "host_label": config.host_label or config.host_id}
    if join_id:
        payload["join_id"] = join_id
    if slot_host:
        payload["machine_key"] = config.host_id
        card = profile or next((u["profile"] for u in read_users(config_path) if u["host_id"] == slot_host), "")
        return await call(config_path, REGISTER_ACTION, payload, coordinate=coordinate, profile=card)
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

ACCESS_MISSING_MAX = 16     # W1177 decision B: the bounds the board reads (claude-app-eg's shapes)
KEPT_REQUESTS_MAX = 50
_ACCESS_OPERATION = re.compile(r"[a-z][a-z0-9_.]{0,95}")
PRESENCE_SECONDS = 50.0   # the board shows a machine On while it has read its attachments within 180 s
# W1177 pushed control: the board's wake on the machine Card's live connection (no command; a read follows at once)
WAKE_KIND = "project.machine.wake.v1"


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
        self._failing: dict[str, str] = {}   # the last failure code per Card, logged once until it recovers
        self.projects: list[str] = []
        # W1177 machine-flow merge: the projects each Card's machine is switched on for, from its last answer; a failed
        # read keeps the last list, so a slow board does not stop PM Center serving.
        self.attached: dict[str, list[str]] = {}
        self.slots: dict[str, str] = {}   # each other person's Card: its own machine row on the board
        self.first = ""   # the machine owner's Card (the first person's); every other Card is a second person's
        self._slot_unknown: set[str] = set()   # second persons' Cards with no row, logged once each
        # W1177 decision B: per Card, the machine operations it was refused, the outcomes it keeps unreported (a
        # callable the relay gives), and the access update while it waits or just ended refused (said once).
        self.access_missing: dict[str, set[str]] = {}
        self.access_update: dict[str, dict[str, Any]] = {}
        self.kept: Callable[[str], list[str]] | None = None
        self._swept = False                      # the access update's orphan sweep, once per relay start
        self._again = False                      # W1177 pushed control: a wake came while a read was running
        # W1199: what pb this machine runs (version, build, the newest release, the update line), on every read so
        # the board marks a machine behind; None (a caller that doesn't set it) reports nothing.
        self.pb_report: Callable[[], Mapping[str, Any]] | None = None
        # W1219: the digest of PM Center's built-ins this machine holds ("" for none), reported on every read so the
        # board pushes a newer copy; None (a caller that doesn't set it) reports nothing.
        self.builtins_digest: Callable[[], str] | None = None
        # W1245: the scratch folders' sweep, at most hourly
        from .project_folders import ScratchSweeper

        self._sweeper = ScratchSweeper(self._clock)

    def tick(self, host: Any, config_path: str | Path, call: Callable[..., Awaitable[Any]]) -> Any:
        """Start one read when it is due and none is running; returns the started task, or None."""

        import asyncio

        if self._task is not None and not self._task.done():
            return None
        if self._clock() - self._last < PRESENCE_SECONDS:
            return None
        try:
            rows = cards(config_path)
        except DomainError:
            return None
        profiles = [c["profile"] for c in rows]
        if not profiles:
            return None
        # W1177: every person's Card but the first person's, by its slot, so one the board removed can be withdrawn.
        slots = {c["profile"]: c["host_id"] for c in rows[1:]}
        self.slots = dict(slots)
        self.first = profiles[0]
        self._last = self._clock()
        self._task = asyncio.get_running_loop().create_task(
            self._read_all(host, profiles, call, slots=slots, config_path=config_path))
        return self._task

    async def _read_all(self, host: Any, profiles: list[str], call: Callable[..., Awaitable[Any]], *,
                        slots: Mapping[str, str] | None = None, config_path: str | Path | None = None) -> None:
        """W1177: every person's Card on this machine, one after another; each answer goes to the runner with the Card
        that read it, so each request is run and reported for its own person."""

        if not self._swept and config_path is not None:
            self._swept = True
            await sweep_access_update_orphans(config_path)
        while True:
            self._again = False
            projects: list[str] = []
            for profile in profiles:
                found = await self._read(host, profile, call, slot=(slots or {}).get(profile, ""),
                                         config_path=config_path)
                projects += [p for p in found if p not in projects]
            self.projects = projects
            await self._project_folders(projects)
            if not self._again:
                return
            # W1177 pushed control: a wake that came while this read ran gets its own read now, never the next tick
            self._last = self._clock()
            _log("woken", "", step="presence_again")

    async def _project_folders(self, projects: list[str]) -> None:
        """W1245: each switched-on project's folder (tools, scratch) on this machine, and the scratch sweep at most
        hourly, off the loop. A folder that cannot be made or swept is logged and never stops the read."""

        import asyncio

        from . import project_folders

        try:
            await asyncio.to_thread(project_folders.ensure, projects)
            if self._sweeper.due():
                await asyncio.to_thread(project_folders.sweep_scratch)
        except Exception as exc:  # noqa: BLE001 - presence never stops for a folder
            _log("failed", str(getattr(exc, "code", "") or type(exc).__name__), step="project_folders")

    def wake(self) -> None:
        """W1177 pushed control: the board woke this machine. The next tick reads at once; a read already running is
        followed by one more at once, so a wake is never left for the next regular read. Wakes close together are
        one read."""

        self._last = float("-inf")
        if self._task is not None and not self._task.done():
            self._again = True

    async def _read(self, host: Any, profile: str, call: Callable[..., Awaitable[Any]], *, slot: str = "",
                    config_path: str | Path | None = None) -> list[str]:
        try:
            answer = _answer(await call(host, SimpleNamespace(profile=profile), ATTACHMENTS_ACTION, MACHINE_OBJECT,
                                        self._access_payload(profile)), ATTACHMENTS_ACTION)
        except Exception as exc:  # noqa: BLE001 - every outcome is logged; the next tick tries again
            code = str(getattr(exc, "code", "") or type(exc).__name__)
            if code == "work_machine_removed" and slot and config_path is not None:
                # W1177: the owner took this person off the machine (or removed it): their Card here is withdrawn
                # and taken out of the other people's file. The first person's Card is never touched here.
                await withdraw_machine_profile(config_path, slot_host=slot)
                _log("withdrawn", code, step="presence")
                self._failing.pop(profile, None)
                self.attached.pop(profile, None)
                return []
            if code == "work_machine_removed":
                self.attached.pop(profile, None)   # the first person's machine is gone: it serves nothing
            if code != self._failing.get(profile):
                _log("failed", code, step="presence")
            self._failing[profile] = code
            return []
        projects = [str(p.get("project_ref") or "") for p in (answer.get("projects") or [])
                    if isinstance(p, Mapping) and p.get("project_ref")]
        self.attached[profile] = list(projects)
        if self._failing.get(profile):
            _log("recovered", "", step="presence", was=self._failing[profile])
        self._failing.pop(profile, None)
        if self._on_answer is not None:
            try:
                self._on_answer(host, profile, answer)
            except Exception as exc:  # noqa: BLE001 - presence never stops for the runner
                _log("failed", str(getattr(exc, "code", "") or type(exc).__name__), step="agent_requests")
        return projects

    # --- W1177 decision B: "Update this machine's access" -------------------------------------------------------------
    def mark_missing(self, profile: str, operation: str) -> None:
        """A machine call of this Card was refused delegated_capability_not_granted: said in its next presence read."""

        if _ACCESS_OPERATION.fullmatch(operation or ""):
            missing = self.access_missing.setdefault(profile, set())
            if operation not in missing and len(missing) < ACCESS_MISSING_MAX:
                missing.add(operation)
                _log("access_missing", "delegated_capability_not_granted", step="presence", operation=operation)
                self.read_soon()

    def read_soon(self) -> None:
        """The next tick reads at once (a new link and code, or a changed access, reaches the board sooner)."""

        self._last = float("-inf")

    def _access_payload(self, profile: str) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if callable(self.pb_report):
            try:
                payload.update({key: str(value) for key, value in dict(self.pb_report() or {}).items()})
            except Exception as exc:  # noqa: BLE001 - the machine read goes on without it, and says so
                _log("pb_report_failed", "pb_report_unreadable", step="presence", error=type(exc).__name__)
        if callable(self.builtins_digest):
            try:
                payload["builtins_digest"] = str(self.builtins_digest() or "")
            except Exception:  # noqa: BLE001 - an unreadable copy reports none, and the board offers it again
                payload["builtins_digest"] = ""
        missing = sorted(self.access_missing.get(profile) or ())
        if missing:
            payload["access_missing"] = missing
            kept = self.kept(profile) if callable(self.kept) else []
            if kept:
                payload["kept_requests"] = list(kept)[:KEPT_REQUESTS_MAX]
        update = self.access_update.get(profile)
        if update:
            payload["access_update"] = dict(update)
            if update.get("state") == "refused":
                self.access_update.pop(profile, None)      # a refusal is said once
        return payload

    def residents(self) -> tuple[Any, ...]:
        """W1177 machine-flow merge: a PM Center resident for each project a Card's machine is switched on for, with
        that machine Card; a project two people switched on is served with the first person's Card.

        The owner's Card is taken first whatever order the Cards' answers came in: ``attached`` keeps the order of
        each Card's first good answer, so an owner whose read failed at relay start used to leave a shared project to
        the second person's Card, under its slot with no folders, until the relay restarted (claude-e-main, review of
        the 0956 knowledge)."""

        from .relay_resident import ResidentConfig

        rows: list[Any] = []
        seen: set[str] = set()
        for profile in sorted(self.attached, key=lambda card: card != self.first):   # the owner's Card first
            projects = self.attached[profile]
            second = profile != self.first
            slot = self.slots.get(profile, "") if second else ""
            if second and not slot:
                # Review (claude-e-main, #1266): fail closed. A second person's Card with no row of its own never serves
                # under the machine's id or with the owner's folders; it serves nothing until its row is known.
                if projects and profile not in self._slot_unknown:
                    self._slot_unknown.add(profile)
                    _log("refused", "work_machine_slot_unknown", step="residents")
                continue
            self._slot_unknown.discard(profile)
            for project in projects:
                if project not in seen:
                    seen.add(project)
                    rows.append(ResidentConfig(project_ref=project, profile=profile, machine=True, slot_host=slot))
        return tuple(rows)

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


async def _other_people(config_path: str, coordinate: Coordinate | None) -> list[dict[str, Any]]:
    """W1177: each other person's Card on this machine, with whom the board says it is and what it serves."""

    out: list[dict[str, Any]] = []
    for user in read_users(config_path):
        try:
            answer = await call(config_path, ATTACHMENTS_ACTION, {}, coordinate=coordinate, profile=user["profile"])
        except DomainError as exc:
            out.append({"host_id": user["host_id"], "code": exc.code, "message": str(exc)})
            continue
        out.append({"host_id": user["host_id"], "name": str(answer.get("owner_name") or ""),
                    "waiting_for_owner": bool(answer.get("waiting_for_owner")),
                    "projects": answer.get("projects") or []})
    return out


def users_text(user: Mapping[str, Any], label: str) -> str:
    who = str(user.get("name") or "Another person")
    if user.get("code"):
        return f"{who} on {label}: {user.get('message') or user.get('code')}"
    if user.get("waiting_for_owner"):
        return f"{who} also uses {label}; its owner hasn't let them in yet."
    projects = [p for p in (user.get("projects") or []) if isinstance(p, Mapping)]
    return f"{who} also uses {label}" + (f" and serves {len(projects)} project{'s' if len(projects) != 1 else ''}."
                                         if projects else ".")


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
        others = asyncio.run(_other_people(path, coordinate))
        if as_json:
            say(json.dumps({"ok": True, "machine": {"host_id": host.host_id, "label": label},
                            "projects": answer.get("projects") or [], "users": others},
                           sort_keys=True, default=str))
            return 0
        say(machines_text(answer, label))
        for other in others:
            say(users_text(other, label))
    except DomainError as exc:
        say(str(exc))
        return 1
    return 0


__all__ = [
    "ATTACHMENTS_ACTION", "ATTACH_ACTION", "MACHINE_OBJECT", "confirm_link", "MACHINE_SCOPE", "REGISTER_ACTION", "attach_request",
    "attachments", "authorize_machine_profile", "board_address", "call", "config_for", "machine_client_metadata",
    "machine_profile_name", "machines_command", "machines_text", "Presence", "read_record", "register", "write_record",
    "add_user", "cards", "next_slot", "read_users", "remove_user", "users_text", "withdraw_machine_profile",
]
