"""Which first-run step this machine and this session are at, read in one call.

A new user installs `pb`, starts a coding agent and tells it to use the worker
skill. The agent then has to know where the user is: nothing configured, a
machine that is set up while this session attends nothing, or a session that is
already at work. Before this, that took four commands with four shapes
(`worker whoami`, `host inspect`, `relay-service status`, `worker inspect`),
and the skill told the agent to report an unconfigured machine and stop.

`pb status` reads the same sources those commands read, never writes, never
calls the server, and works on a machine with no configuration at all. It
names one of three states and the next step for it, and says which steps are
the user's to approve. The guided flow in the skill's first-run reference is
keyed to these names.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Mapping

from .host_config import (
    HostRelayConfig,
    client_runtime_root,
    default_pointer_path,
    resolve_host_config_path,
)
from .io import read_json
from .relay_channel_status import channel_status
from .relay_pacing import channel_pending_refusal, channel_reconnect_state
from .relay_source import describe_source
from .relay_service import CLIENT_SOURCE_PATHS
from ..contract.errors import DomainError

SCHEMA = "problem-board.first-run-status.v1"

MACHINE_NOT_CONFIGURED = "machine_not_configured"
SESSION_NOT_ATTENDING = "session_not_attending"
SESSION_ATTENDING = "session_attending"
# Configured and installed, but the relay process is not running. Distinct
# from machine_not_configured: the answer is a start, never a reinstall, and
# the relay may have been stopped on purpose.
RELAY_STOPPED = "relay_stopped"
# The channel is enrolled and authorized, but the relay is reconnecting it
# after a failure, so it cannot reach the board right now. Distinct from
# attending: its next step is to wait for the relay's own retry.
SESSION_RECONNECTING = "session_reconnecting"
STATES = (
    MACHINE_NOT_CONFIGURED,
    RELAY_STOPPED,
    SESSION_NOT_ATTENDING,
    SESSION_RECONNECTING,
    SESSION_ATTENDING,
)

# `inspect_profile_metadata` reports this when the profile holds its authorization
# metadata (authorization.PROFILE_METADATA_PRESENT). Anything else needs `pb worker authorize`.
AUTHORIZED = "relay_observation_pending"
CHANNEL_ACTIVE = "active"

# The one home for what endpoint, tenant, project and target name mean.
IDENTIFIERS_DOC = (
    "the installed problem-board-worker reference first-run.md, section "
    "\"What The Setup Coordinates Mean\""
)


def configured_targets(root: Path | None = None) -> list[dict[str, Any]]:
    """Every relay configuration on this machine, as non-secret coordinates."""

    base = (root or client_runtime_root()) / "problem-board" / "targets"
    targets: list[dict[str, Any]] = []
    if not base.is_dir():
        return targets
    for path in sorted(base.glob("*/*/apps/*/hosts/*/relay.json")):
        try:
            config = HostRelayConfig.load(path)
        except Exception as exc:  # a damaged file is reported, never hidden
            targets.append({"config": str(path), "readable": False, "error": type(exc).__name__})
            continue
        targets.append(
            {
                "config": str(path),
                "readable": True,
                "target_id": config.target_id,
                "endpoint": config.endpoint,
                "tenant": config.tenant,
                "platform_project": config.platform_project,
                "host_id": config.host_id,
                "host_label": config.host_label,
                "workers": len(config.workers),
            }
        )
    return targets


def _default_config(explicit: str | None) -> str:
    if explicit:
        return str(Path(explicit).expanduser().resolve())
    try:
        return str(resolve_host_config_path(None))
    except DomainError:
        pointer = read_json(default_pointer_path(), required=False)
        return str(pointer.get("config") or "")


def _relay(config_path: str) -> dict[str, Any]:
    try:
        from .relay_service import RelayService

        status = RelayService.create(config_path).status()
    except Exception as exc:
        return {"installed": False, "running": False, "error": str(getattr(exc, "code", "") or type(exc).__name__)}
    return {
        "installed": bool(status.get("installed")),
        "running": bool(status.get("running")),
        "service_id": str(status.get("service_id") or ""),
        "source_mode": str(status.get("source_mode") or ""),
        "source": dict(status.get("source") or {}),
        "startup_source": dict(
            (status.get("startup_record") or {}).get("source") or {}
        ),
    }


def _client_source() -> dict[str, Any]:
    source = describe_source(Path(__file__), scope_paths=CLIENT_SOURCE_PATHS)
    return {
        "pinned": source.get("mode") in {"released", "snapshot"},
        "source": source,
    }


def _session(config: HostRelayConfig, identity: Any, read_worker: Callable[[str], Mapping[str, Any]], inspect_profile: Callable[..., Mapping[str, Any]]) -> dict[str, Any]:
    channel = config.worker(identity)
    session: dict[str, Any] = {
        "worker_name": identity.worker_name,
        "worker_identity": identity.worker_identity,
        "enrolled": channel is not None,
    }
    if channel is None:
        return session
    session["alias"] = channel.worker_alias
    session["profile"] = channel.profile
    # The relay's own record of whether this channel works: `active`,
    # `pending_authorization` (its credential was refused, it cannot reach the
    # board) or `disabled`. Attendance recorded earlier does not mean it works now.
    session["channel_state"] = channel.state
    try:
        authorization = dict(inspect_profile(config, channel.profile))
    except Exception as exc:
        authorization = {"state": str(getattr(exc, "code", "") or type(exc).__name__)}
    session["authorization"] = str(authorization.get("state") or "")
    session["card"] = str(authorization.get("access_id") or "")
    try:
        worker = dict(read_worker(identity.worker_name) or {})
    except Exception:
        worker = {}
    session["attended_project_refs"] = list(worker.get("attended_project_refs") or [])
    session["control_plane_state"] = str(worker.get("control_plane_state") or "")
    return session


def _next_step(state: str, *, config: str, relay: Mapping[str, Any], session: Mapping[str, Any] | None) -> dict[str, Any]:
    if state == MACHINE_NOT_CONFIGURED and not config:
        return {
            "step": "configure_target",
            "command": "pb setup --target-id <label> --endpoint <url> --host-id <id> --host-label <label> --allow-root <folder>",
            "approval": "user",
            "explain": IDENTIFIERS_DOC,
        }
    if state == SESSION_RECONNECTING and session is not None:
        connection = dict(session.get("connection") or {})
        if connection.get("attempt_in_progress") is True:
            # W461: the scheduled time has passed while the attempt runs.
            when = (
                "Its attempt has been running since "
                f"{connection.get('attempt_started_at') or 'just now'}."
            )
        else:
            when = (
                "It retries on its own at "
                f"{connection.get('next_attempt_at') or 'its next cycle'}."
            )
        return {
            "step": "wait_for_reconnect",
            "command": "",
            "approval": "none",
            "explain": (
                "The relay is reconnecting this channel after "
                f"{connection.get('reason') or 'a failure'} (attempt "
                f"{connection.get('attempts') or 0}). {when} Until then "
                "pb coordinate refuses at once with work_coordinate_channel_reconnecting. "
                "This does not indicate that re-authorization is needed."
            ),
        }
    if state == RELAY_STOPPED:
        return {
            "step": "start_relay",
            "command": "pb relay-service start",
            "approval": "user",
            "explain": "The relay is installed but not running. It may have been stopped on purpose (for maintenance or a coordinated restart), so ask before starting it.",
        }
    if state == MACHINE_NOT_CONFIGURED:
        return {
            "step": "install_relay",
            "command": "pb relay-service install",
            "approval": "user",
            "explain": "procedures/first-time-setup.md, section 4. Start The Machine Relay",
        }
    if state == SESSION_NOT_ATTENDING and session is None:
        return {
            "step": "identify_session",
            "command": "pb status --runtime-kind <codex|claude-code> --runtime-session-id <session>",
            "approval": "none",
            "explain": "The machine is set up. Run status again with this agent session's identity to see its own step.",
        }
    if state == SESSION_NOT_ATTENDING and not session.get("enrolled"):
        return {
            "step": "enroll_session",
            "command": "pb worker listen --runtime-kind <kind> --runtime-session-id <session> --alias <alias>",
            "approval": "none",
            "explain": "procedures/first-time-setup.md, section 5. Enroll One User-Started Agent Session",
        }
    if state == SESSION_NOT_ATTENDING and session.get("channel_state") == "disabled":
        return {
            "step": "channel_disabled",
            "command": "",
            "approval": "user",
            "explain": "The operator disabled this worker's channel on this machine. Ask them whether it should be enabled again.",
        }
    if state == SESSION_NOT_ATTENDING and (
        session.get("authorization") != AUTHORIZED
        or session.get("channel_state") == "pending_authorization"
    ):
        refusal = dict(session.get("refusal") or {})
        if (session.get("authorization") == AUTHORIZED and session.get("attended_project_refs")
                and refusal.get("credential") is not True and not refusal.get("connection_hub_error")):
            # W1140: an authorized agent that attends projects, with no credential refusal on record, is not asked to
            # authorize again; the relay rechecks a parked channel by itself within a minute (a plain authorize
            # answered already_authorized in the field, and --replace-card broke a live Card).
            return {
                "step": "wait_for_recheck",
                "command": "",
                "approval": "none",
                "explain": "The relay is checking this agent's Card again by itself; nothing to do now.",
            }
        if (refusal.get("connection_hub_error") and refusal.get("credential") is not True
                and session.get("authorization") == AUTHORIZED):
            cause = refusal.get("connection_hub_error") or refusal.get("reason") or "channel refusal"
            retry = dict(refusal.get("retry") or {})
            return {
                "step": "resolve_channel_refusal" if refusal.get("permanent") else "wait_for_reconnect",
                "command": "",
                "approval": "none",
                "explain": (
                    f"The relay recorded {cause}. This does not indicate a credential refusal. "
                    "Report this code to the project coordinator to resolve the server-side failure. "
                    f"The relay retries at {retry.get('next_attempt_at') or 'its next scheduled attempt'}; "
                    "no new authorization is indicated."
                ),
            }
        if refusal.get("credential") is True:
            when = f" at {refusal.get('refused_at')}" if refusal.get("refused_at") else ""
            explain = (
                "The server refused this agent's Card credential "
                f"({refusal.get('reason') or 'credential refused'}{when}). Retrying "
                "will not help. Only the operator can fix it: ask them to run this "
                "command in this agent's session and open the printed link on "
                "their own device (W457)."
            )
        else:
            explain = "procedures/first-time-setup.md, section 6. Authorize That Worker's Profile"
        return {
            "step": "authorize_profile",
            "command": f"pb worker authorize {session.get('profile') or '<profile>'} --device",
            "approval": "user",
            "explain": explain,
        }
    if state == SESSION_NOT_ATTENDING:
        return {
            "step": "attend_project",
            "command": "",
            "approval": "user",
            "explain": "procedures/first-time-setup.md, section 8. Create And Exercise The First Project (a project links this worker in the board)",
        }
    return {"step": "none", "command": "", "approval": "none", "explain": ""}


def _claude_unattended(loaded: HostRelayConfig | None, home: Path | None = None) -> list[dict[str, Any]]:
    """W1167: for each Claude profile this machine's install covers, whether a session nobody watches can still
    stop at a prompt: the unattended settings (on, off or missing) and the agents' workspace trust. Read-only;
    empty on a machine with no Claude profile."""

    from .claude_settings import unattended_state
    from .procedures import claude_config_roots

    from .claude_settings import agent_profiles

    home = home or Path.home()
    folder = loaded.effective_agent_workspace_root if loaded is not None else ""
    agents = agent_profiles(loaded.workers if loaded is not None else ())
    roots = list(claude_config_roots(home))
    seen = {os.path.realpath(root) for root in roots}
    roots += [Path(folder_) for folder_ in sorted(agents) if folder_ not in seen]  # every agent profile here
    return [unattended_state(root, home=home, folder=folder or None, agents=agents)
            for root in roots if Path(root).is_dir()]


def _broken_workspace_hooks(root: Path) -> list[dict[str, str]]:
    """Inspect installed PM Center wrappers in agent and project workspace clones."""
    import re
    import shlex

    from .project_connect import HOOK_MARK

    def clones(folder: Path, depth: int):
        if (folder / ".git").is_dir():
            yield folder
            return
        if depth:
            try:
                children = sorted(folder.iterdir())
            except OSError:
                return
            for child in children:
                if child.name.startswith(".") or child.name in {"wt", "rv", "scratch"}:
                    continue
                if not child.is_symlink() and child.is_dir():
                    yield from clones(child, depth - 1)

    issues = []
    for clone in clones(root, 3):
        for name in ("pre-commit", "post-merge", "post-rewrite"):
            hook = clone / ".git" / "hooks" / name
            try:
                body = hook.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if not any(line.startswith(HOOK_MARK) for line in body.splitlines()):
                continue
            match = re.search(r'^exec sh "([^"\n]+/knowledge/hooks/(?:pre-commit|post-pull))" "\$@"$', body, re.M)
            if match is None:
                continue
            target = Path(match.group(1))
            if not target.is_absolute() or target.is_file():
                continue
            issues.append({
                "hook": str(hook),
                "target": str(target),
                "fix": f"cd {shlex.quote(str(clone))} && sh src/project-mgmt@1-0/knowledge/hooks/install",
            })
    return issues


def first_run_status(
    *,
    config: str | None = None,
    identity: Any = None,
    targets_root: Path | None = None,
    relay_reader: Callable[[str], Mapping[str, Any]] | None = None,
    worker_reader: Callable[[HostRelayConfig], Callable[[str], Mapping[str, Any]]] | None = None,
    profile_inspector: Callable[..., Mapping[str, Any]] | None = None,
    prerequisites: Mapping[str, Any] | None = None,
    claude_home: Path | None = None,
) -> dict[str, Any]:
    """Read the machine and session state and name the first-run step. Read-only.

    ``claude_home``, when given, adds ``machine.claude_unattended`` (W1167): each Claude profile's unattended
    settings and workspace trust under that home.

    ``prerequisites`` is the machine's check (prerequisites.check_prerequisites,
    W304): reported under ``machine``, and on a machine not configured yet a
    missing one is named first, as ``next.before`` (``prepare_machine``);
    ``next.step`` stays the same, so nothing keyed to it changes.
    """

    targets = configured_targets(targets_root)
    config_path = _default_config(config)
    relay: dict[str, Any] = {"installed": False, "running": False}
    loaded: HostRelayConfig | None = None
    if config_path and Path(config_path).is_file():
        try:
            loaded = HostRelayConfig.load(config_path)
        except Exception:
            loaded = None
        relay = dict((relay_reader or _relay)(config_path))
    else:
        config_path = ""

    session: dict[str, Any] | None = None
    if loaded is not None and identity is not None:
        if worker_reader is None:
            from .store import SharedFieldStore

            reader = SharedFieldStore(loaded.field_root).read_worker
        else:
            reader = worker_reader(loaded)
        if profile_inspector is None:
            from .authorization import inspect_profile_metadata

            inspector = inspect_profile_metadata
        else:
            inspector = profile_inspector
        session = _session(loaded, identity, reader, inspector)
        if session.get("channel_state") == "pending_authorization":
            refusal = channel_pending_refusal(config_path, identity.worker_name)
            if refusal is not None:
                session["refusal"] = refusal
        if session.get("channel_state") == CHANNEL_ACTIVE:
            # Pacing distinguishes unavailable transport from uncertainty on
            # a retained socket. Neither observation proves current liveness.
            reconnect = channel_reconnect_state(config_path, identity.worker_name)
            if reconnect is not None:
                if reconnect.get("state") != "degraded":
                    session["channel_state"] = "reconnecting"
                session["connection"] = reconnect
            # W1116: a further project whose own Card the relay cannot connect gets no mail; say so.
            status_record = channel_status(config_path, identity.worker_name) or {}
            unavailable = list(status_record.get("project_cards_unavailable") or [])
            # W1140: a project the board refuses this agent's Card for is that project's alone.
            refused = list(status_record.get("projects_refused") or [])
            if refused:
                session["projects_refused"] = refused
            if unavailable:
                session["project_cards_unavailable"] = unavailable

    if loaded is None or not relay.get("installed"):
        state = MACHINE_NOT_CONFIGURED
    elif not relay.get("running"):
        state = RELAY_STOPPED
    elif session is not None and session.get("channel_state") == "reconnecting":
        state = SESSION_RECONNECTING
    elif (
        session is not None
        and session.get("channel_state") == CHANNEL_ACTIVE
        and session.get("attended_project_refs")
    ):
        state = SESSION_ATTENDING
    else:
        state = SESSION_NOT_ATTENDING

    result: dict[str, Any] = {
        "schema": SCHEMA,
        "state": state,
        "machine": {
            "default_config": config_path,
            "targets": targets,
            "relay": relay,
            "client": _client_source(),
        },
        "session": session,
        "next": _next_step(state, config=config_path, relay=relay, session=session),
    }
    if loaded is not None and loaded.effective_agent_workspace_root:
        result["machine"]["broken_pm_center_hooks"] = _broken_workspace_hooks(
            Path(loaded.effective_agent_workspace_root)
        )
    if prerequisites is not None:
        result["machine"]["prerequisites"] = dict(prerequisites)
        missing = list(prerequisites.get("missing") or ())
        if state == MACHINE_NOT_CONFIGURED and missing:
            needs_admin = list(prerequisites.get("needs_admin") or ())
            result["next"]["before"] = {
                "step": "prepare_machine",
                "approval": "admin" if needs_admin else "user",
                "missing": missing,
                "needs_admin": needs_admin,
                "explain": (
                    "This machine lacks " + ", ".join(missing) + ". Each item under "
                    "machine.prerequisites.checked names why it is needed, what works without it, "
                    "and the exact fix; "
                    + ("any administrator account on this machine can run the admin fixes. " if needs_admin else "")
                    + "Fix them, or continue knowingly, then run pb status again."
                ),
            }
    unattended = _claude_unattended(loaded, claude_home) if claude_home is not None else []
    if unattended:
        result["machine"]["claude_unattended"] = unattended
    if loaded is not None:
        result["machine"]["default_target"] = {
            "target_id": loaded.target_id,
            "endpoint": loaded.endpoint,
            "tenant": loaded.tenant,
            "platform_project": loaded.platform_project,
            "host_id": loaded.host_id,
            "host_label": loaded.host_label,
        }
    return result
