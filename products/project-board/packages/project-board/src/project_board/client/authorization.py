from __future__ import annotations

import sys
from collections.abc import Mapping
from dataclasses import replace
import logging
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..contract.errors import PERMANENT_CREDENTIAL_CODES, DomainError
from ..contract.runtime_account import normalize_runtime_account
from .credential_refusal import RECONNECT_CODES, requires_browser_reconnect as _requires_browser_reconnect
from .agent_session import project_profile_name
from .host_config import (
    MAX_PROJECT_PROFILES,
    HostRelayConfig,
    WorkerChannelConfig,
    remove_worker_project_profile,
    set_worker_project_profile,
)
from ..contract.worker_identity import WorkerSessionIdentity
from .runtime_account import read_runtime_account

logger = logging.getLogger("project_board.relay.project_profiles")
LOGGER = logging.getLogger(__name__)


PROFILE_METADATA_ABSENT = "profile_metadata_absent"
PROFILE_METADATA_PRESENT = "relay_observation_pending"
WORKER_AUTHORIZATION_PROFILE_SCOPE = "work:profile:worker"
COORDINATOR_AUTHORIZATION_PROFILE_SCOPE = "work:profile:coordinator"


def _worker_client_name(
    channel: WorkerChannelConfig,
    *,
    coordinator: bool = False,
    project_ref: str = "",
) -> str:
    # W304 finding 22: a Card's title leads with who it is (the alias), not
    # with the tool that registered it; the session id stays, for the exact
    # address.
    role = "coordinator" if coordinator else "worker"
    session = f"{channel.runtime_kind}:{channel.runtime_session_id}"
    # W1060: a further project's Card names its project, so the owner consents to exactly it.
    project = f" · {project_ref}" if project_ref else ""
    if channel.worker_alias:
        return f"{channel.worker_alias} · Problem Board {role}{project} · {session}"
    return f"Problem Board {role}{project} · {session}"


def _worker_client_metadata(
    config: HostRelayConfig,
    channel: WorkerChannelConfig,
    *,
    coordinator: bool = False,
    runtime_account: Mapping[str, Any] | None = None,
    project_ref: str = "",
) -> dict[str, Any]:
    """Public correlation facts asserted by this enrolled worker.

    Connection Hub renders and searches these values but never treats them as
    worker, machine, or session authority.
    """

    metadata: dict[str, Any] = {
        "kdcube_app_id": config.bundle_id,
        "kdcube_credential_use": "multi_resource",
        "kdcube_target_id": config.target_id,
        "kdcube_machine_id": config.host_id,
        "kdcube_machine_label": config.host_label,
        "kdcube_relay_id": config.relay_id,
        "kdcube_agent_provider": channel.runtime_kind,
        "kdcube_agent_id": channel.worker_identity,
        "kdcube_agent_session_id": channel.runtime_session_id,
        "kdcube_worker_id": channel.worker_name,
        "kdcube_worker_alias": channel.worker_alias,
        "kdcube_authorization_profile": (
            "coordinator" if coordinator else "worker"
        ),
    }
    if project_ref:
        metadata["kdcube_project_ref"] = project_ref
    account = normalize_runtime_account(runtime_account)
    if account:
        metadata["kdcube_agent_account"] = account
    return metadata


def _connection_hub_error(exc: BaseException) -> DomainError:
    code = str(getattr(exc, "code", "") or "work_relay_authorization_failed")
    message = str(getattr(exc, "message", "") or str(exc) or "Worker authorization failed.")
    return DomainError(code, message, status=409)


def _device_authorization_presenter(prompt: Any) -> None:
    """Print the public RFC 8628 handoff without exposing the device secret."""

    sys.stderr.write("Open this verification URL in a browser on any device:\n")
    sys.stderr.write(f"{prompt.verification_uri}\n")
    sys.stderr.write("Enter this code:\n")
    sys.stderr.write(f"{prompt.user_code}\n")
    if prompt.verification_uri_complete:
        sys.stderr.write("Direct verification URL:\n")
        sys.stderr.write(f"{prompt.verification_uri_complete}\n")
    sys.stderr.flush()


def _profile_result(
    *,
    channel: WorkerChannelConfig,
    profile: Any,
    probe: Any,
    action: str,
    message: str,
    already_authorized: bool,
    recovered_profile_metadata: bool = False,
    previous_access_id: str = "",
) -> dict[str, Any]:
    return {
        "authorized": True,
        "already_authorized": already_authorized,
        "authorization_action": action,
        "card_preserved": action in {"already_authorized", "reconnected"},
        "previous_access_id": previous_access_id or None,
        "message": message,
        "recovered_profile_metadata": recovered_profile_metadata,
        "profile": {
            "name": profile.name,
            "endpoint": profile.endpoint,
            "access_id": profile.access_id,
            "auth_type": profile.auth_type,
        },
        "probe": probe.to_dict(),
        "worker": channel.to_mapping(),
        "activation": "The login relay will prove this profile and activate the worker channel.",
    }


def inspect_profile_metadata(
    config: HostRelayConfig, profile_name: str
) -> dict[str, Any]:
    """Inspect non-secret profile metadata without touching native credentials."""

    try:
        from connection_hub.caller.paths import StatePaths
        from connection_hub.caller.state import ProfileStore
    except ImportError:
        return {
            "state": "connection_hub_client_not_installed",
            "profile": profile_name,
            "metadata_present": False,
        }
    paths = (
        StatePaths(config.connection_hub_state_root)
        if config.connection_hub_state_root is not None
        else StatePaths.default()
    )
    try:
        profile = ProfileStore(paths.profiles).get(profile_name)
    except Exception as exc:
        raise _connection_hub_error(exc) from exc
    if profile is None:
        return {
            "state": PROFILE_METADATA_ABSENT,
            "profile": profile_name,
            "metadata_present": False,
        }
    if profile.endpoint.rstrip("/") != config.endpoint.rstrip("/"):
        raise DomainError(
            "work_relay_profile_endpoint_mismatch",
            "The worker profile points at a different governed MCP endpoint.",
            status=409,
            details={
                "profile": profile_name,
                "profile_endpoint": profile.endpoint,
                "target_endpoint": config.endpoint,
            },
        )
    return {
        "state": PROFILE_METADATA_PRESENT,
        "profile": profile.name,
        "metadata_present": True,
        "auth_type": profile.auth_type,
        "access_id": profile.access_id,
        "client_id": (
            str(profile.oauth.client_id)
            if getattr(profile, "oauth", None) is not None
            else ""
        ),
    }


