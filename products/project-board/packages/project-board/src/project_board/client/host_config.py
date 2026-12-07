from __future__ import annotations

import logging
import os
import re
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from ..contract.errors import DomainError
from ..contract.worker_identity import (
    WorkerSessionIdentity,
    normalize_worker_alias,
)
from .agent_session import default_profile_name
from .io import atomic_write_json, component, exclusive_lock, read_json, utc_now
from .journals import repository_entries, repository_entry
from .message_timing import MessageTimingConfig

PROFILE_LOG = logging.getLogger("project_board.relay.project_profiles")


def log_project_profile_change(worker: str, project: str, profile: str, reason: str) -> None:
    """W1140: every change to a further project's Card mapping is one WARNING line (worker, project, profile,
    reason), so a lost mapping is never silent again. Names and refs only, never a credential."""

    PROFILE_LOG.warning("Problem Board project profile %s worker=%s project=%s profile=%s",
                        reason, worker or "-", project or "-", profile or "-")


# W1060: an agent attends at most 3 projects of its owner (operator, 2 Dec): the
# first on its base Card, at most two more on Cards of their own.
MAX_PROJECT_PROFILES = 2


WORKSPACE_LAYOUT_PER_PROJECT = "per_project"


def _workspace_layout(value: Any) -> str:
    layout = str(value or "").strip()
    if layout not in ("", WORKSPACE_LAYOUT_PER_PROJECT):
        raise DomainError("work_relay_config_invalid", "worker.workspace_layout must be per_project or absent.")
    return layout


def project_workspace_folder(agent_folder: str | Path, project_ref: str) -> str:
    """``<alias>/<project id>/``: one project's own folder inside the agent's common folder (W1060)."""

    project = str(project_ref or "").strip()
    project_id = project[len("work:project:"):] if project.startswith("work:project:") else project
    if not project_id or "/" in project_id or project_id in {".", ".."} or not project_id.isprintable():
        raise DomainError("field_project_ref_invalid", "A project folder needs a plain project id.")
    return str(Path(agent_folder) / project_id)