# Operator, 2026-09-26 (W367): every suggested authorize command carries
# --device. The person who approves a Card owns it and may not be the one
# signed in to a browser on this machine; the device link and code let the
# right person approve on their own device, in their own account.
DEVICE_FLAG = "--device"


def authorization_command(
    profile_name: str,
    *,
    config_path: str | Path | None = None,
    selection: Sequence[str] | None = None,
) -> list[str]:
    """The authorize line to run in a second terminal.

    ``selection`` is what reaches this session's KDCube profile from a terminal
    without ``PB_PROFILE`` (W913: ``--profile <name>``, host_config
    ``selection_arguments``); it replaces ``config_path``.
    """

    command = ["pb", "worker", "authorize", profile_name, DEVICE_FLAG]
    if selection is not None:
        command.extend(str(item) for item in selection)
    elif config_path is not None:
        command.extend(["--config", str(Path(config_path).expanduser().resolve())])
    return command


def _matching_channel(
    config: HostRelayConfig, profile_name: str
) -> WorkerChannelConfig:
    matches = [channel for channel in config.workers if profile_name in channel.all_profiles()]
    if len(matches) != 1:
        raise DomainError(
            "work_relay_authorization_profile_not_enrolled",
            "Authorization is available only for a profile assigned to one worker channel on this host.",
            status=404,
            details={"profile": profile_name},
        )
    channel = matches[0]
    if channel.state == "disabled":
        raise DomainError(
            "work_relay_worker_disabled",
            "Enable this worker channel before authorizing it.",
            status=409,
            details={"worker_name": channel.worker_name},
        )
    return channel


def _manual_browser_opener(url: str) -> bool:
    sys.stderr.write("Open this authorization URL in a browser:\n")
    sys.stderr.write(f"{url}\n")
    sys.stderr.flush()
    return True


async def _optional_runtime_account(runtime_kind: str) -> dict[str, str] | None:
    """Read identification metadata without making it an authority gate."""

    try:
        return await read_runtime_account(runtime_kind)
    except DomainError as exc:
        if not str(exc.code or "").startswith("work_runtime_account_"):
            raise
        sys.stderr.write(f"Provider account not reported: {exc.code}.\n")
        sys.stderr.flush()
        return None


def _sibling_profile_roots(config_path: Path, configured_root: Path) -> list[Path]:
    """Find app-scoped profile stores left beside the configured host store."""

    host_root = config_path.parent.resolve()
    selected = configured_root.expanduser().resolve()
    try:
        children = sorted(host_root.iterdir(), key=lambda value: value.name)
    except OSError as exc:
        raise DomainError(
            "work_relay_profile_recovery_scan_failed",
            "The host profile-store boundary could not be inspected safely.",
            status=409,
        ) from exc
    candidates = [
        child
        for child in children
        if child.is_dir()
        and not child.is_symlink()
        and child.resolve() != selected
        and (child / "profiles.json").is_file()
    ]
    if len(candidates) > 128:
        raise DomainError(
            "work_relay_profile_recovery_scan_too_broad",
            "The host contains too many sibling profile stores for automatic recovery.",
            status=409,
        )
    return candidates


async def _recover_sibling_profile(
    *,
    config_path: Path,
    configured_paths: Any,
    config: HostRelayConfig,
    profile_name: str,
    build_services: Any,
    target_services: Any,
) -> tuple[Any, Any] | None:
    """Recover one proved profile after an app-scoped state-root mistake."""

    from connection_hub.caller.paths import StatePaths

    matches: list[tuple[Any, Any]] = []
    for root in _sibling_profile_roots(config_path, configured_paths.root):
        try:
            source_services = build_services(paths=StatePaths(root))
            profile = source_services.profiles.get(profile_name)
        except Exception as exc:
            raise DomainError(
                "work_relay_profile_recovery_scan_failed",
                "A sibling profile store could not be inspected safely.",
                status=409,
                details={"profile": profile_name},
            ) from exc
        if profile is not None:
            matches.append((profile, source_services))
    if not matches:
        return None
    if len(matches) != 1:
        raise DomainError(
            "work_relay_profile_recovery_ambiguous",
            "More than one sibling profile store contains this worker profile.",
            status=409,
            details={
                "profile": profile_name,
                "access_ids": sorted(
                    str(profile.access_id or "") for profile, _services in matches
                ),
            },
        )
    profile, source_services = matches[0]
    if profile.endpoint.rstrip("/") != config.endpoint.rstrip("/"):
        raise DomainError(
            "work_relay_profile_recovery_endpoint_mismatch",
            "The sibling worker profile belongs to a different governed endpoint.",
            status=409,
            details={
                "profile": profile_name,
                "access_id": profile.access_id,
            },
        )
    try:
        probe = await source_services.profile_service.probe_profile(profile_name)
    except Exception as exc:
        raise DomainError(
            "work_relay_profile_recovery_unproved",
            "A sibling worker profile exists, but its native credential could not be proved. Resolve its recorded Card before requesting another consent.",
            status=409,
            details={
                "profile": profile_name,
                "access_id": profile.access_id,
                "cause": str(getattr(exc, "code", "") or type(exc).__name__),
            },
        ) from exc
    try:
        target_services.profiles.add(profile)
    except Exception as exc:
        if str(getattr(exc, "code", "") or "") != "profile_exists":
            raise _connection_hub_error(exc) from exc
        profile = target_services.profiles.require(profile_name)
    return profile, probe



def worker_scope_request(*, coordinator: bool = False) -> str:
    """Request one descriptor-owned Problem Board authorization profile.

    The scope selects a named operation proposal from the live delegated
    catalog. The profile is expanded and capped by Connection Hub during first
    consent; it is not persisted into the Card, so an in-place reconnect keeps
    using the exact existing Card.
    """

    return (
        COORDINATOR_AUTHORIZATION_PROFILE_SCOPE
        if coordinator
        else WORKER_AUTHORIZATION_PROFILE_SCOPE
    )


async def authorize_worker_profile(
    config_path: str | Path,
    *,
    profile_name: str,
    wait_seconds: float = 600.0,
    no_open: bool = False,
    callback_port: int | None = None,
    device: bool = False,
    replace_card: bool = False,
    coordinator: bool = False,
    project_ref: str = "",
    forget: bool = False,
    device_presenter: Any = None,
    card_link_id: str = "",
    before_card_ready: Any = None,
    own_card_call: Any = None,
    new_card_call: Any = None,
) -> dict[str, Any]:
    """Authorize one enrolled channel from the user's interactive desktop.

    W1060: with ``project_ref`` it authorizes this session's own Card for that
    further project: a new Card under its own profile, which the owner consents
    to on their device, recorded on the channel once the consent succeeds.
    """

    project = str(project_ref or "").strip()
    if forget and not project:
        raise DomainError(
            "work_relay_project_profile_forget_arguments",
            "--forget names the project left: pass --project-ref.",
            status=400,
        )
    if not project:
        return await _authorize_worker_profile(
            config_path, profile_name=profile_name, wait_seconds=wait_seconds, no_open=no_open,
            callback_port=callback_port, device=device, replace_card=replace_card, coordinator=coordinator,
            device_presenter=device_presenter)
    if coordinator:
        raise DomainError(
            "work_relay_project_profile_coordinator",
            "A coordinator attends only its own project, so it never takes a Card for another one.",
            status=409,
        )
    path = Path(config_path).expanduser().resolve()
    config = HostRelayConfig.load(path)
    channel = _matching_channel(config, profile_name)
    identity = WorkerSessionIdentity.create(channel.runtime_kind, channel.runtime_session_id)
    if forget:
        # W1060 R1: a left project's profile frees its slot; nothing is asked of the owner.
        _updated, removed = remove_worker_project_profile(path, identity=identity, project_ref=project)
        return {"project_ref": project, "forgotten_profile": removed,
                "rule": "Forgotten: this agent may take another further project." if removed
                else "This agent kept no profile for that project; nothing changed."}
    project_profile = channel.project_profiles.get(project) or project_profile_name(
        identity, config.profile_scope, project)
    if project not in channel.project_profiles and len(channel.project_profiles) >= MAX_PROJECT_PROFILES:
        # Before the owner is asked: a consent the channel cannot record would be wasted.
        raise DomainError(
            "work_relay_project_profile_limit",
            "An agent attends at most 3 projects: its first on its own Card and two more on Cards of their own.",
            status=409,
            details={"projects": sorted(channel.project_profiles)},
        )
    if card_link_id and project in channel.project_profiles and project in channel.project_profiles_attended:
        # W1140 (4 Dec, a shared agent lost its KDCube Card): a link takes its consent under the project's own profile
        # with replace_card, so a link for a project this channel already holds a Card for would replace the Card the
        # board binds there, and a later discard of the link would leave the project with none. Refused before any
        # consent; the owner unlinks the project first, which ends the bound Card through its Card transaction. A
        # recorded project the board does not show attended (a confirmed link it then cancelled) still takes a fresh
        # consent.
        raise DomainError(
            "work_relay_card_link_project_held",
            "This agent already holds its own Card for that project here; a card link never replaces it. Unlink the "
            "agent from the project first, then add it again.",
            status=409,
            details={"project_ref": project, "profile": project_profile, "step": "card_link"},
        )
    # W1083 (review P1): a board-driven link always takes a fresh consent, so a Card left by an earlier link
    # (cancelled, expired or closed, confirmed or not) is never reused without the owner's approval. The board
    # opens a card link only for a project the agent does not attend, so no attached Card is replaced.
    fresh = bool(card_link_id)
    result = await _authorize_worker_profile(
        path, profile_name=project_profile, wait_seconds=wait_seconds, no_open=no_open,
        callback_port=callback_port, device=device, replace_card=replace_card or fresh,
        channel=channel, project_ref=project, device_presenter=device_presenter)
    if before_card_ready is not None:
        # W1083 (review P1): the board accepts card_ready only once it holds this link's prompt.
        await before_card_ready()
    # W1060 R3: the relay opens a project's connection only for a recorded profile, so
    # the profile is recorded once the board confirmed the Card. A refusal keeps the
    # consent in Connection Hub: the same command retries without asking the owner again.
    confirmed = await _confirm_project_card(config, channel, project, project_profile, card_link_id=card_link_id,
                                            own_card_call=own_card_call, new_card_call=new_card_call)
    set_worker_project_profile(path, identity=identity, project_ref=project, profile=project_profile)
    return {**result, "project_ref": project, "project_profile": project_profile, "project_card": confirmed}


# W1070/W1071: the board learns a further project's Card in two calls, so it can see
# that one session holds both Cards. card_ready goes with the new Card and returns a
# one-time nonce; card_confirm goes with the agent's own Card and presents it.
CARD_READY_ACTION = "project.worker.card_ready"
CARD_CONFIRM_ACTION = "project.worker.card_confirm"


def _answer_value(answer: Any, key: str, depth: int = 0) -> Any:
    if not isinstance(answer, Mapping) or depth > 4:
        return None
    if key in answer:
        return answer[key]
    for value in answer.values():
        found = _answer_value(value, key, depth + 1)
        if found is not None:
            return found
    return None


async def _with_step(step: str, call: Any) -> Any:
    """A Data Bus call raises the board's refusal as it is; name the step it came from, so the relay's log and the
    link's report say where (the operator, 2 Dec: everything logged). The board's own code is kept."""

    try:
        return await call
    except DomainError as exc:
        details = dict(getattr(exc, "details", None) or {})
        if details.get("step"):
            raise
        raise DomainError(exc.code, str(exc), status=getattr(exc, "status", 409),
                          details={**details, "step": step}) from exc


def _refused(answer: Any, step: str) -> DomainError | None:
    if isinstance(answer, Mapping) and answer.get("ok") is False:
        error = answer.get("error")
        code = str((error or {}).get("code") if isinstance(error, Mapping) else error or "")
        return DomainError(
            code or "work_relay_project_card_refused",
            f"The board refused {step} for this project's Card. The consent is kept: run the same "
            "command again once the cause is cleared.",
            status=int(answer.get("status") or 409),
            details={"step": step},
        )
    return None