def _project_profiles(value: Any, *, base: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise DomainError("work_relay_config_invalid", "worker.project_profiles must be an object.")
    result: dict[str, str] = {}
    for raw_project, raw_profile in value.items():
        project = str(raw_project or "")
        if not project or project != project.strip() or len(project) > 256 or not project.isprintable():
            raise DomainError("work_relay_config_invalid", "worker.project_profiles names an invalid project.")
        result[project] = component(_required(raw_profile, "worker.project_profiles"), field="profile")
    profiles = list(result.values())
    if len(profiles) != len(set(profiles)) or str(base or "") in profiles:
        raise DomainError(
            "work_relay_config_invalid",
            "Each project profile is distinct from the base profile and from every other project's.",
        )
    if len(result) > MAX_PROJECT_PROFILES:
        raise DomainError("work_relay_config_invalid", "An agent attends at most 3 projects.")
    return result


def _attended_projects(value: Any, profiles: Mapping[str, str] | Sequence[str], *,
                       field_name: str = "worker.project_profiles_attended") -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or any(str(item) not in profiles for item in value):
        raise DomainError(
            "work_relay_config_invalid",
            f"{field_name} lists only projects that have a profile and were attended.",
        )
    return tuple(sorted({str(item) for item in value}))


def _message_timing_config(value: Any) -> MessageTimingConfig:
    try:
        return MessageTimingConfig.from_mapping(value)
    except ValueError as exc:
        raise DomainError("work_relay_config_invalid", str(exc)) from exc


HOST_CONFIG_SCHEMA = "problem-board.host-relay-config.v2"
HOST_CONFIG_POINTER_SCHEMA = "problem-board.host-relay-default.v1"
HOST_CONFIG_BUNDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$")
DEFAULT_CONTROL_KINDS = (
    "assign",
    # W1068: one PM Center console read, served by the relay (relay_core_view).
    "core.view",
    "journal.catalog",
    "journal.read",
    "mail",
    "materialize",
    "ping",
    "project.file.read",
    "project.report",
    "replan",
    "request",
    "resume",
    "stop",
)

# Which teammates may mail the agents on a new host. The board already lets
# only a worker that shares a project address another, so this is the host
# owner's second gate. Empty refuses every peer until the owner opts in
# (`pb host configure --allow-peer-worker <name>` or "*"), which on
# 2026-09-24 left a new agent unable to receive its coordinator's mail
# (W304 finding 38). The default for new hosts is the operator's decision.
# Operator ruling, 2026-09-26 (W304 decision 3): a new host accepts mail from
# any worker the board delivers. The board lets agents that share a project
# address each other, and anyone who knows an agent's exact stable name mail it
# while it attends no project, so "*" grants nothing beyond that;
# `pb host configure --deny-all-peers` or named workers narrow it.
DEFAULT_ALLOWED_PEER_WORKERS: tuple[str, ...] = ("*",)


def _required(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise DomainError("work_relay_config_invalid", f"Relay config requires {field}.")
    return text


def _agent_root(value: str, allowed_roots: Sequence[Any]) -> str:
    """The configured agent workspace root, which must lie inside an approved work root."""

    if not value:
        return ""
    root = _absolute(value, "agent_workspace.root")
    if not any(is_inside(root, str(item)) for item in allowed_roots or []):
        raise DomainError(
            "work_relay_config_invalid",
            "agent_workspace.root must lie inside an approved work root.",
            details={"agent_workspace_root": str(root)},
        )
    return str(root)


def _absolute(value: Any, field: str) -> Path:
    path = Path(_required(value, field)).expanduser()
    if not path.is_absolute():
        raise DomainError(
            "work_relay_config_invalid", f"{field} must be an absolute LOCAL path."
        )
    return path.resolve()


def _endpoint(value: Any) -> str:
    endpoint = _required(value, "target.endpoint")
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise DomainError(
            "work_relay_config_invalid",
            "target.endpoint must be an absolute HTTP or HTTPS MCP endpoint.",
        )
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise DomainError(
            "work_relay_config_invalid",
            "target.endpoint cannot contain credentials, query parameters, or a fragment.",
        )
    return endpoint.rstrip("/")


def _bundle_id(value: Any) -> str:
    bundle_id = str(value or "problem-board@1-0").strip()
    if not HOST_CONFIG_BUNDLE_RE.fullmatch(bundle_id):
        raise DomainError(
            "work_relay_config_invalid",
            "target.bundle_id contains unsupported characters.",
        )
    return bundle_id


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


# The old names describe a polling design this relay does not have. A relay.json
# written before the rename still carries them, and a host that stops reading
# them would silently fall back to the default ceiling, which is the exact
# invisible slowdown this rename exists to prevent. So both are read and only
# the new one is written.
_CEILING_KEYS = ("reconcile_ceiling_seconds", "poll_interval_seconds")
_IDLE_CEILING_KEYS = ("idle_reconcile_ceiling_seconds", "idle_poll_interval_seconds")


def _declared(relay: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = relay.get(key)
        if value:
            return value
    return None


def _reconcile_ceiling(relay: Mapping[str, Any]) -> int:
    return max(5, min(int(_declared(relay, _CEILING_KEYS) or 60), 86_400))


# W943 F2-A: how often mailbox reconciliation runs for an unchanged recipient
# view. A change of the view runs it on the next heartbeat regardless.
DEFAULT_MAILBOX_RECONCILE_INTERVAL_SECONDS = 300


def mailbox_reconcile_interval(relay: Mapping[str, Any]) -> int:
    # A value that is not a number falls back to the default rather than
    # stopping the relay from reading its config.
    try:
        declared = int(relay.get("mailbox_reconcile_interval_seconds") or 0)
    except (TypeError, ValueError):
        declared = 0
    if declared <= 0:
        return DEFAULT_MAILBOX_RECONCILE_INTERVAL_SECONDS
    return max(30, min(declared, 86_400))


def _idle_reconcile_ceiling(relay: Mapping[str, Any]) -> int:
    # Push wakes the relay immediately. This ceiling is the reconciliation
    # fallback when no project currently addresses the worker.
    active = _reconcile_ceiling(relay)
    declared = int(_declared(relay, _IDLE_CEILING_KEYS) or max(active, 120))
    return max(active, min(declared, 86_400))


# Every key WorkerChannelConfig reads; any other key in a worker row is kept in ``extra`` (W1140).
_WORKER_KEYS = frozenset({
    "runtime_kind", "runtime_session_id", "worker_identity", "worker_name", "profile", "alias", "capabilities",
    "state", "working_directory", "runtime_launch", "claude_profile", "project_profiles", "workspace_layout",
    "project_profiles_attended", "project_profiles_absent",
})


@dataclass(frozen=True)
class WorkerChannelConfig:
    runtime_kind: str
    runtime_session_id: str
    worker_identity: str
    worker_name: str
    profile: str
    worker_alias: str
    capabilities: tuple[str, ...]
    state: str
    # Captured when this exact session enrolls. It stays in the LOCAL host
    # config and lets the relay rebuild a useful resume command later.
    working_directory: str = ""
    # How the runtime was actually started (W304 finding 29): {argv, cwd,
    # tmux_session, captured_at}, captured at `pb worker listen`.
    runtime_launch: Mapping[str, Any] = field(default_factory=dict)
    # W763: the Claude account profile this session is bound to
    # ({config_dir, email, account_id, executable, bound_by, bound_at}) or
    # why it is not ({state, reason}); see claude_profile.
    claude_profile: Mapping[str, Any] = field(default_factory=dict)
    # W1060: this session's Card per further project ({project_ref: profile}).
    # The first project uses ``profile``; each further one has its own Card from
    # the owner's consent, so its bearer is presented for that project only.
    project_profiles: Mapping[str, str] = field(default_factory=dict)
    # W1060 (operator: "<root>/<alias>/ for that common use and <root>/<alias>/<project>/
    # ... for per project"): "per_project" once this agent's first project moved into its
    # own folder (pb worker workspace-migrate); further projects always use their folder.
    workspace_layout: str = ""

    # W1060 R1: the further projects the board has shown this agent attending. A
    # project that leaves this set (the owner's unlink) has its profile removed.
    project_profiles_attended: tuple[str, ...] = ()
    # Attended projects one successful attendance read did not show. A second
    # consecutive such read forgets the profile; one partial read never does.
    project_profiles_absent: tuple[str, ...] = ()
    # W1140: the row's keys this version does not know, written back unchanged. relay.json is shared by every
    # session on the host, and each write re-serializes every row: a pb of another release must never erase a
    # field it does not know (an older one dropped every further project's Card mapping this way).
    extra: Mapping[str, Any] = field(default_factory=dict, compare=False)

    def uses_project_folder(self, project_ref: str) -> bool:
        """Whether ``project_ref``'s files live in ``<alias>/<project>/`` rather than ``<alias>/``."""
        return self.workspace_layout == WORKSPACE_LAYOUT_PER_PROJECT or str(project_ref or "") in self.project_profiles

    def all_profiles(self) -> tuple[str, ...]:
        return (self.profile, *self.project_profiles.values())

    def profile_for(self, project_ref: str) -> str:
        """The profile whose Card acts in ``project_ref``: its own, else the base."""
        return self.project_profiles.get(str(project_ref or "").strip(), self.profile)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "WorkerChannelConfig":
        identity = WorkerSessionIdentity.create(
            value.get("runtime_kind"), value.get("runtime_session_id")
        )
        declared_identity = str(value.get("worker_identity") or identity.worker_identity)
        declared_name = str(value.get("worker_name") or identity.worker_name)
        if declared_identity != identity.worker_identity or declared_name != identity.worker_name:
            raise DomainError(
                "work_relay_worker_identity_invalid",
                "A worker channel's stable identity must be derived from runtime_kind and runtime_session_id.",
            )
        capabilities = value.get("capabilities") or []
        if isinstance(capabilities, (str, bytes, bytearray)) or not isinstance(
            capabilities, Sequence
        ):
            raise DomainError(
                "work_relay_config_invalid", "worker.capabilities must be an array."
            )
        state = str(value.get("state") or "active").strip().lower()
        if state not in {"active", "pending_authorization", "disabled"}:
            raise DomainError(
                "work_relay_config_invalid",
                "worker.state must be active, pending_authorization, or disabled.",
            )
        working_directory = str(value.get("working_directory") or "").strip()
        if working_directory:
            working_path = Path(working_directory).expanduser()
            if not working_path.is_absolute():
                raise DomainError(
                    "work_relay_config_invalid",
                    "worker.working_directory must be an absolute LOCAL path.",
                )
            working_directory = str(working_path.resolve())
        result = cls(
            runtime_kind=identity.runtime_kind,
            runtime_session_id=identity.runtime_session_id,
            worker_identity=identity.worker_identity,
            worker_name=identity.worker_name,
            profile=component(_required(value.get("profile"), "worker.profile"), field="profile"),
            worker_alias=normalize_worker_alias(value.get("alias")),
            capabilities=tuple(
                sorted({str(item).strip() for item in capabilities if str(item).strip()})
            ),
            state=state,
            working_directory=working_directory,
            runtime_launch=dict(value.get("runtime_launch") or {}) if isinstance(value.get("runtime_launch"), Mapping) else {},
            claude_profile=dict(value.get("claude_profile") or {}) if isinstance(value.get("claude_profile"), Mapping) else {},
            project_profiles=_project_profiles(value.get("project_profiles"), base=value.get("profile")),
            workspace_layout=_workspace_layout(value.get("workspace_layout")),
        )
        result = replace(result, project_profiles_attended=_attended_projects(
            value.get("project_profiles_attended"), result.project_profiles))
        result = replace(result, project_profiles_absent=_attended_projects(
            value.get("project_profiles_absent"), result.project_profiles_attended,
            field_name="worker.project_profiles_absent"))
        unknown = {str(key): item for key, item in value.items() if str(key) not in _WORKER_KEYS}
        return replace(result, extra=unknown) if unknown else result

    def to_mapping(self) -> dict[str, Any]:
        return {
            **{key: item for key, item in dict(self.extra).items() if key not in _WORKER_KEYS},
            "runtime_kind": self.runtime_kind,
            "runtime_session_id": self.runtime_session_id,
            "worker_identity": self.worker_identity,
            "worker_name": self.worker_name,
            "profile": self.profile,
            "alias": self.worker_alias,
            "capabilities": list(self.capabilities),
            "state": self.state,
            **(
                {"working_directory": self.working_directory}
                if self.working_directory
                else {}
            ),
            **({"runtime_launch": dict(self.runtime_launch)} if self.runtime_launch else {}),
            **({"claude_profile": dict(self.claude_profile)} if self.claude_profile else {}),
            **({"project_profiles": dict(self.project_profiles)} if self.project_profiles else {}),
            **({"workspace_layout": self.workspace_layout} if self.workspace_layout else {}),
            **(
                {"project_profiles_attended": list(self.project_profiles_attended)}
                if self.project_profiles_attended
                else {}
            ),
            **(
                {"project_profiles_absent": list(self.project_profiles_absent)}
                if self.project_profiles_absent
                else {}
            ),
        }


# W1086: the machine's transcription switch when its host config does not name one. The operator, 2 Dec:
# "transcription capability is on by default and can be off".
TRANSCRIBE_DEFAULT = True


@dataclass(frozen=True)
class HostRelayConfig:
    path: Path | None
    target_id: str
    endpoint: str
    tenant: str
    platform_project: str
    bundle_id: str
    field_root: Path
    connection_hub_state_root: Path | None
    host_id: str
    host_label: str
    host_kind: str
    relay_id: str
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
    workers: tuple[WorkerChannelConfig, ...]
    # Remote URL per alias, operator-declared, published so the board can link
    # portable repo: refs. Never a local path.
    source_repository_urls: tuple[tuple[str, str], ...] = ()
    # W262: (alias, read_root, read_ref) for each alias whose map entry names
    # the never-edited worktree the project's setup is read from.
    source_read_roots: tuple[tuple[str, str, str], ...] = ()
    # W262: where each agent's own workspace lives, one folder per agent
    # (``pb host configure --agent-workspace-root``); unset, the first approved
    # work root. See ``agent_workspace_root``.
    agent_workspace_root: str = ""
    # W423: whether the automatic workspace sweep (session start, idle, review
    # decision) removes finished trees on this host, or only reports what it
    # would remove. Off until the operator turns it on for the host
    # (``pb host configure --workspace-sweep-auto-apply``).
    workspace_sweep_auto_apply: bool = False
    # W1086: whether this machine transcribes its person's recordings. The operator: "transcription capability is on
    # by default and can be off" (``pb host configure --transcribe off``).
    transcribe: bool = TRANSCRIBE_DEFAULT
    # W1177: a line set by hand with ``pb host configure --agent-line``. Run no longer reads it: it starts the
    # lines Set up on a machine prints (``machine_agents.run_script``). Kept until the machine row's own choice
    # (W1177 B3) replaces it, then removed with its option.
    agent_lines: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # Paths the sweep never removes, beyond the installed pb client.
    workspace_sweep_protected: tuple[str, ...] = ()
    # W423: where runtime-window database backups live on this host, one
    # folder per project with its manifest (``pb host configure
    # --backup-root``). Unset, nothing is created: the operator chooses it.
    backup_root: str = ""
    message_timing: MessageTimingConfig = MessageTimingConfig()
    # W943 F2-A: relay.json ``mailbox_reconcile_interval_seconds``.
    mailbox_reconcile_interval_seconds: int = DEFAULT_MAILBOX_RECONCILE_INTERVAL_SECONDS

    @property
    def effective_agent_workspace_root(self) -> str:
        """The configured agent workspace root, else the first approved work root."""

        return self.agent_workspace_root or (self.allowed_roots[0] if self.allowed_roots else "")

    def repository_mapping(self) -> dict[str, Any]:
        """The repository map entries, read roots included, for ``RepositoryMap``."""

        return repository_entries(self.source_repositories, self.source_read_roots)

    @property
    def profile_scope(self) -> str:
        return "|".join(
            (
                self.endpoint,
                self.tenant,
                self.platform_project,
                self.bundle_id,
            )
        )

    @classmethod
    def from_mapping(
        cls, value: Mapping[str, Any], *, path: Path | None = None
    ) -> "HostRelayConfig":
        if value.get("schema") != HOST_CONFIG_SCHEMA:
            raise DomainError(
                "work_relay_config_invalid", "The host relay config schema is unsupported."
            )
        forbidden = _secret_fields(value)
        if forbidden:
            raise DomainError(
                "work_relay_secret_in_config",
                "Host relay config stores profile names and never credentials.",
                details={"fields": sorted(forbidden)},
            )
        target = value.get("target") if isinstance(value.get("target"), Mapping) else {}
        host = value.get("host") if isinstance(value.get("host"), Mapping) else {}
        relay = value.get("relay") if isinstance(value.get("relay"), Mapping) else {}
        connection_hub = (
            value.get("connection_hub")
            if isinstance(value.get("connection_hub"), Mapping)
            else {}
        )
        journal = (
            value.get("journal_workspace")
            if isinstance(value.get("journal_workspace"), Mapping)
            else {}
        )
        receiver = (
            value.get("receiver_policy")
            if isinstance(value.get("receiver_policy"), Mapping)
            else {}
        )
        raw_workers = value.get("workers") or []
        if isinstance(raw_workers, (str, bytes, bytearray)) or not isinstance(
            raw_workers, Sequence
        ):
            raise DomainError("work_relay_config_invalid", "workers must be an array.")
        workers = tuple(
            WorkerChannelConfig.from_mapping(item)
            for item in raw_workers
            if isinstance(item, Mapping)
        )
        identities = [worker.worker_identity for worker in workers]
        profiles = [profile for worker in workers for profile in worker.all_profiles()]
        if len(identities) != len(set(identities)) or len(profiles) != len(set(profiles)):
            raise DomainError(
                "work_relay_config_invalid",
                "Each worker session and Connection Hub profile may appear once per host relay.",
            )
        host_kind = str(host.get("kind") or "local").strip().lower()
        if host_kind not in {"local", "hosted", "remote"}:
            raise DomainError(
                "work_relay_config_invalid", "host.kind must be local, hosted, or remote."
            )
        state_root_value = str(connection_hub.get("state_root") or "").strip()
        state_root = _absolute(state_root_value, "connection_hub.state_root") if state_root_value else None
        agent_workspace = value.get("agent_workspace") if isinstance(value.get("agent_workspace"), Mapping) else {}
        agent_root_value = str(agent_workspace.get("root") or "").strip()
        journal_root_value = str(journal.get("root") or "").strip()
        journal_root = _absolute(journal_root_value, "journal_workspace.root") if journal_root_value else None
        repositories = journal.get("source_repositories") or {}
        if not isinstance(repositories, Mapping):
            raise DomainError(
                "work_relay_config_invalid",
                "journal_workspace.source_repositories must be an object.",
            )
        try:
            entries = {
                alias: repository_entry(str(alias), raw)
                for alias, raw in repositories.items()
            }
        except DomainError as exc:
            raise DomainError(
                "work_relay_config_invalid", str(exc), details=dict(exc.details)
            ) from exc
        repository_urls = journal.get("source_repository_urls") or {}
        if not isinstance(repository_urls, Mapping):
            raise DomainError(
                "work_relay_config_invalid",
                "journal_workspace.source_repository_urls must be an object.",
            )
        roots = value.get("allowed_roots") or []
        if isinstance(roots, (str, bytes, bytearray)) or not isinstance(roots, Sequence):
            raise DomainError("work_relay_config_invalid", "allowed_roots must be an array.")
        kinds = receiver.get("allowed_control_kinds") or DEFAULT_CONTROL_KINDS
        peers = receiver.get("allowed_peer_workers")
        if peers is None:
            # A key the file never had takes the default; an explicit [] denies all.
            peers = list(DEFAULT_ALLOWED_PEER_WORKERS)
        if isinstance(kinds, (str, bytes, bytearray)) or not isinstance(kinds, Sequence):
            raise DomainError(
                "work_relay_config_invalid",
                "receiver_policy.allowed_control_kinds must be an array.",
            )
        if isinstance(peers, (str, bytes, bytearray)) or not isinstance(peers, Sequence):
            raise DomainError(
                "work_relay_config_invalid",
                "receiver_policy.allowed_peer_workers must be an array.",
            )
        result = cls(
            path=path,
            target_id=component(_required(target.get("id"), "target.id"), field="target.id"),
            endpoint=_endpoint(target.get("endpoint")),
            tenant=component(_required(target.get("tenant"), "target.tenant"), field="target.tenant"),
            platform_project=component(
                _required(target.get("project"), "target.project"), field="target.project"
            ),
            bundle_id=_bundle_id(target.get("bundle_id")),
            field_root=_absolute(value.get("field_root"), "field_root"),
            connection_hub_state_root=state_root,
            host_id=component(_required(host.get("id"), "host.id"), field="host.id"),
            host_label=_required(host.get("label"), "host.label"),
            host_kind=host_kind,
            relay_id=component(_required(relay.get("id"), "relay.id"), field="relay.id"),
            reconcile_ceiling_seconds=_reconcile_ceiling(relay),
            idle_reconcile_ceiling_seconds=_idle_reconcile_ceiling(relay),
            mailbox_reconcile_interval_seconds=mailbox_reconcile_interval(relay),
            journal_workspace_root=journal_root,
            source_repositories=tuple(
                sorted(
                    (
                        component(str(alias), field="repository alias"),
                        str(_absolute(entry[0], f"source_repositories.{alias}")),
                    )
                    for alias, entry in entries.items()
                )
            ),
            source_read_roots=tuple(
                sorted(
                    (
                        component(str(alias), field="repository alias"),
                        str(_absolute(entry[1], f"source_repositories.{alias}.read_root")),
                        entry[2],
                    )
                    for alias, entry in entries.items()
                    if entry[1]
                )
            ),
            allowed_roots=tuple(sorted(str(_absolute(root, "allowed_root")) for root in roots)),
            create_missing_journal_home=bool(journal.get("create_missing_home", False)),
            transcribe=bool(
                (value.get("transcription") if isinstance(value.get("transcription"), Mapping) else {})
                .get("enabled", TRANSCRIBE_DEFAULT)
            ),
            agent_lines={
                str(runtime): tuple(str(word) for word in words)
                for runtime, words in (value.get("agent_lines") if isinstance(value.get("agent_lines"), Mapping)
                                       else {}).items()
                if isinstance(words, (list, tuple)) and words and all(isinstance(w, str) for w in words)
            },
            allowed_control_kinds=tuple(
                sorted({str(item).strip() for item in kinds if str(item).strip()})
            ),
            allowed_peer_workers=tuple(
                sorted({str(item).strip().lower() for item in peers if str(item).strip()})
            ),
            max_control_bytes=max(
                1024, min(int(receiver.get("max_control_bytes") or 64 * 1024), 512 * 1024)
            ),
            allow_session_resume_view=bool(
                receiver.get("allow_session_resume_view", True)
            ),
            workers=workers,
            source_repository_urls=tuple(
                sorted(
                    (component(str(alias), field="repository alias"), _repository_url(url, alias=str(alias)))
                    for alias, url in repository_urls.items()
                )
            ),
            agent_workspace_root=_agent_root(agent_root_value, roots),
            workspace_sweep_auto_apply=bool((value.get("workspace_sweep") or {}).get("auto_apply", False)),
            workspace_sweep_protected=tuple(
                str(Path(str(item)).expanduser())
                for item in (value.get("workspace_sweep") or {}).get("protected_paths") or ()
                if str(item).strip()
            ),
            backup_root=str((value.get("backups") or {}).get("root") or ""),
            message_timing=_message_timing_config(relay.get("message_timing")),
        )
        approved_roots = [Path(root) for root in result.allowed_roots]
        for alias, repository in (
            *result.source_repositories,
            *((alias, read_root) for alias, read_root, _ in result.source_read_roots),
        ):
            repository_path = Path(repository)
            if not any(
                repository_path == root or repository_path.is_relative_to(root)
                for root in approved_roots
            ):
                raise DomainError(
                    "work_repository_root_not_allowed",
                    "Every repository mapping must be inside an explicitly approved coding root.",
                    details={"alias": alias, "repository": repository},
                )
        return result

    @classmethod
    def load(cls, path: str | Path) -> "HostRelayConfig":
        config_path = Path(path).expanduser().resolve()
        return cls.from_mapping(read_json(config_path), path=config_path)

    def worker(self, identity: WorkerSessionIdentity) -> WorkerChannelConfig | None:
        return next(
            (
                worker
                for worker in self.workers
                if worker.worker_identity == identity.worker_identity
            ),
            None,
        )


def client_runtime_root() -> Path:
    configured = str(os.environ.get("KDCUBE_CLIENT_RUNTIME_HOME") or "").strip()
    return (
        Path(configured).expanduser().resolve()
        if configured
        else (Path.home() / ".kdcube" / "client-runtime").resolve()
    )


def default_pointer_path(*, state_root: Path | None = None) -> Path:
    return (state_root or client_runtime_root()) / "problem-board" / "default.json"


def target_pointer_path(
    *,
    target_id: str,
    tenant: str,
    platform_project: str,
    state_root: Path | None = None,
) -> Path:
    root = state_root or client_runtime_root()
    return (
        root
        / "problem-board"
        / "targets"
        / component(target_id, field="target_id")
        / f"{component(tenant, field='tenant')}__{component(platform_project, field='platform_project')}"
        / "default.json"
    )


def host_state_path(
    *,
    target_id: str,
    tenant: str,
    platform_project: str,
    host_id: str,
    state_root: Path | None = None,
) -> Path:
    root = state_root or client_runtime_root()
    return (
        root
        / "problem-board"
        / "targets"
        / component(target_id, field="target_id")
        / f"{component(tenant, field='tenant')}__{component(platform_project, field='platform_project')}"
        / "apps"
        / "problem-board@1-0"
        / "hosts"
        / component(host_id, field="host_id")
    )


def _write_default_pointer(pointer: Path, config_path: Path, *, make_default: bool) -> bool:
    """Point the machine default at ``config_path`` only when that moves no one.

    W909 (operator, 2026-10-18: two KDCubes on one host): setting up a second
    KDCube profile must not move every session that runs pb without a profile
    onto it. The default changes when there is none, when it already names
    this config or a config that no longer exists, or on ``--make-default``.
    """

    current = str(read_json(pointer, required=False).get("config") or "").strip()
    current_path = Path(current).expanduser().resolve() if current else None
    if not (
        make_default
        or current_path is None
        or current_path == Path(config_path).expanduser().resolve()
        or not current_path.exists()
    ):
        return False
    atomic_write_json(
        pointer,
        {"schema": HOST_CONFIG_POINTER_SCHEMA, "config": str(config_path), "updated_at": utc_now()},
    )
    return True


def known_profiles(*, state_root: Path | None = None) -> list[str]:
    """The KDCube profile names on this machine: every setup target with a pointer."""

    base = (state_root or client_runtime_root()) / "problem-board" / "targets"
    if not base.is_dir():
        return []
    return sorted({pointer.parent.parent.name for pointer in base.glob("*/*/default.json")})


def profile_config_path(name: str, *, state_root: Path | None = None) -> Path:
    """The relay config of one KDCube profile, the target id ``pb setup`` named.

    A KDCube profile selects a deployment. It is not a Card authorization
    profile (``pb worker authorize <profile> --device``). An unknown or ambiguous name
    is refused, never answered with the machine default.
    """

    selected = component(name, field="profile")
    base = (state_root or client_runtime_root()) / "problem-board" / "targets" / selected
    configs: list[Path] = []
    for pointer in sorted(base.glob("*/default.json")) if base.is_dir() else []:
        config = str(read_json(pointer, required=False).get("config") or "").strip()
        if config:
            configs.append(Path(config).expanduser().resolve())
    if len(configs) == 1:
        if not configs[0].exists():
            raise DomainError(
                "work_profile_config_missing",
                f"The KDCube profile {selected!r} points at a configuration that no longer exists; run pb setup for it again.",
                details={"profile": selected, "config": str(configs[0])},
            )
        return configs[0]
    if not configs:
        raise DomainError(
            "work_profile_unknown",
            f"No KDCube profile named {selected!r} is set up on this machine.",
            details={"profile": selected, "known_profiles": known_profiles(state_root=state_root)},
        )
    raise DomainError(
        "work_profile_ambiguous",
        f"The KDCube profile {selected!r} names more than one deployment project; pass --config.",
        details={"profile": selected, "configs": [str(config) for config in configs]},
    )


def _repository_url(value: Any, *, alias: str) -> str:
    url = str(value or "").strip()
    if not url.startswith(("https://", "http://", "ssh://", "git@")):
        raise DomainError(
            "work_repository_url_invalid",
            "Repository URLs are remote locations (https://, ssh://, or git@), never local paths.",
            details={"alias": alias},
        )
    return url


def initialize_host_config(
    *,
    target_id: str,
    endpoint: str,
    tenant: str,
    platform_project: str,
    host_id: str = "",
    host_label: str = "Local machine",
    allowed_roots: Sequence[str],
    source_repositories: Mapping[str, str],
    source_repository_urls: Mapping[str, str] | None = None,
    config_path: str | Path | None = None,
    state_root: str | Path | None = None,
    connection_hub_state_root: str | Path | None = None,
    idle_reconcile_ceiling_seconds: int | None = None,
    make_default: bool = False,
) -> HostRelayConfig:
    selected_root = Path(state_root).expanduser().resolve() if state_root else None
    pointer = default_pointer_path(state_root=selected_root)
    target_pointer = target_pointer_path(
        target_id=target_id,
        tenant=tenant,
        platform_project=platform_project,
        state_root=selected_root,
    )
    existing_pointer = read_json(target_pointer, required=False)
    if not existing_pointer:
        existing_pointer = read_json(pointer, required=False)
    existing_path = str(existing_pointer.get("config") or "").strip()
    def reuse(candidate_path: Path) -> HostRelayConfig | None:
        """The existing record when it is this exact configuration; None when its target differs.

        A rerun with identical values reuses the record and rewrites nothing in it (W926).
        """

        candidate = HostRelayConfig.load(candidate_path)
        requested_target = (
            component(target_id, field="target_id"),
            _endpoint(endpoint),
            component(tenant, field="tenant"),
            component(platform_project, field="platform_project"),
        )
        existing_target = (
            candidate.target_id,
            candidate.endpoint,
            candidate.tenant,
            candidate.platform_project,
        )
        if requested_target != existing_target:
            return None
        if host_id and component(host_id, field="host_id") != candidate.host_id:
            return None
        requested_roots = tuple(
            sorted(str(Path(root).expanduser().resolve()) for root in allowed_roots)
        )
        requested_repositories = tuple(
            sorted(
                (
                    component(str(alias), field="repository alias"),
                    str(Path(root).expanduser().resolve()),
                )
                for alias, root in source_repositories.items()
            )
        )
        if (
            requested_roots != candidate.allowed_roots
            or requested_repositories != candidate.source_repositories
        ):
            raise DomainError(
                "work_relay_config_update_required",
                "This target is already configured with different local roots; use host configure after reviewing the authority change.",
                status=409,
                details={"config": str(candidate_path)},
            )
        _write_default_pointer(pointer, candidate_path, make_default=make_default)
        atomic_write_json(
            target_pointer,
            {
                "schema": HOST_CONFIG_POINTER_SCHEMA,
                "config": str(candidate_path),
                "updated_at": utc_now(),
            },
        )
        return candidate

    if not config_path and not host_id and existing_path:
        candidate_path = Path(existing_path).expanduser().resolve()
        if candidate_path.exists():
            reused = reuse(candidate_path)
            if reused is not None:
                return reused
    selected_host_id = component(
        host_id or f"host-{uuid.uuid4().hex[:12]}", field="host_id"
    )
    host_root = host_state_path(
        target_id=target_id,
        tenant=tenant,
        platform_project=platform_project,
        host_id=selected_host_id,
        state_root=selected_root,
    )
    path = Path(config_path).expanduser().resolve() if config_path else host_root / "relay.json"
    if path.exists():
        # W926: an identical rerun that names the host id or config path reuses
        # the record as the implicit rerun does; different values stay refused.
        # A file there that is no relay record keeps today's refusal (review note).
        try:
            reused = reuse(path)
        except DomainError as exc:
            if exc.code == "work_relay_config_update_required":
                raise
            reused = None
        if reused is not None:
            return reused
        raise DomainError(
            "work_relay_config_exists",
            "This host relay is already configured; inspect or update the existing record.",
            status=409,
            details={"config": str(path)},
        )
    value: dict[str, Any] = {
        "schema": HOST_CONFIG_SCHEMA,
        "target": {
            "id": target_id,
            "endpoint": endpoint,
            "tenant": tenant,
            "project": platform_project,
            "bundle_id": "problem-board@1-0",
        },
        "field_root": str(host_root / "field"),
        "allowed_roots": [str(Path(root).expanduser().resolve()) for root in allowed_roots],
        "connection_hub": {
            "state_root": str(
                Path(connection_hub_state_root).expanduser().resolve()
                if connection_hub_state_root
                else host_root / "connection-hub"
            )
        },
        "host": {"id": selected_host_id, "label": host_label, "kind": "local"},
        "relay": {
            "id": f"relay-{selected_host_id}",
            "reconcile_ceiling_seconds": 30,
            "idle_reconcile_ceiling_seconds": int(idle_reconcile_ceiling_seconds or 120),
        },
        "receiver_policy": {
            "allowed_control_kinds": list(DEFAULT_CONTROL_KINDS),
            "allowed_peer_workers": list(DEFAULT_ALLOWED_PEER_WORKERS),
            "max_control_bytes": 65536,
            "allow_session_resume_view": True,
        },
        "journal_workspace": {
            "root": str(host_root / "journals"),
            "source_repositories": {
                str(alias): str(Path(root).expanduser().resolve())
                for alias, root in source_repositories.items()
            },
            "source_repository_urls": {
                str(alias): _repository_url(url, alias=str(alias))
                for alias, url in dict(source_repository_urls or {}).items()
            },
            "create_missing_home": False,
        },
        "workers": [],
        "created_at": utc_now(),
        "updated_at": utc_now(),
    }
    config = HostRelayConfig.from_mapping(value, path=path)
    atomic_write_json(path, value)
    _write_default_pointer(pointer, path, make_default=make_default)
    atomic_write_json(
        target_pointer,
        {"schema": HOST_CONFIG_POINTER_SCHEMA, "config": str(path), "updated_at": utc_now()},
    )
    return config


def update_host_config(
    config_path: str | Path,
    *,
    endpoint: str = "",
    connection_hub_state_root: str | Path | None = None,
    host_label: str = "",
    add_allowed_roots: Sequence[str] = (),
    source_repositories: Mapping[str, str] | None = None,
    source_repository_urls: Mapping[str, str] | None = None,
    allowed_control_kinds: Sequence[str] | None = None,
    add_control_kinds: Sequence[str] = (),
    remove_control_kinds: Sequence[str] = (),
    allowed_peer_workers: Sequence[str] | None = None,
    max_control_bytes: int | None = None,
    allow_session_resume_view: bool | None = None,
    reconcile_ceiling_seconds: int | None = None,
    idle_reconcile_ceiling_seconds: int | None = None,
    create_missing_journal_home: bool | None = None,
    agent_workspace_root: str | Path | None = None,
    workspace_sweep_auto_apply: bool | None = None,
    workspace_sweep_protected: Sequence[str] | None = None,
    backup_root: str | Path | None = None,
    message_timing_until: str | None = None,
    message_timing_off: bool = False,
    remove_disabled_channels: bool = False,
    transcribe: bool | None = None,
    agent_line: tuple[str, str] | None = None,
    expect: Any = None,
) -> HostRelayConfig:
    """Apply one explicit, non-secret host configuration revision.

    ``expect`` (W1091), when given, is called with the current config under the same lock, before anything is
    written; it raises to refuse the write. A machine settings request uses it to write only while the host is the
    one addressed and still holds the values the request replaces, so a local edit made meanwhile is never lost.
    """

    path = Path(config_path).expanduser().resolve()
    with exclusive_lock(path.with_suffix(f"{path.suffix}.lock")):
        value = read_json(path)
        current = HostRelayConfig.from_mapping(value, path=path)
        if expect is not None:
            expect(current)
        if remove_disabled_channels:
            # W304 finding 18: detach and retirement only ever disable a
            # channel row, so a host collected every session it ever ran.
            # A disabled row is no channel; removing it changes nothing live.
            value["workers"] = [
                row
                for row in value.get("workers") or []
                if not (isinstance(row, Mapping) and str(row.get("state") or "") == "disabled")
            ]
        if endpoint:
            selected_endpoint = _endpoint(endpoint)
            if selected_endpoint != current.endpoint:
                value["target"]["endpoint"] = selected_endpoint
                profile_scope = "|".join(
                    (
                        selected_endpoint,
                        current.tenant,
                        current.platform_project,
                        current.bundle_id,
                    )
                )
                for worker in value.get("workers") or []:
                    identity = WorkerSessionIdentity.create(
                        worker.get("runtime_kind"), worker.get("runtime_session_id")
                    )
                    worker["profile"] = default_profile_name(identity, profile_scope)
                    if worker.get("state") != "disabled":
                        worker["state"] = "pending_authorization"
        if connection_hub_state_root is not None:
            value.setdefault("connection_hub", {})["state_root"] = str(
                _absolute(connection_hub_state_root, "connection_hub.state_root")
            )
        if host_label:
            value["host"]["label"] = _required(host_label, "host.label")
        roots = set(current.allowed_roots)
        roots.update(str(_absolute(root, "allowed_root")) for root in add_allowed_roots)
        value["allowed_roots"] = sorted(roots)
        repositories = dict(current.source_repositories)
        for alias, root in (source_repositories or {}).items():
            repositories[component(str(alias), field="repository alias")] = str(
                _absolute(root, f"source_repositories.{alias}")
            )
        # A read root set on an alias stays with it when its root changes.
        value["journal_workspace"]["source_repositories"] = dict(
            sorted(
                repository_entries(repositories.items(), current.source_read_roots).items()
            )
        )
        urls = dict(current.source_repository_urls)
        for alias, url in (source_repository_urls or {}).items():
            urls[component(str(alias), field="repository alias")] = _repository_url(url, alias=str(alias))
        value["journal_workspace"]["source_repository_urls"] = dict(sorted(urls.items()))
        if allowed_control_kinds is not None:
            value["receiver_policy"]["allowed_control_kinds"] = sorted(
                {str(item).strip() for item in allowed_control_kinds if str(item).strip()}
            )
        # Additive changes keep every other kind the host accepts: replacing the
        # list to allow one more kind would refuse mail, requests and pings.
        if add_control_kinds or remove_control_kinds:
            kinds = set(value["receiver_policy"].get("allowed_control_kinds") or current.allowed_control_kinds)
            kinds |= {str(item).strip() for item in add_control_kinds if str(item).strip()}
            kinds -= {str(item).strip() for item in remove_control_kinds if str(item).strip()}
            value["receiver_policy"]["allowed_control_kinds"] = sorted(kinds)
        if allowed_peer_workers is not None:
            value["receiver_policy"]["allowed_peer_workers"] = sorted(
                {
                    str(item).strip().lower()
                    for item in allowed_peer_workers
                    if str(item).strip()
                }
            )
        if max_control_bytes is not None:
            value["receiver_policy"]["max_control_bytes"] = int(max_control_bytes)
        if allow_session_resume_view is not None:
            value["receiver_policy"]["allow_session_resume_view"] = bool(
                allow_session_resume_view
            )
        if reconcile_ceiling_seconds is not None:
            value["relay"]["reconcile_ceiling_seconds"] = int(reconcile_ceiling_seconds)
        if idle_reconcile_ceiling_seconds is not None:
            value["relay"]["idle_reconcile_ceiling_seconds"] = int(idle_reconcile_ceiling_seconds)
        if create_missing_journal_home is not None:
            value["journal_workspace"]["create_missing_home"] = bool(
                create_missing_journal_home
            )
        if agent_line is not None:
            # W1177: Run's line for one runtime on this machine; an empty line clears it.
            runtime, words = agent_line_value(*agent_line)
            lines = value.get("agent_lines") if isinstance(value.get("agent_lines"), dict) else {}
            if words:
                lines[runtime] = list(words)
            else:
                lines.pop(runtime, None)
            if lines:
                value["agent_lines"] = lines
            else:
                value.pop("agent_lines", None)
        if transcribe is not None:
            # W1086: the machine's transcription switch; the relay reads it on its next connect and notice.
            section = value.get("transcription") if isinstance(value.get("transcription"), dict) else {}
            value["transcription"] = {**section, "enabled": bool(transcribe)}
        if agent_workspace_root is not None:
            if not str(agent_workspace_root).strip():
                # An empty value clears the setting: the first approved root again.
                value.pop("agent_workspace", None)
            else:
                chosen = _absolute(str(agent_workspace_root), "agent_workspace.root")
                if not any(is_inside(chosen, root) for root in value.get("allowed_roots") or []):
                    raise DomainError(
                        "work_agent_workspace_root_outside_allowed_roots",
                        "The agent workspace root must lie inside an approved work root "
                        "(`pb host configure --add-allow-root <path>` first).",
                        status=400,
                        details={"agent_workspace_root": str(chosen)},
                    )
                value["agent_workspace"] = {"root": str(chosen)}
        if workspace_sweep_auto_apply is not None or workspace_sweep_protected is not None:
            sweep = dict(value.get("workspace_sweep") or {})
            if workspace_sweep_auto_apply is not None:
                sweep["auto_apply"] = bool(workspace_sweep_auto_apply)
            if workspace_sweep_protected is not None:
                sweep["protected_paths"] = [
                    str(_absolute(str(item), "workspace_sweep.protected_paths"))
                    for item in workspace_sweep_protected
                    if str(item).strip()
                ]
            value["workspace_sweep"] = sweep
        if backup_root is not None:
            if str(backup_root).strip():
                chosen = _absolute(str(backup_root), "backups.root")
                from .backups import _inside_git_tree

                tree = _inside_git_tree(chosen)
                if tree is not None:
                    raise DomainError(
                        "backup_root_in_git_tree",
                        f"The backup root {chosen} lies inside the Git working tree {tree}; "
                        "a backup must never be committed. Choose a folder outside every clone.",
                        status=400,
                        details={"backup_root": str(chosen), "git_tree": str(tree)},
                    )
                value["backups"] = {**dict(value.get("backups") or {}), "root": str(chosen)}
            else:
                value.pop("backups", None)
        # W1051: transcription runs from the kdcube-speech programs installed
        # with pb; the old host transcriber command (W1048) is dropped.
        value.pop("transcriber", None)
        if message_timing_until is not None or message_timing_off:
            value["relay"]["message_timing"] = {
                "enabled": not message_timing_off,
                "expires_at": "" if message_timing_off else message_timing_until,
            }
        value["updated_at"] = utc_now()
        updated = HostRelayConfig.from_mapping(value, path=path)
        atomic_write_json(path, value)
        return updated


PROFILE_ENV = "PB_PROFILE"
CONFIG_ENV = "PROBLEM_BOARD_CONFIG"


def host_config_selection(
    value: str | Path | None = None, *, profile: str | None = None
) -> tuple[Path, str]:
    """The host config and what chose it, highest first (W909).

    ``--config`` path, ``--profile`` name, ``PROBLEM_BOARD_CONFIG`` path,
    ``PB_PROFILE`` name, then the machine default pointer.
    """

    if value:
        return Path(value).expanduser().resolve(), "config_flag"
    if str(profile or "").strip():
        return profile_config_path(str(profile)), "profile_flag"
    env_path = str(os.environ.get(CONFIG_ENV) or "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve(), "config_env"
    env_profile = str(os.environ.get(PROFILE_ENV) or "").strip()
    if env_profile:
        return profile_config_path(env_profile), "profile_env"
    return _default_host_config_path(), "default"


def resolve_host_config_path(value: str | Path | None = None, *, profile: str | None = None) -> Path:
    return host_config_selection(value, profile=profile)[0]


def profile_name_of(config_path: str | Path, *, target_id: str) -> str:
    """The KDCube profile name that selects exactly this config, or empty (W913).

    A printed resume or authorize line names the profile only when
    ``--profile <name>`` (or ``PB_PROFILE``) chooses this same config on this
    machine; an ambiguous, unknown or moved name is left out.
    """

    try:
        selected = profile_config_path(target_id)
    except DomainError:
        return ""
    return str(target_id) if selected == Path(config_path).expanduser().resolve() else ""


def selection_arguments(config_path: str | Path, *, target_id: str) -> list[str]:
    """What a command printed for another terminal adds to reach this config (W913).

    Nothing for the machine default; ``--profile <name>`` for a named KDCube
    profile, so a terminal without ``PB_PROFILE`` reaches the same board; else
    ``--config <path>``.
    """

    path = Path(config_path).expanduser().resolve()
    try:
        if _default_host_config_path() == path:
            return []
    except DomainError:
        pass
    name = profile_name_of(path, target_id=target_id)
    return ["--profile", name] if name else ["--config", str(path)]


def _default_host_config_path() -> Path:
    pointer = read_json(default_pointer_path(), required=False)
    path = str(pointer.get("config") or "").strip()
    if path:
        return Path(path).expanduser().resolve()
    raise DomainError(
        "work_relay_config_required",
        "Project Board has no default machine configuration. Run the setup procedure first.",
    )


# One folder name: letters, digits, `.`, `_`, `-` and `@` (an alias such as
# `claude-app@host1` is its own folder name); anything else uses the
# agent's stable name.
_SAFE_FOLDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")


def agent_line_value(runtime: str, line: str) -> tuple[str, tuple[str, ...]]:
    """W1177: (runtime, argv) of Run's line for one runtime, its program checked against the allow list; an empty
    line clears it."""

    import shlex

    from .machine_agents import PROGRAMS, program_of

    kind = str(runtime or "").strip().lower()
    if kind not in PROGRAMS:
        raise DomainError("work_agent_run_program_refused", "The runtime is claude-code or codex.", status=400)
    try:
        words = tuple(shlex.split(str(line or "")))
    except ValueError as exc:
        raise DomainError("work_agent_line_invalid", "The line could not be read.", status=400) from exc
    if words and program_of(words)[1] != PROGRAMS[kind]:
        raise DomainError("work_agent_run_program_refused",
                          f"The line must start {PROGRAMS[kind]} (after an optional env and its NAME=value words).",
                          status=400)
    if any(c in word for word in words for c in ("\x00", "\n", "\r")):
        raise DomainError("work_agent_line_invalid", "The line has unsupported characters.", status=400)
    return kind, words


def is_inside(path: str | Path, root: str | Path) -> bool:
    """Whether ``path`` resolves to ``root`` or below it (``..`` and links resolved)."""

    try:
        resolved = Path(path).expanduser().resolve()
        base = Path(root).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved == base or resolved.is_relative_to(base)


def default_working_directory(allowed_roots: Sequence[str], *, alias: str, worker_name: str) -> str:
    """An agent's own workspace when none is recorded: ``<root>/<alias>``.

    The first root given, one folder per agent: its alias when that is one safe
    folder name, else its stable name. Never the directory a session happened
    to start in: a Claude Code agent started in a shared checkout was handed
    that checkout (operator, 2026-09-26: "it had to be a dedicated
    workspace"). Empty when there is no root, or when no name stays inside it.
    """

    roots = [str(root) for root in allowed_roots if str(root).strip()]
    if not roots:
        return ""
    root = Path(roots[0])
    for name in (str(alias or "").strip(), str(worker_name or "").strip()):
        if name and _SAFE_FOLDER.fullmatch(name) and name not in {".", ".."}:
            candidate = root / name
            if is_inside(candidate, root) and candidate.resolve() != root.resolve():
                return str(candidate)
    return ""


def _own_folder(recorded: str, root: str, alias: str, worker_name: str) -> str:
    """The agent's own folder, `<root>/<alias or name>`, for a folder recorded inside it.

    A session that enrolls from a checkout inside its own folder (for example
    `<root>/<agent>/applications/...`) recorded that checkout, and the relay
    then looked for the project's repositories inside it: `journal
    unavailable` on the card (2026-09-27, W304). A folder deeper in the
    agent's own folder is that folder; any other recorded folder is judged as
    before.
    """

    if not recorded or not root:
        return recorded
    base = Path(root).expanduser().resolve()
    try:
        at = Path(recorded).expanduser().resolve()
    except OSError:
        return recorded
    for name in (str(alias or "").strip(), str(worker_name or "").strip()):
        if not name or not _SAFE_FOLDER.fullmatch(name) or name in {".", ".."}:
            continue
        own = base / name
        if at != own and is_inside(at, own):
            return str(own)
    return recorded


def agent_workspace(
    config: "HostRelayConfig", *, recorded: str, alias: str, worker_name: str
) -> tuple[str, str, str]:
    """This agent's workspace, how it was chosen, and a plain note when a recorded folder is refused.

    One answer for ``listen``, ``context``, ``workspace-report`` and
    enrollment (W262): a recorded folder inside the host's agent workspace
    root is kept; any other recorded folder is not the workspace, and the
    agent's own folder under the root is named instead.
    """

    root = config.effective_agent_workspace_root
    recorded = _own_folder(str(recorded or "").strip(), root, alias, worker_name)
    derived = default_working_directory([root] if root else [], alias=alias, worker_name=worker_name)
    if recorded and not root:
        return recorded, "recorded", ""
    if recorded and is_inside(recorded, root) and (Path(recorded).exists() or recorded == derived):
        # Kept only while it exists (or is the agent's own folder, not
        # created yet): a folder deleted since, or recorded under an old
        # alias, gives way to <root>/<alias> (rehearsal, 2026-09-26).
        return recorded, "recorded", ""
    if recorded and root and not is_inside(recorded, root):
        note = (
            f"The folder this session recorded ({recorded}) is outside the host's agent "
            f"workspace root ({root}); it is not your workspace."
        )
    elif recorded:
        note = f"The folder this session recorded ({recorded}) no longer exists; it is not your workspace."
    else:
        note = ""
    return derived, ("host_root" if derived else ""), note


def _next_claude_profile(update: Any, current: Mapping[str, Any]) -> dict[str, Any]:
    if callable(update):
        update = update(dict(current))
    return dict(update) if update else dict(current)


def enroll_worker_channel(
    config_path: str | Path,
    *,
    identity: WorkerSessionIdentity,
    profile: str = "",
    worker_alias: str = "",
    capabilities: Sequence[str] = (),
    authorized: bool = False,
    working_directory: str = "",
    runtime_launch: Mapping[str, Any] | None = None,
    claude_profile: Any = None,
) -> WorkerChannelConfig:
    """Record this session's channel. ``claude_profile`` is a binding, or a
    callable given the existing binding that returns the new one (W763), so a
    capture never switches a confirmed profile."""

    path = Path(config_path).expanduser().resolve()
    lock = path.with_suffix(f"{path.suffix}.lock")
    with exclusive_lock(lock):
        value = read_json(path)
        config = HostRelayConfig.from_mapping(value, path=path)
        existing = config.worker(identity)
        selected_profile = component(
            profile
            or (
                existing.profile
                if existing
                else default_profile_name(identity, config.profile_scope)
            ),
            field="profile",
        )
        for candidate in config.workers:
            if (
                candidate.profile == selected_profile
                and candidate.worker_identity != identity.worker_identity
            ):
                raise DomainError(
                    "work_relay_profile_bound",
                    "Each coding-agent session requires its own Connection Hub profile.",
                    status=409,
                    details={"profile": selected_profile},
                )
        alias = normalize_worker_alias(
            worker_alias or (existing.worker_alias if existing else "")
        )
        requested_working_directory = str(working_directory or "").strip()
        requested_path = (
            str(Path(requested_working_directory).expanduser().resolve())
            if requested_working_directory
            else ""
        )
        agent_root = config.effective_agent_workspace_root
        # The folder a session enrolls from counts only inside the host's agent
        # workspace root; otherwise the recorded one is checked the same way,
        # and failing both, the agent's own folder under the root (W262).
        candidate = (
            requested_path
            if requested_path and agent_root and is_inside(requested_path, agent_root)
            else (existing.working_directory if existing else "")
        )
        selected_working_directory, _source, _note = agent_workspace(
            config, recorded=candidate, alias=alias, worker_name=identity.worker_name
        )
        channel = WorkerChannelConfig(
            runtime_kind=identity.runtime_kind,
            runtime_session_id=identity.runtime_session_id,
            worker_identity=identity.worker_identity,
            worker_name=identity.worker_name,
            profile=selected_profile,
            worker_alias=alias,
            capabilities=tuple(sorted(
                set(existing.capabilities if existing else ())
                | {str(item).strip() for item in capabilities if str(item).strip()}
            )),
            state=(
                "active"
                if authorized
                else "pending_authorization"
                if existing is None or existing.state == "disabled"
                else existing.state
            ),
            working_directory=selected_working_directory,
            # A new capture replaces the old; none keeps what the host had.
            runtime_launch=dict(runtime_launch) if runtime_launch else (dict(existing.runtime_launch) if existing else {}),
            claude_profile=_next_claude_profile(claude_profile, existing.claude_profile if existing else {}),
            # W1140: re-enrolling (pb worker listen, an authorize) records the session again; it never forgets the
            # Cards this session holds for its further projects, nor their attendance or the workspace layout. A
            # lost mapping sends that project's calls on the base Card, which the board refuses for a project bound
            # to its own Card (work_worker_card_not_bound).
            project_profiles=dict(existing.project_profiles) if existing else {},
            project_profiles_attended=tuple(existing.project_profiles_attended) if existing else (),
            project_profiles_absent=tuple(existing.project_profiles_absent) if existing else (),
            workspace_layout=existing.workspace_layout if existing else "",
            extra=dict(existing.extra) if existing else {},
        )
        rows = [
            worker.to_mapping()
            for worker in config.workers
            if worker.worker_identity != identity.worker_identity
        ]
        rows.append(channel.to_mapping())
        value["workers"] = sorted(rows, key=lambda item: str(item["worker_identity"]))
        value["updated_at"] = utc_now()
        atomic_write_json(path, value)
        return channel


def set_worker_channel_state(
    config_path: str | Path,
    *,
    identity: WorkerSessionIdentity,
    state: str,
    expected_state: str | None = None,
) -> WorkerChannelConfig:
    normalized = str(state or "").strip().lower()
    if normalized not in {"active", "pending_authorization", "disabled"}:
        raise DomainError(
            "work_relay_config_invalid",
            "Worker channel state must be active, pending_authorization, or disabled.",
        )
    path = Path(config_path).expanduser().resolve()
    with exclusive_lock(path.with_suffix(f"{path.suffix}.lock")):
        value = read_json(path)
        config = HostRelayConfig.from_mapping(value, path=path)
        existing = config.worker(identity)
        if existing is None:
            raise DomainError(
                "work_relay_worker_not_enrolled",
                "This coding-agent session is not enrolled on the host relay.",
                status=404,
            )
        expected = str(expected_state or "").strip().lower()
        if expected and existing.state != expected:
            raise DomainError(
                "work_relay_worker_state_changed",
                "The worker channel state changed before this transition completed.",
                status=409,
                details={"expected_state": expected, "current_state": existing.state},
            )
        # Only the state changes: the launch line and profile binding stay (W763).
        updated = replace(existing, state=normalized)
        value["workers"] = [
            updated.to_mapping()
            if worker.worker_identity == identity.worker_identity
            else worker.to_mapping()
            for worker in config.workers
        ]
        value["updated_at"] = utc_now()
        atomic_write_json(path, value)
        return updated


def remove_worker_channel(config_path: str | Path, *, identity: WorkerSessionIdentity) -> bool:
    """End-to-end rerun 4: a retired agent leaves the host relay config. Only its own row goes, and only once it is
    disabled (retirement disables it first); True when it was removed."""

    path = Path(config_path).expanduser().resolve()
    with exclusive_lock(path.with_suffix(f"{path.suffix}.lock")):
        value = read_json(path)
        config = HostRelayConfig.from_mapping(value, path=path)
        existing = config.worker(identity)
        if existing is None or existing.state != "disabled":
            return False
        value["workers"] = [worker.to_mapping() for worker in config.workers
                            if worker.worker_identity != identity.worker_identity]
        value["updated_at"] = utc_now()
        atomic_write_json(path, value)
        return True


def set_worker_claude_profile(
    config_path: str | Path,
    *,
    identity: WorkerSessionIdentity,
    binding: Mapping[str, Any],
) -> WorkerChannelConfig:
    """Record an operator-confirmed Claude profile binding for one enrolled session (W763 [10])."""

    path = Path(config_path).expanduser().resolve()
    with exclusive_lock(path.with_suffix(f"{path.suffix}.lock")):
        value = read_json(path)
        config = HostRelayConfig.from_mapping(value, path=path)
        existing = config.worker(identity)
        if existing is None:
            raise DomainError(
                "work_relay_worker_not_enrolled",
                "This session is not enrolled on this host.",
                status=404,
            )
        updated = replace(existing, claude_profile=dict(binding))
        value["workers"] = [
            updated.to_mapping() if worker.worker_identity == identity.worker_identity else worker.to_mapping()
            for worker in config.workers
        ]
        value["updated_at"] = utc_now()
        atomic_write_json(path, value)
        return updated


def set_worker_workspace_layout(
    config_path: str | Path, *, identity: WorkerSessionIdentity, layout: str,
) -> WorkerChannelConfig:
    """Record this session's workspace layout (W1060): ``per_project`` once its first project moved."""

    path = Path(config_path).expanduser().resolve()
    with exclusive_lock(path.with_suffix(f"{path.suffix}.lock")):
        value = read_json(path)
        config = HostRelayConfig.from_mapping(value, path=path)
        existing = config.worker(identity)
        if existing is None:
            raise DomainError("work_relay_worker_not_enrolled", "This session is not enrolled on this host.",
                              status=404)
        updated = replace(existing, workspace_layout=_workspace_layout(layout))
        value["workers"] = [
            updated.to_mapping() if worker.worker_identity == identity.worker_identity else worker.to_mapping()
            for worker in config.workers
        ]
        value["updated_at"] = utc_now()
        atomic_write_json(path, value)
        return updated


def set_worker_project_profile(
    config_path: str | Path,
    *,
    identity: WorkerSessionIdentity,
    project_ref: str,
    profile: str,
) -> WorkerChannelConfig:
    """Record the profile of this session's own Card for one further project (W1060)."""

    path = Path(config_path).expanduser().resolve()
    project = str(project_ref or "").strip()
    with exclusive_lock(path.with_suffix(f"{path.suffix}.lock")):
        value = read_json(path)
        config = HostRelayConfig.from_mapping(value, path=path)
        existing = config.worker(identity)
        if existing is None:
            raise DomainError(
                "work_relay_worker_not_enrolled",
                "This session is not enrolled on this host.",
                status=404,
            )
        if existing.project_profiles.get(project) == profile:
            return existing
        if project not in existing.project_profiles and len(existing.project_profiles) >= MAX_PROJECT_PROFILES:
            raise DomainError(
                "work_relay_project_profile_limit",
                "An agent attends at most 3 projects: its first on its own Card and two more on Cards of their own.",
                status=409,
                details={"projects": sorted(existing.project_profiles)},
            )
        previous = existing.project_profiles.get(project, "")
        updated = replace(existing, project_profiles={**existing.project_profiles, project: profile})
        log_project_profile_change(existing.worker_name, project, profile,
                                   "replaced" if previous else "recorded")
        # Validate the whole host config with the new profile before writing it.
        value["workers"] = [
            updated.to_mapping() if worker.worker_identity == identity.worker_identity else worker.to_mapping()
            for worker in config.workers
        ]
        HostRelayConfig.from_mapping(value, path=path)
        value["updated_at"] = utc_now()
        atomic_write_json(path, value)
        return updated


def observe_worker_project_attendance(
    config_path: str | Path,
    *,
    identity: WorkerSessionIdentity,
    attending: Iterable[str],
) -> list[str]:
    """Follow the board's authoritative attendance for this session's further projects (W1060 R1).

    Called only with a successful read. A further project the board shows attending
    is marked attended. One that was attended and is missing from two consecutive
    reads (the owner unlinked the agent, which also revokes its Card) has its profile
    forgotten, freeing the slot without anyone's step; missing from one read only
    marks it, since a partial read must never cost a Card the owner would have to
    consent to again. A project confirmed but not yet linked is not attended, so it
    is kept. Returns the projects whose profile was removed.
    """

    path = Path(config_path).expanduser().resolve()
    current = {str(item) for item in attending}
    with exclusive_lock(path.with_suffix(f"{path.suffix}.lock")):
        value = read_json(path)
        config = HostRelayConfig.from_mapping(value, path=path)
        existing = config.worker(identity)
        if existing is None or not existing.project_profiles:
            return []
        attended = set(existing.project_profiles_attended)
        missing = {project for project in attended if project not in current}
        left = sorted(missing & set(existing.project_profiles_absent))
        now_attended = {project for project in existing.project_profiles if project in current}
        new_attended = tuple(sorted((attended - set(left)) | now_attended))
        new_absent = tuple(sorted(missing - set(left)))
        if (not left and new_attended == existing.project_profiles_attended
                and new_absent == existing.project_profiles_absent):
            return []
        updated = replace(
            existing,
            project_profiles={key: item for key, item in existing.project_profiles.items() if key not in left},
            project_profiles_attended=new_attended,
            project_profiles_absent=new_absent,
        )
        value["workers"] = [
            updated.to_mapping() if worker.worker_identity == identity.worker_identity else worker.to_mapping()
            for worker in config.workers
        ]
        HostRelayConfig.from_mapping(value, path=path)
        value["updated_at"] = utc_now()
        atomic_write_json(path, value)
        for project in left:
            log_project_profile_change(existing.worker_name, project, existing.project_profiles.get(project, ""),
                                       "forgotten_after_attendance")
        return left


def remove_worker_project_profile(
    config_path: str | Path,
    *,
    identity: WorkerSessionIdentity,
    project_ref: str,
) -> tuple[WorkerChannelConfig, str]:
    """Forget the profile of a project this agent left; return the channel and the profile removed (W1060 R1).

    The Card itself ends on the board (the owner's unlink revokes it); this
    frees the channel's slot so the agent can take another further project.
    Forgetting a project with no profile changes nothing and returns "".
    """

    path = Path(config_path).expanduser().resolve()
    project = str(project_ref or "").strip()
    with exclusive_lock(path.with_suffix(f"{path.suffix}.lock")):
        value = read_json(path)
        config = HostRelayConfig.from_mapping(value, path=path)
        existing = config.worker(identity)
        if existing is None:
            raise DomainError(
                "work_relay_worker_not_enrolled",
                "This session is not enrolled on this host.",
                status=404,
            )
        removed = existing.project_profiles.get(project, "")
        if not removed:
            return existing, ""
        updated = replace(
            existing,
            project_profiles={key: item for key, item in existing.project_profiles.items() if key != project},
            project_profiles_attended=tuple(item for item in existing.project_profiles_attended if item != project),
            project_profiles_absent=tuple(item for item in existing.project_profiles_absent if item != project),
        )
        value["workers"] = [
            updated.to_mapping() if worker.worker_identity == identity.worker_identity else worker.to_mapping()
            for worker in config.workers
        ]
        HostRelayConfig.from_mapping(value, path=path)
        value["updated_at"] = utc_now()
        atomic_write_json(path, value)
        log_project_profile_change(existing.worker_name, project, removed, "removed")
        return updated, removed


__all__ = [
    "DEFAULT_CONTROL_KINDS",
    "MAX_PROJECT_PROFILES",
    "HOST_CONFIG_POINTER_SCHEMA",
    "HOST_CONFIG_SCHEMA",
    "CONFIG_ENV",
    "HostRelayConfig",
    "PROFILE_ENV",
    "WorkerChannelConfig",
    "client_runtime_root",
    "default_pointer_path",
    "enroll_worker_channel",
    "host_config_selection",
    "host_state_path",
    "initialize_host_config",
    "known_profiles",
    "profile_config_path",
    "profile_name_of",
    "resolve_host_config_path",
    "selection_arguments",
    "set_worker_channel_state",
    "set_worker_claude_profile",
    "observe_worker_project_attendance",
    "remove_worker_project_profile",
    "set_worker_project_profile",
    "set_worker_workspace_layout",
    "project_workspace_folder",
    "WORKSPACE_LAYOUT_PER_PROJECT",
    "target_pointer_path",
    "update_host_config",
]