def _written_since(created_at: str, since: str) -> bool:
    """Whether a profile created at ``created_at`` is no older than ``since`` (both ISO UTC); False when unknown."""

    from datetime import datetime

    def parse(value: str) -> datetime | None:
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")) if value.strip() else None
        except ValueError:
            return None

    written, began = parse(created_at), parse(since)
    if written is None or began is None:
        return False
    if written.tzinfo is None or began.tzinfo is None:
        return False
    return written >= began


def recover_project_profiles(config_path: str | Path, *, identity: WorkerSessionIdentity,
                             attending: Iterable[str]) -> list[str]:
    """W1140: re-record a further project's Card mapping that this host lost, when Connection Hub still holds it.

    For each project the board shows this session attending that has no mapping recorded here, the project's own
    profile name is deterministic (``project_profile_name``). When Connection Hub still holds that profile with a
    Card (an access id), the mapping is recorded again (logged at WARNING by the recorder) and the session reopens
    on it, with no person and no new consent. A project whose profile is gone is left alone: its Card is lost and
    only its owner's re-link restores it. The first project (the base Card) has no project profile, so it is never
    touched. Returns the projects re-recorded.
    """

    path = Path(config_path).expanduser().resolve()
    config = HostRelayConfig.load(path)
    channel = config.worker(identity)
    if channel is None:
        return []
    wanted = [str(item).strip() for item in attending
              if str(item).strip() and str(item).strip() not in channel.project_profiles]
    if not wanted:
        return []
    from connection_hub.caller.paths import StatePaths
    from connection_hub.caller.services import build_caller_services

    paths = (StatePaths(config.connection_hub_state_root) if config.connection_hub_state_root is not None
             else StatePaths.default())
    services = build_caller_services(paths=paths)
    recovered: list[str] = []
    for project in wanted:
        try:
            name = project_profile_name(identity, config.profile_scope, project)
        except DomainError:
            continue
        if name == channel.profile:
            continue
        held = services.profiles.get(name)
        if held is None or not str(getattr(held, "access_id", "") or ""):
            continue
        if held.endpoint.rstrip("/") != config.endpoint.rstrip("/"):
            continue
        try:
            set_worker_project_profile(path, identity=identity, project_ref=project, profile=name)
        except DomainError as exc:   # the slot limit, or a profile another channel holds: never forced
            logger.warning("Problem Board project profile not re-recorded worker=%s project=%s profile=%s code=%s",
                           channel.worker_name, project, name, exc.code)
            continue
        logger.warning("Problem Board project profile re-recorded worker=%s project=%s profile=%s "
                       "reason=hub_profile_present", channel.worker_name, project, name)
        recovered.append(project)
    return recovered


async def discard_project_card(config_path: str | Path, *, profile_name: str, project_ref: str,
                               access_id: str = "", since: str = "") -> dict[str, Any]:
    """W1083 (review P1): end the Card a board-driven link took for ``project_ref`` when the link ends unattached.

    Fenced on the link's own Card:
    - ``access_id`` given (a confirmed link the board then cancelled or let lapse): only while the project's
      Connection Hub profile still holds exactly that Card is its channel record removed and the profile
      disconnected (which revokes the Card). A replacement link's newer Card, or an attached one, is kept.
    - no ``access_id`` (a link that ended before card_confirm): its consent never reached the channel record, so
      the profile is disconnected only when the channel records nothing for the project AND Connection Hub
      created the profile no earlier than ``since`` (when the link began). A recorded profile, an older one (a
      Card the agent already held, which a lost mapping made look unrecorded: W1140), or a link record without
      ``since`` keeps the Card; keeping an unused Card is recoverable, revoking a bound one is not.
    The agent's own profile and every other project's are untouched. Returns what was done.
    """

    path = Path(config_path).expanduser().resolve()
    config = HostRelayConfig.load(path)
    channel = _matching_channel(config, profile_name)
    identity = WorkerSessionIdentity.create(channel.runtime_kind, channel.runtime_session_id)
    project = str(project_ref or "").strip()
    project_profile = channel.project_profiles.get(project) or project_profile_name(
        identity, config.profile_scope, project)
    if project_profile == channel.profile:
        raise DomainError("work_relay_project_profile_invalid", "A project profile is never the agent's own.",
                          status=409)
    from connection_hub.caller.paths import StatePaths
    from connection_hub.caller.services import build_caller_services

    paths = (StatePaths(config.connection_hub_state_root) if config.connection_hub_state_root is not None
             else StatePaths.default())
    services = build_caller_services(paths=paths)
    existing = services.profiles.get(project_profile)
    held = str(getattr(existing, "access_id", "") or "") if existing is not None else ""
    recorded = project in channel.project_profiles
    if access_id:
        ours = existing is not None and held == str(access_id)
    else:
        # W1140: without the link's own access id, only a profile written since the link began can be the link's;
        # an older one is a Card the agent already held (possibly bound on the board) and is never disconnected.
        ours = (existing is not None and not recorded
                and _written_since(str(getattr(existing, "created_at", "") or ""), since))
    forgotten = disconnected = False
    if existing is not None and not ours:
        logger.warning("Problem Board project Card kept worker=%s project=%s profile=%s reason=%s",
                       channel.worker_name, project, project_profile,
                       "access_id_differs" if access_id else ("recorded" if recorded else "older_than_link"))
    if ours:
        logger.warning("Problem Board project Card discarded worker=%s project=%s profile=%s reason=card_link_ended",
                       channel.worker_name, project, project_profile)
        if recorded:
            _updated, removed = remove_worker_project_profile(path, identity=identity, project_ref=project)
            forgotten = bool(removed)
        await services.profile_service.disconnect(project_profile)
        disconnected = True
    return {"project_ref": project, "profile": project_profile, "forgotten": forgotten,
            "disconnected": disconnected}


async def _confirm_project_card(
    config: HostRelayConfig, channel: WorkerChannelConfig, project_ref: str, project_profile: str, *, card_link_id: str = "",
    own_card_call: Any = None,
    new_card_call: Any = None,
) -> dict[str, Any]:
    """Tell the board about this session's new Card for ``project_ref``, and prove the session holds both.

    ``new_card_call`` (the relay, W1083 live 2 Dec, try 4) sends ``card_ready`` with the **new** Card over a Data Bus
    connection opened with it: the Card minted for the further project need not consent to ``card_ready`` (its
    operations come from that project's preset), and Connection Hub's MCP guard refused it there; the Data Bus admits
    any active Card for the board and leaves the decision to the board.

    ``own_card_call`` (the relay, W1083 live 2 Dec) sends ``card_confirm`` with the agent's own Card over its live
    Data Bus channel: Connection Hub's MCP guard checks an existing Card's own operation list, which predates
    ``card_confirm`` on many Cards, while the Data Bus admits any active Card for the board and leaves the decision
    to the board.
    """

    from .cli import _coordinate_direct  # lazy: cli imports this module

    ready_payload = {"runtime_kind": channel.runtime_kind, "runtime_session_id": channel.runtime_session_id,
                     # W1083: the board then accepts this Card only for that open link and moves exactly it.
                     **({"link_id": card_link_id} if card_link_id else {})}
    if new_card_call is not None:
        ready = await _with_step(CARD_READY_ACTION, new_card_call(
            project_profile=project_profile, action=CARD_READY_ACTION, object_ref=project_ref, payload=ready_payload))
    else:
        ready = await _coordinate_direct(
            config=config, channel=replace(channel, profile=project_profile), action=CARD_READY_ACTION,
            object_ref=project_ref, payload=ready_payload)
    refused = _refused(ready, CARD_READY_ACTION)
    if refused is not None:
        raise refused
    nonce = _answer_value(ready, "confirm_nonce")
    if type(nonce) is not str or not nonce:
        raise DomainError("work_relay_project_card_nonce_missing",
                          "The board answered card_ready without a confirmation nonce.", status=502)
    if own_card_call is not None:
        confirmed = await _with_step(CARD_CONFIRM_ACTION, own_card_call(
            action=CARD_CONFIRM_ACTION, object_ref=project_ref, payload={"confirm_nonce": nonce}))
    else:
        confirmed = await _coordinate_direct(
            config=config, channel=channel, action=CARD_CONFIRM_ACTION, object_ref=project_ref,
            payload={"confirm_nonce": nonce})
    refused = _refused(confirmed, CARD_CONFIRM_ACTION)
    if refused is not None:
        raise refused
    # The nonce is single-use and never kept or printed.
    return {"state": str(_answer_value(confirmed, "state") or ""),
            "access_id": str(_answer_value(ready, "access_id") or ""),
            "expires_at": str(_answer_value(confirmed, "expires_at") or "")}


async def _authorize_worker_profile(
    config_path: str | Path,
    *,
    profile_name: str,
    wait_seconds: float = 600.0,
    no_open: bool = False,
    callback_port: int | None = None,
    device: bool = False,
    replace_card: bool = False,
    coordinator: bool = False,
    channel: WorkerChannelConfig | None = None,
    project_ref: str = "",
    device_presenter: Any = None,
) -> dict[str, Any]:

    path = Path(config_path).expanduser().resolve()
    if device and (no_open or callback_port is not None):
        raise DomainError(
            "oauth_device_option_conflict",
            "Device authorization does not use --callback-port or --no-open.",
            status=400,
        )
    config = HostRelayConfig.load(path)
    if channel is None:
        channel = _matching_channel(config, profile_name)
    try:
        from connection_hub.caller.paths import StatePaths
        from connection_hub.caller.services import build_caller_services
    except ImportError as exc:
        raise DomainError(
            "connection_hub_client_not_installed",
            "The Project Board host command requires the connection-hub[client] package.",
            status=500,
        ) from exc

    paths = (
        StatePaths(config.connection_hub_state_root)
        if config.connection_hub_state_root is not None
        else StatePaths.default()
    )
    services = build_caller_services(paths=paths)
    role = "coordinator" if coordinator else "worker"
    sys.stderr.write(
        f"Authorizing Project Board {role} "
        f"{channel.worker_alias or channel.worker_name} "
        f"({channel.runtime_kind}:{channel.runtime_session_id}) for "
        f"{config.target_id}.\n"
    )
    sys.stderr.write(
        "Browser consent grants this worker's dedicated profile; credential "
        "values remain in native custody for the login relay.\n"
    )
    sys.stderr.flush()
    existing = services.profiles.get(profile_name)
    recovered_from_sibling_store = False
    recovered_probe = None
    if existing is None:
        recovered = await _recover_sibling_profile(
            config_path=path,
            configured_paths=paths,
            config=config,
            profile_name=profile_name,
            build_services=build_caller_services,
            target_services=services,
        )
        if recovered is not None:
            existing, recovered_probe = recovered
            recovered_from_sibling_store = True
    if existing is not None:
        if existing.endpoint.rstrip("/") != config.endpoint.rstrip("/"):
            raise DomainError(
                "work_relay_profile_endpoint_mismatch",
                "The worker profile points at a different governed MCP endpoint.",
                status=409,
                details={"profile": profile_name},
            )
        if replace_card:
            # W1140: the old Card is never revoked before its replacement is secured. The replacement is
            # authorized under a staging name first; only then is the old Card ended (see _swap_replacement).
            replaced_access_id = str(existing.access_id or "")
            staging_name = replacement_profile_name(profile_name)
            if services.profiles.get(staging_name) is not None:
                raise DomainError(
                    "work_relay_replacement_already_staged",
                    "A replacement Card is already staged for this profile from an earlier attempt; nothing was "
                    "changed. Tell the operator: they decide whether to keep it or revoke it in Connection Hub.",
                    status=409,
                    details={"profile": profile_name, "staging_profile": staging_name},
                )
        else:
            try:
                if recovered_probe is not None:
                    probe = recovered_probe
                else:
                    # W1140: "already connected" is the Hub's answer, never the local record's. A forced refresh
                    # presents the Card's refresh grant to Connection Hub now (under the credential's cross-process
                    # lock, so the relay's own refresh is never raced), then the probe uses the fresh token.
                    await _check_grant_at_hub(services, existing)
                    probe = await services.profile_service.probe_profile(profile_name)
            except Exception as exc:
                cause = str(getattr(exc, "code", "") or type(exc).__name__)
                if not _requires_browser_reconnect(exc):
                    raise DomainError(
                        "work_relay_profile_reauthorization_required",
                        "This recorded worker profile could not be proved. Repair the reported connection condition before reconnecting it.",
                        status=409,
                        details={
                            "profile": profile_name,
                            "access_id": existing.access_id,
                            "cause": cause,
                        },
                    ) from exc
                oauth = services.oauth_profile_sessions
                if oauth is None:
                    raise DomainError(
                        "oauth_profiles_unavailable",
                        "OAuth-backed caller profiles are unavailable in this process.",
                        status=500,
                    )
                options: dict[str, Any] = {}
                if device:
                    options["device"] = True
                    options["device_presenter"] = device_presenter or _device_authorization_presenter
                elif no_open:
                    options["browser_opener"] = _manual_browser_opener
                if callback_port is not None and not device:
                    options["callback_port"] = callback_port
                try:
                    result = await oauth.reconnect(
                        profile_name,
                        timeout_seconds=max(
                            30.0,
                            min(float(wait_seconds), 1800.0),
                        ),
                        **options,
                    )
                except Exception as reconnect_error:
                    if (
                        device
                        and getattr(reconnect_error, "code", "")
                        == "oauth_reconnect_card_continuity_required"
                    ):
                        raise DomainError(
                            "work_relay_card_continuity_required",
                            "Connection Hub re-authorizes an existing Card by device login only "
                            "with proof that this machine held it (the Card's last refresh "
                            "token), and this profile's stored credential does not prove it. "
                            "The Card was not re-authorized; tell the operator.",
                            status=409,
                            details={"profile": profile_name},
                        ) from reconnect_error
                    if (
                        device
                        and getattr(reconnect_error, "code", "")
                        == "oauth_reconnect_device_client_unauthorized"
                    ):
                        raise DomainError(
                            "work_relay_device_client_unauthorized",
                            "Connection Hub refused this profile's recorded client for device login: "
                            "the server has not deployed the Connection Hub release that gives existing "
                            "clients device login (the W414 Card continuity check). Ask the operator to deploy "
                            "it, then run this same command again; the profile, its client and its Card "
                            "stay the same.",
                            status=409,
                            details={"profile": profile_name},
                        ) from reconnect_error
                    raise _connection_hub_error(reconnect_error) from reconnect_error
                if result.profile.access_id != existing.access_id:
                    raise DomainError(
                        "work_relay_reconnect_card_mismatch",
                        "Connection Hub returned a different Card for an in-place reconnect.",
                        status=409,
                        details={
                            "profile": profile_name,
                            "expected_access_id": existing.access_id,
                            "received_access_id": result.profile.access_id,
                        },
                    )
                return _profile_result(
                    channel=channel,
                    profile=result.profile,
                    probe=result.probe,
                    action="reconnected",
                    message=(
                        f"Reconnected Card {result.profile.access_id} "
                        "(grants kept)."
                    ),
                    already_authorized=False,
                    recovered_profile_metadata=recovered_from_sibling_store,
                )
            return _profile_result(
                channel=channel,
                profile=existing,
                probe=probe,
                action="already_authorized",
                message=f"Card {existing.access_id} is already connected.",
                already_authorized=True,
                recovered_profile_metadata=recovered_from_sibling_store,
            )
    else:
        replaced_access_id = ""
    staged = existing is not None and replace_card

    oauth = services.oauth_profile_sessions
    if oauth is None:
        raise DomainError(
            "oauth_profiles_unavailable",
            "OAuth-backed caller profiles are unavailable in this process.",
            status=500,
        )
    options: dict[str, Any] = {}
    if device:
        options["device"] = True
        # W1083: the relay passes a presenter that reports the public prompt to the board; the CLI prints it.
        options["device_presenter"] = device_presenter or _device_authorization_presenter
    elif no_open:
        options["browser_opener"] = _manual_browser_opener
    if callback_port is not None and not device:
        options["callback_port"] = callback_port
    runtime_account = await _optional_runtime_account(channel.runtime_kind)
    try:
        result = await oauth.authorize(
            name=replacement_profile_name(profile_name) if staged else profile_name,
            endpoint=config.endpoint,
            # This explicit request chooses the descriptor profile. A generic
            # protected-resource challenge cannot widen a worker into the
            # coordinator operation set.
            scope=worker_scope_request(coordinator=coordinator),
            client_name=_worker_client_name(
                channel,
                coordinator=coordinator,
                project_ref=project_ref,
            ),
            client_metadata=_worker_client_metadata(
                config,
                channel,
                coordinator=coordinator,
                runtime_account=runtime_account,
                project_ref=project_ref,
            ),
            timeout_seconds=max(30.0, min(float(wait_seconds), 1800.0)),
            **options,
        )
    except Exception as exc:
        raise _connection_hub_error(exc) from exc
    old_card_end = ""
    if staged:
        result, old_card_end = await _swap_replacement(
            services, result, profile_name=profile_name, old=existing,
        )
    action = "replaced_card" if replaced_access_id else "authorized"
    message = (
        f"Replaced Card {replaced_access_id} with {result.profile.access_id}."
        if replaced_access_id
        else f"Authorized Card {result.profile.access_id}."
    )
    if old_card_end == OLD_CARD_LEFT_TO_BOARD:
        message += (
            f" Card {replaced_access_id} was forgotten on this machine and not revoked here: the board's Card "
            "transaction ends it when this agent publishes the new Card. If this agent attends no project, "
            "revoke it in Connection Hub."
        )
    response = _profile_result(
        channel=channel,
        profile=result.profile,
        probe=result.probe,
        action=action,
        message=message,
        already_authorized=False,
        previous_access_id=replaced_access_id,
    )
    if old_card_end:
        response["previous_card_end"] = old_card_end
    return response


OLD_CARD_REVOKED = "revoked_after_replacement"
OLD_CARD_LEFT_TO_BOARD = "left_to_board_card_transaction"


async def _check_grant_at_hub(services: Any, profile: Any) -> None:
    """Refresh an OAuth Card's token at Connection Hub now, whatever the local expiry says (W1140)."""

    if str(getattr(profile, "auth_type", "") or "") != "oauth":
        return
    refresh = getattr(services.oauth_profile_sessions, "refresh_access_token", None)
    if callable(refresh):
        await refresh(profile.name)


def replacement_profile_name(profile_name: str) -> str:
    """Where ``--replace-card`` stages the new Card until it is secured (W1140)."""

    return f"{profile_name}.replacement"


async def _swap_replacement(services: Any, result: Any, *, profile_name: str, old: Any) -> tuple[Any, str]:
    """Put the secured replacement under ``profile_name`` and end the old Card (W1140).

    The replacement already holds its own credential under the staging name. The old Card is then revoked directly
    only when Connection Hub accepts that; a Card under Card transactions (a project's agent Card or Control Card)
    is refused, and is forgotten on this machine without any server write, so the board's own Card transaction ends
    it when the relay publishes the new Card (docs/cards.md, "An agent comes back with a new Card"). The staged
    record then moves to the profile name; its credential follows its own credential reference.
    """

    staging_name = replacement_profile_name(profile_name)
    old_access_id = str(getattr(old, "access_id", "") or "")
    try:
        await services.profile_service.disconnect(profile_name, force=True)
        ended = OLD_CARD_REVOKED
    except Exception as revoke_error:  # noqa: BLE001 - every refusal falls back to the board's transaction
        cause = str(getattr(revoke_error, "code", "") or type(revoke_error).__name__)
        LOGGER.warning(
            "Project Board replace card: the old Card was not revoked here profile=%s access_id=%s cause=%s "
            "next=board_card_transaction", profile_name, old_access_id, cause,
        )
        try:
            services.profile_service.remove(
                profile_name, force=True, server_card_revoked=True, access_id=old_access_id,
            )
        except Exception as forget_error:
            raise DomainError(
                "work_relay_replacement_staged_old_card_kept",
                "The new Card is approved and kept under its staging profile, and the old Card is untouched on "
                "this machine; nothing is broken. Tell the operator: the old Card's local record could not be set "
                "aside, so the new Card is not in use yet.",
                status=409,
                details={"profile": profile_name, "staging_profile": staging_name, "access_id": old_access_id,
                         "new_access_id": str(result.profile.access_id or ""), "revoke_cause": cause,
                         "cause": str(getattr(forget_error, "code", "") or type(forget_error).__name__)},
            ) from forget_error
        ended = OLD_CARD_LEFT_TO_BOARD
    staged = services.profiles.remove(staging_name)
    moved = replace(staged, name=profile_name)
    try:
        services.profiles.add(moved)
    except Exception:
        services.profiles.add(staged)
        raise
    LOGGER.info(
        "Project Board replace card: replacement in place profile=%s access_id=%s previous=%s previous_end=%s",
        profile_name, moved.access_id, old_access_id, ended,
    )
    return _Replaced(moved, result.probe), ended


class _Replaced:
    """The authorize result, now naming the profile under its own name."""

    def __init__(self, profile: Any, probe: Any) -> None:
        self.profile = profile
        self.probe = probe


# The state and action for each permanent credential code the branches above
# do not already name.
_PERMANENT_STATES = {
    "delegated_card_revoked": ("delegated_card_revoked", "replace_card"),
    "delegated_card_not_found": ("delegated_card_revoked", "replace_card"),
    "delegated_capability_not_granted": ("delegated_resource_not_granted", "grant_access"),
    "delegated_card_refresh_refused": ("credential_expired_or_invalid", "reconnect"),
    "work_worker_card_required": ("delegated_card_not_active", "authorize"),
}


def authorization_observation(error: BaseException) -> dict[str, Any]:
    """Classify relay credential failures without exposing credential material."""

    code = str(getattr(error, "code", "") or "")
    try:
        status = int(getattr(error, "status", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    if code in {"profile_not_found", "oauth_profile_not_found"}:
        state, action, terminal = PROFILE_METADATA_ABSENT, "authorize", True
    elif code == "work_relay_profile_endpoint_mismatch":
        state, action, terminal = "profile_endpoint_mismatch", "repair_host_configuration", True
    elif code in {
        "credential_missing",
        "oauth_profile_credential_missing",
    }:
        state, action, terminal = "credential_missing", "reconnect", True
    elif _requires_browser_reconnect(error):
        state, action, terminal = "credential_expired_or_invalid", "reconnect", True
    elif code == "oauth_profile_server_changed":
        state, action, terminal = "profile_server_changed", "replace_card", True
    elif code in {
        "delegated_card_expired",
        "delegated_card_not_active",
    }:
        state, action, terminal = "delegated_card_not_active", "authorize", True
    elif code in {
        "delegated_resource_not_granted",
        "delegated_card_scope_invalid",
        "delegated_card_scope_mismatch",
    }:
        state, action, terminal = "delegated_resource_not_granted", "grant_access", True
    elif (
        "profile_store" in code
        or "oauth_profile_store" in code
        or code
        in {
            "credential_store_read_failed",
            "unavailable_keyring_backend",
            "insecure_keyring_backend",
        }
    ):
        state, action, terminal = (
            "credential_store_inaccessible",
            "repair_relay_credential_access",
            False,
        )
    elif code == "work_worker_card_not_bound":
        # W1140: the board binds another Card for one project of this agent. Only that project is affected (its own
        # Card is missing here, so the agent's own Card went out), never the channel: it stays non-terminal and the
        # next step names the project (the owner unlinks and adds the agent again there).
        state, action, terminal = "project_card_not_bound", "relink_project", False
    elif code in PERMANENT_CREDENTIAL_CODES:
        # W461 C4: the relay already treats these as permanent; a revoked or
        # unknown Card, a missing grant or a refused refresh never comes back
        # by retrying the same Card, so the channel parks for authorization.
        state, action, terminal = _PERMANENT_STATES.get(code, ("delegated_card_not_active", "authorize")) + (True,)
    else:
        state, action, terminal = "connection_unavailable", "retry", False
    observation = {
        "state": state,
        "error_type": type(error).__name__,
        "error_code": code or type(error).__name__,
        "status": status,
        "action": action,
        "terminal_channel": terminal,
    }
    details = getattr(error, "details", None)
    project_ref = str(details.get("project_ref") or "") if isinstance(details, dict) else ""
    if project_ref:
        observation["project_ref"] = project_ref  # the refused project, so the next step names it (W1140)
    return observation


RESIDENT_AUTHORIZATION_PROFILE_SCOPE = "work:profile:resident"


async def authorize_resident_profile(
    config_path: str | Path,
    *,
    project_ref: str,
    wait_seconds: float = 600.0,
    no_open: bool = False,
    callback_port: int | None = None,
    device: bool = False,
    replace_card: bool = False,
    device_presenter: Any = None,
) -> dict[str, Any]:
    """W1082 v3: this machine's resident Card for one project, approved by a project admin on their own device.

    An OAuth automation Card in native custody, scope ``work:profile:resident`` (the board's descriptor profile with
    exactly the serving operations). It names no worker: the login relay service holds it, with zero agent sessions.
    The profile is recorded in ``residents.json`` beside the host config once the consent succeeds; the relay starts
    serving on its next cycle. The board binds it on its first register when its grantor is a project admin.
    """

    from . import relay_resident

    path = Path(config_path).expanduser().resolve()
    project = str(project_ref or "").strip()
    if not project.startswith("work:project:"):
        raise DomainError("work_resident_project_invalid", "Name the project as work:project:<id>.", status=400)
    if device and (no_open or callback_port is not None):
        raise DomainError("oauth_device_option_conflict",
                          "Device authorization does not use --callback-port or --no-open.", status=400)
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
    profile_name = relay_resident.resident_profile_name(config.host_id, config.profile_scope, project)
    sys.stderr.write(f"Authorizing the Project Board resident of {config.host_label or config.host_id} for {project} "
                     f"({config.target_id}).\n"
                     "A project admin approves it; the credential stays in this machine's native custody for the "
                     "login relay.\n")
    sys.stderr.flush()
    existing = services.profiles.get(profile_name)
    previous = ""
    if existing is not None:
        if existing.endpoint.rstrip("/") != config.endpoint.rstrip("/"):
            raise DomainError("work_relay_profile_endpoint_mismatch",
                              "The resident profile points at a different governed MCP endpoint.", status=409,
                              details={"profile": profile_name})
        if not replace_card:
            try:
                await services.profile_service.probe_profile(profile_name)
            except Exception as exc:  # noqa: BLE001 - named, never the credential
                raise DomainError(
                    "work_resident_reauthorization_required",
                    "This machine's resident Card could not be proved; run the command again with --replace-card.",
                    status=409, details={"profile": profile_name,
                                         "cause": str(getattr(exc, "code", "") or type(exc).__name__)}) from exc
            relay_resident.set_resident(path, project_ref=project, profile=profile_name)
            return {"action": "already_authorized", "project_ref": project, "profile": profile_name,
                    "access_id": existing.access_id, "message": f"Card {existing.access_id} is already connected."}
        # Review of #1087 (the W1140 order): the old Card is ended only after its replacement is approved.
        previous = str(existing.access_id or "")
        if services.profiles.get(f"{profile_name}.replacement") is not None:
            raise DomainError("work_relay_replacement_already_staged",
                              "A replacement resident Card is already staged from an earlier attempt; nothing was "
                              "changed. A project admin decides whether to keep it or revoke it in Connection Hub.",
                              status=409, details={"profile": profile_name})
    staging = f"{profile_name}.replacement" if previous else profile_name
    oauth = services.oauth_profile_sessions
    if oauth is None:
        raise DomainError("oauth_profiles_unavailable",
                          "OAuth-backed caller profiles are unavailable in this process.", status=500)
    options: dict[str, Any] = {}
    if device:
        options["device"] = True
        options["device_presenter"] = device_presenter or _device_authorization_presenter
    elif no_open:
        options["browser_opener"] = _manual_browser_opener
    if callback_port is not None and not device:
        options["callback_port"] = callback_port
    try:
        result = await oauth.authorize(
            name=staging,
            endpoint=config.endpoint,
            scope=RESIDENT_AUTHORIZATION_PROFILE_SCOPE,
            client_name=relay_resident.resident_client_name(config, project),
            client_metadata=relay_resident.resident_client_metadata(config, project),
            timeout_seconds=max(30.0, min(float(wait_seconds), 1800.0)),
            **options,
        )
    except Exception as exc:
        raise _connection_hub_error(exc) from exc
    if previous:
        try:
            await services.profile_service.disconnect(profile_name, force=True)
        except Exception as exc:  # noqa: BLE001 - both Cards are kept; the admin decides
            raise DomainError(
                "work_resident_replacement_staged_old_card_kept",
                "The new resident Card is approved and kept under its staging profile; the old Card could not be "
                "revoked, so it still serves. A project admin revokes the old Card in Connection Hub, then runs "
                "this command again.",
                status=409,
                details={"profile": profile_name, "staging_profile": staging, "access_id": previous,
                         "new_access_id": str(result.profile.access_id or ""),
                         "cause": str(getattr(exc, "code", "") or type(exc).__name__)}) from exc
        staged = services.profiles.remove(staging)
        moved = replace(staged, name=profile_name)
        try:
            services.profiles.add(moved)
        except Exception:
            services.profiles.add(staged)
            raise
    relay_resident.set_resident(path, project_ref=project, profile=profile_name)
    access_id = str(result.profile.access_id or "")
    return {"action": "replaced_card" if previous else "authorized", "project_ref": project,
            "profile": profile_name, "access_id": access_id, "previous_access_id": previous,
            "message": f"Authorized resident Card {access_id}; the relay serves {project} from its next cycle."}


__all__ = [
    "COORDINATOR_AUTHORIZATION_PROFILE_SCOPE",
    "PROFILE_METADATA_ABSENT",
    "PROFILE_METADATA_PRESENT",
    "WORKER_AUTHORIZATION_PROFILE_SCOPE",
    "authorization_command",
    "authorization_observation",
    "authorize_worker_profile",
    "authorize_resident_profile",
    "RESIDENT_AUTHORIZATION_PROFILE_SCOPE",
    "worker_scope_request",
    "inspect_profile_metadata",
]
