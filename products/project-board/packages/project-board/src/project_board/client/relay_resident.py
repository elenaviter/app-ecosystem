"""The project's serving machine: a resident that answers PM Center console reads with no agent session.

W1082 serving design v3 (accepted 4 Dec 2026). The login relay service holds one resident Card per project it
serves: an OAuth automation Card in native custody, scope ``work:profile:resident``, approved by a project admin.
With it the resident

- registers on the board (``project.core.serving.register``) and renews that 90 s lease every 30 s from its own
  loop, independent of coding sessions; the answer carries the card revision, the Core's location and the project's
  repository list, so the resident never reads worker state;
- receives each console read as one live push to its Card (``project.resident.view.input.v1``; there is no control);
- reads the Core and the linked repositories from its own clones under the relay state root, never an agent's
  working tree, fetched with its own Card's GitHub key;
- answers through ``project.core.view.publish`` / ``fail`` on the direct HTTPS route.

Logging carries codes, steps, ids and sizes only: never an input, an answer, a token or a local path.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import random
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Awaitable, Callable, Mapping

from ..contract.errors import DomainError
from ..contract.resident_view import RESIDENT_VIEW_INPUT_EVENT, RESIDENT_VIEW_INPUT_MAX_BYTES
from . import card_link
from . import machine_folders
from . import machine_index
from . import relay_core_view
from . import relay_journal_write
from . import relay_project_files
from .host_config import is_inside
from .io import atomic_write_json, exclusive_lock, read_json, utc_now

LOGGER = logging.getLogger("project_board.relay.resident")

RESIDENT_SCOPE = "work:profile:resident"
REGISTER_ACTION = "project.core.serving.register"
RESIDENTS_FILENAME = "residents.json"
RESIDENTS_SCHEMA = "problem-board.residents.v1"
INPUT_HOOK_PREFIX = "problem-board.resident-input:"
# W1154: a person picking a folder on this machine for PM Center's content. It reaches this machine's resident whether
# it serves or stands by, and is answered with the same publish/fail as a console read (the board binds the answer to
# its stored request and this resident's principal), so a resident Card needs no new operation.
MACHINE_FOLDERS_TOOL = "machine_folders"
MAX_FOLDER_REQUESTS = 4   # at once; a burst beyond is refused busy, off the thread pool

DEFAULT_RENEW_AFTER_SECONDS = 30.0
RETRY_SECONDS = 30.0
# A register or renew that has not answered in this time is abandoned and retried (seen 5 Dec 2026: a renew
# during a board reload never answered, and the resident sat silent with no lease until the relay was restarted).
REGISTER_TIMEOUT_SECONDS = 60.0
REGISTER_TIMEOUT_CODE = "work_resident_register_timeout"
# The last renew token, kept owner-only in the relay state so a restarted relay renews its own lease instead of waiting
# it out as a conflict (dev-main, 5 Dec 2026: "registered 13:54:37Z after the 90 s conflict").
LEASE_FILE = "lease.json"
# W1082: a machine the board moved PM Center away from keeps hearing "serving host mismatch" until its release arrives
# (the release waits for an agent on that machine). After a few in a row it asks every 10 minutes instead of every 30 s,
# so a machine with no agent left does not log a refusal twice a minute forever; any other answer resets the count.
MISMATCH_CODE = "work_core_view_serving_host_mismatch"
MISMATCH_BACKOFF_AFTER = 3
MISMATCH_BACKOFF_SECONDS = 600.0
# W1177 machine-flow merge: a machine switched on for a project serves only when nothing is chosen and its owner is a
# project admin; otherwise the board answers "no serving host" until someone chooses it in PM Center. After a few in a
# row it asks every 5 minutes, logged once, so a member's switched-on machine does not log twice a minute forever.
NOT_CHOSEN_CODE = "work_core_view_no_serving_host"
NOT_CHOSEN_BACKOFF_SECONDS = 300.0
# W1146: an approved stand-by machine (the person allowed another to take over while the chosen one is off) hears
# "serving standby" while the chosen machine serves. It keeps its resident and Card, serves nothing, and asks again
# every 5 minutes; the board wakes it at once (``stand_in``) when the chosen machine is off. The stand-in is handed
# back the same way: its next renew is refused with this code, never by a release (which disconnects the Card).
STANDBY_CODE = "work_core_view_serving_standby"
# W1228: a newer process of this same resident Card took the lease over (the board's answer to a stale token). This
# process keeps its own token and waits; registering afresh would take the lease back and flap at every renewal
# (claude-test's review of kdcube/applications #1998). It retries at the normal interval, so it takes over within the
# lease's 90 s once the newer process is gone.
SUPERSEDED_CODE = "work_core_view_resident_superseded"
STANDBY_SECONDS = 300.0
CLONE_MAX_BYTES = 2 * 1024 ** 3
FETCH_MIN_INTERVAL_SECONDS = 60.0
RESULTS_DIRNAME = "results"   # core-view/residents/<project>/results/<label>: a machine-local results home
# Where the resident keeps what it last handed the viewer as the project's results home, for ``pb host resident
# results-home``: the folder an agent passes to ``run-live --repository <label>=<folder>`` for a Lab Run (route A of
# W1123: a Run goes to the Lab agent; the serving machine's viewer stays read-only).
RESULTS_RECORD = "results-home.json"
RESULTS_RECORD_SCHEMA = "problem-board.resident-results-home.v1"
# Reads that run the viewer at the same time (operator, 5 Dec 2026: "make sure that client servs this all async. and
# that multiple users can send request and be served"). A slot is
# held only around the viewer call, never through the lease check, the source or the publish.
MAX_CONCURRENT_READS = 8
# Every pushed read ends within this time, with an answer or a code; with the 30 s fail call after it, it stays
# inside the board's 120 s request TTL. A read that waited on a call with no answer was silent until the page's own
# deadline (seen 5 Dec 2026).
READ_DEADLINE_SECONDS = 85.0
READ_TIMEOUT_CODE = "core_view_resident_timeout"
# One governed call (publish, fail) or one GitHub key issuance for a read.
CALL_TIMEOUT_SECONDS = 30.0
MAX_QUEUED_READS = 16
PINS_KEEP = 2
LINKED_FETCH_CONCURRENCY = 2
# The commit a clone was last fetched at, kept in the clone so a restarted resident reads without fetching.
RECORD_NAME = "pb-resident-fetched.json"
_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

_PROJECT_REF = re.compile(r"^work:project:[A-Za-z0-9_-]{1,128}$")
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_REQUEST_ID = re.compile(r"^cv_[0-9a-f]{8,64}$")


# --- configuration: residents.json beside relay.json ------------------------------------------------------------

@dataclass(frozen=True)
class ResidentConfig:
    project_ref: str
    profile: str
    # W1177 machine-flow merge: served with the machine's own Card because the person switched the machine on for the
    # project (machine.attachments.list), not from residents.json; such a resident never touches that file or its Card.
    machine: bool = False
    # Review (claude-e-main, #1266): a second person's Card on this machine (not its owner's) registers under its own
    # machine row on the board (``slot_host``, e.g. ``<machine>-2``) and gets none of the owner's allowed folders: it
    # serves only git places, and a folder request or a ``host:`` place answers outside the allowed roots.
    slot_host: str = ""


# W1174 part 1: knowledge onboard's limits and checks
ONBOARDING_RETRY_SECONDS = 600.0
ONBOARDING_TIMEOUT_SECONDS = 120.0
ONBOARDING_SLUG = re.compile(r"[a-z][a-z0-9-]{0,127}")
ONBOARDING_CODE = re.compile(r"[a-z][a-z0-9_]{0,79}")

# W1165: a resident Card that Connection Hub revoked or no longer knows (the project was deleted, or its person
# revoked it): no retry can succeed. The resident stops once, and the relay forgets it instead of retrying every 30 s.
RESIDENT_CARD_ENDED_CODES = frozenset({"delegated_card_revoked", "delegated_card_not_found"})
RESIDENT_CARD_ENDED_LOG_CODE = "work_resident_card_revoked"
# The local credential is refused but the Card can still be live (pb's own classification: reconnect, not
# replace_card). The resident stops retrying and keeps its row and its profile, so reconnecting restores serving.
RESIDENT_CARD_RECONNECT_CODES = frozenset({"delegated_card_refresh_refused"})
RESIDENT_CARD_RECONNECT_LOG_CODE = "work_resident_card_reconnect_needed"


def resident_stop_log_code(code: str) -> str:
    return RESIDENT_CARD_ENDED_LOG_CODE if code in RESIDENT_CARD_ENDED_CODES else RESIDENT_CARD_RECONNECT_LOG_CODE


def resident_card_ended(error: BaseException) -> str:
    """The code that stops a resident, in ``error`` or anything it wraps: revoked or unknown (forgotten), or a refused
    refresh (kept for a reconnect); "" for every other failure, which is retried."""

    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen and len(seen) < 8:
        seen.append(current)
        code = str(getattr(current, "code", "") or "")
        if code in RESIDENT_CARD_ENDED_CODES or code in RESIDENT_CARD_RECONNECT_CODES:
            return code
        current = current.__cause__ or current.__context__
    return ""


class ResidentCardEnded(Exception):
    """The resident's Card is revoked, or its credential needs a reconnect: the resident stops, and is not retried."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def residents_path(config_path: str | Path) -> Path:
    return Path(config_path).expanduser().resolve().parent / RESIDENTS_FILENAME


def load_residents(config_path: str | Path) -> tuple[ResidentConfig, ...]:
    """The residents this machine serves; none when the file is absent or unreadable (logged, never raised)."""

    path = residents_path(config_path)
    if not path.is_file():
        return ()
    try:
        value = read_json(path)
    except Exception as exc:  # noqa: BLE001 - a broken file serves nothing and says so
        LOGGER.warning("Problem Board resident outcome=refused code=resident_config_unreadable error=%s",
                       type(exc).__name__)
        return ()
    if value.get("schema") != RESIDENTS_SCHEMA:
        LOGGER.warning("Problem Board resident outcome=refused code=resident_config_schema")
        return ()
    rows = []
    for row in value.get("residents") or []:
        if not isinstance(row, Mapping):
            continue
        project_ref, profile = str(row.get("project_ref") or ""), str(row.get("profile") or "")
        if _PROJECT_REF.fullmatch(project_ref) and profile:
            rows.append(ResidentConfig(project_ref=project_ref, profile=profile))
    return tuple(rows)


def set_resident(config_path: str | Path, *, project_ref: str, profile: str) -> ResidentConfig:
    if not _PROJECT_REF.fullmatch(project_ref or ""):
        raise DomainError("work_resident_project_invalid", "Name the project as work:project:<id>.", status=400)
    path = residents_path(config_path)
    with exclusive_lock(path.with_suffix(".json.lock")):
        value = read_json(path, required=False) if path.is_file() else {}
        rows = [dict(row) for row in (value.get("residents") or []) if isinstance(row, Mapping)
                and str(row.get("project_ref") or "") != project_ref]
        rows.append({"project_ref": project_ref, "profile": profile})
        atomic_write_json(path, {"schema": RESIDENTS_SCHEMA, "residents": rows, "updated_at": utc_now()})
    return ResidentConfig(project_ref=project_ref, profile=profile)


def remove_resident(config_path: str | Path, *, project_ref: str) -> bool:
    path = residents_path(config_path)
    if not path.is_file():
        return False
    with exclusive_lock(path.with_suffix(".json.lock")):
        value = read_json(path)
        rows = [dict(row) for row in (value.get("residents") or []) if isinstance(row, Mapping)]
        kept = [row for row in rows if str(row.get("project_ref") or "") != project_ref]
        if len(kept) == len(rows):
            return False
        atomic_write_json(path, {"schema": RESIDENTS_SCHEMA, "residents": kept, "updated_at": utc_now()})
    return True


def resident_profile_name(host_id: str, profile_scope: str, project_ref: str) -> str:
    digest = hashlib.sha256(f"{host_id}\0{profile_scope}\0{project_ref}".encode("utf-8")).hexdigest()[:12]
    return f"problem-board-resident-{digest}"


def resident_client_metadata(config: Any, project_ref: str) -> dict[str, Any]:
    """Public correlation facts only: Connection Hub renders them and never treats them as authority."""

    return {
        "kdcube_app_id": config.bundle_id,
        "kdcube_credential_use": "multi_resource",
        "kdcube_target_id": config.target_id,
        "kdcube_machine_id": config.host_id,
        "kdcube_machine_label": config.host_label,
        "kdcube_relay_id": config.relay_id,
        "kdcube_authorization_profile": "resident",
        "kdcube_project_ref": project_ref,
    }


def resident_client_name(config: Any, project_ref: str) -> str:
    return f"{config.host_label or config.host_id} · Problem Board resident · {project_ref}"


# --- the lease ------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ResidentLease:
    """The board's register answer: the lease, and what the resident serves from (card settings, never worker state)."""

    project_ref: str
    host_id: str
    card_revision: int
    renew_token: str
    renew_after_seconds: float
    lease_expires_at: str
    knowledge: Mapping[str, Any]
    repositories: tuple[Mapping[str, Any], ...]
    # W1174 part 1: a new project's first-pages values, only while the board's onboarding is pending
    onboarding: Mapping[str, Any] | None = None
    github_owner_key: str = ""
    github_link_generation: int | None = None
    github_linked: bool | None = None
    github_check: int = 0

    @classmethod
    def from_answer(cls, answer: Mapping[str, Any]) -> "ResidentLease":
        body = _operation_result(answer)
        try:
            revision = int(body.get("card_revision"))
        except (TypeError, ValueError):
            raise DomainError("work_resident_register_answer_invalid", "The register answer names no card revision.",
                              status=502) from None
        token = str(body.get("renew_token") or "")
        if not token:
            raise DomainError("work_resident_register_answer_invalid", "The register answer carries no renew token.",
                              status=502)
        try:
            renew_after = float(body.get("renew_after_seconds") or DEFAULT_RENEW_AFTER_SECONDS)
        except (TypeError, ValueError):
            renew_after = DEFAULT_RENEW_AFTER_SECONDS
        knowledge = body.get("knowledge") if isinstance(body.get("knowledge"), Mapping) else {}
        repositories = tuple(dict(row) for row in (body.get("repositories") or []) if isinstance(row, Mapping))
        github = body.get("github_link")
        github = github if isinstance(github, Mapping) else {}
        generation = github.get("generation")
        linked = github.get("linked")
        check = github.get("check")
        return cls(project_ref=str(body.get("project_ref") or ""), host_id=str(body.get("host_id") or ""),
                   card_revision=revision, renew_token=token,
                   renew_after_seconds=min(max(renew_after, 5.0), 60.0),
                   lease_expires_at=str(body.get("lease_expires_at") or ""), knowledge=dict(knowledge),
                   repositories=repositories,
                   onboarding=dict(body["onboarding"]) if isinstance(body.get("onboarding"), Mapping) else None,
                   github_owner_key=str(github.get("owner_key") or ""),
                   github_link_generation=generation if type(generation) is int and generation >= 0 else None,
                   github_linked=linked if type(linked) is bool else None,
                   github_check=check if type(check) is int and check >= 0 else 0)


def _operation_result(answer: Mapping[str, Any]) -> Mapping[str, Any]:
    """The governed operation's result body, whichever envelope level the direct route returns.

    The board's MCP surface answers ``{"ok": true, "operation": ..., "object": <result>}`` (a replayed request too);
    the browser API and the Data Bus answer under ``result``. Both are walked: before this, only ``result`` was, so
    a live register answer was refused as ``work_resident_register_answer_invalid`` and no lease was kept."""

    value: Any = answer
    for _ in range(4):
        if not isinstance(value, Mapping):
            break
        if value.get("ok") is False:
            error = value.get("error") if isinstance(value.get("error"), Mapping) else {}
            raise DomainError(str(error.get("code") or "work_resident_register_failed"),
                              str(error.get("message") or "The board refused the resident."),
                              status=int(error.get("status") or 409),
                              details=dict(error.get("details")) if isinstance(error.get("details"), Mapping) else {})
        if "card_revision" in value or "renew_token" in value:
            return value
        nested = next((value.get(key) for key in ("object", "result") if isinstance(value.get(key), Mapping)), None)
        value = nested
    return answer


# --- the input push -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ResidentInput:
    project_ref: str
    request_id: str
    tool: str
    input: Mapping[str, Any]
    size: int
    card_revision: int | None


def parse_input(event: Any) -> ResidentInput | None:
    """A ``project.resident.view.input.v1`` push, or None for any other event; a malformed one raises its code."""

    try:
        data = event.get("data") if isinstance(event.get("data"), Mapping) else event
        if str(data.get("kind") or "") != RESIDENT_VIEW_INPUT_EVENT:
            return None
    except Exception:  # noqa: BLE001 - not a mapping: not ours
        return None
    refs = data.get("refs") if isinstance(data.get("refs"), Mapping) else {}
    request_id, project_ref = str(refs.get("request_id") or ""), str(refs.get("project_ref") or "")
    if not _REQUEST_ID.fullmatch(request_id) or not _PROJECT_REF.fullmatch(project_ref):
        raise relay_core_view.CoreViewError("core_view_input_invalid", "The pushed read names no valid request.",
                                            step="input")
    payload = data.get("payload") if isinstance(data.get("payload"), Mapping) else None
    if payload is None:
        raise relay_core_view.CoreViewError("core_view_input_invalid", "The pushed read carries no payload.",
                                            step="input")
    raw_input = payload.get("input")
    if raw_input is None:
        raw_input = {}
    if not isinstance(raw_input, Mapping):
        raise relay_core_view.CoreViewError("core_view_input_invalid", "The pushed input is not an object.",
                                            step="input")
    try:
        import json

        size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except Exception:  # noqa: BLE001 - unmeasurable is refused, never logged
        raise relay_core_view.CoreViewError("core_view_input_invalid", "The pushed input cannot be measured.",
                                            step="input") from None
    # W1218 part 2: an agent's journal write carries its entry, so it may be larger; every read keeps 16 KB.
    tool = str(payload.get("tool") or "")[:64]
    limit = relay_journal_write.WRITE_INPUT_MAX_BYTES if tool == relay_journal_write.JOURNAL_WRITE_TOOL \
        else relay_project_files.WRITE_INPUT_MAX_BYTES if tool == relay_project_files.FILE_WRITE_TOOL \
        else RESIDENT_VIEW_INPUT_MAX_BYTES
    if size > limit:
        raise relay_core_view.CoreViewError("core_view_input_too_large", "The pushed input is larger than this "
                                            "machine takes.", step="input")
    try:
        revision: int | None = int(refs["card_revision"]) if str(refs.get("card_revision") or "") else None
    except (TypeError, ValueError):
        revision = None
    return ResidentInput(project_ref=project_ref, request_id=request_id, tool=str(payload.get("tool") or "")[:64],
                         input=dict(raw_input), size=size, card_revision=revision)


# --- the resident's own clones ----------------------------------------------------------------------------------

def _tree_bytes(root: Path) -> int:
    total = 0
    for directory, _dirs, files in os.walk(root):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(directory, name)).st_size
    return total


@dataclass
class _Fetched:
    commit: str
    at: float


def github_repository_bytes(repository: str, key: str, *, timeout: float = 10.0) -> int | None:
    """The repository's size as GitHub reports it (``size``, in KiB), or None when it cannot be read.

    The key goes in the request header only; nothing about it is logged or returned.
    """

    import json
    import urllib.request

    request = urllib.request.Request(
        f"https://api.github.com/repos/{repository}",
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {key}",
                 "User-Agent": "project-board-resident"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https host
            body = json.loads(response.read(65_536).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - the post-fetch cap still bounds the clone
        LOGGER.warning("Problem Board resident outcome=unmeasured code=core_view_size_unread step=size error=%s",
                       type(exc).__name__)
        return None
    size = body.get("size") if isinstance(body, Mapping) else None
    return int(size) * 1024 if isinstance(size, int) and size >= 0 else None


class ResidentClones:
    """One clone per repository label under ``<state>/clones/<label>``, owned by the resident and nothing else.

    Each clone is created on first read with the card's ``owner/repo`` as its HTTPS origin, fetched through the
    shared verified fetch (``relay_core_view._fetch_newest``: HTTPS only, origin bound to the listed repository),
    at most once a minute, and refused above :data:`CLONE_MAX_BYTES` (``core_view_clone_too_large``).

    A read never fetches a clone that has been fetched before: it is answered at the newest commit fetched, which a
    record in the clone keeps across a restart. The resident's own loop refreshes its clones in the background
    (:meth:`sync`, at most once a minute each), so the copy stays current without a read waiting. Only a repository
    never cloned on this machine makes its first read wait. Before this, the first read after a quiet minute waited
    for the project's and every linked repository's fetch (9 to 15 s on the serving machine, 5 Dec 2026), and so
    did every read queued behind it. Every refresh logs its outcome and code.

    Full objects, not a blobless partial clone: the viewer reads Git objects itself, and a lazy blob fetch from a
    promisor remote would need the GitHub key inside the viewer's process. The project repositories measured on
    4 Dec 2026 are at most a few hundred MB; the size cap bounds the rest.
    """

    def __init__(self, state_root: Path, *, clock: Callable[[], float] = time.monotonic,
                 max_bytes: int = CLONE_MAX_BYTES, min_interval: float = FETCH_MIN_INTERVAL_SECONDS,
                 measure: Callable[[str, str], int | None] | None = None,
                 free_bytes: Callable[[Path], int] | None = None) -> None:
        self.root = state_root / "clones"
        self._measure = measure or (lambda repository, key: github_repository_bytes(repository, key))
        self._free_bytes = free_bytes or (lambda path: shutil.disk_usage(path).free)
        self._clock = clock
        self._max_bytes = int(max_bytes)
        self._min_interval = float(min_interval)
        self._fetched: dict[tuple[str, str, str], _Fetched] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._identified: dict[str, str] = {}   # label -> the commit email set in its clone ("" logged as unknown)

    def path(self, label: str) -> Path:
        if not _LABEL.fullmatch(label or ""):
            raise relay_core_view.CoreViewError("core_view_location_invalid", "A repository label is not plain.",
                                                step="snapshot")
        return self.root / label

    def _forget(self, label: str) -> None:
        """Drop every commit known for ``label``: its folder was removed, so no read may answer from it (#1139)."""

        for key in [k for k in self._fetched if k[0] == label]:
            self._fetched.pop(key, None)
        # A re-created clone has a fresh config: it must get its identity again (review of #1157).
        self._identified.pop(label, None)

    async def _ensure(self, label: str, repository: str) -> Path:
        clone = self.path(label)
        origin = f"https://github.com/{repository}.git"
        if (clone / ".git").is_dir():
            current = (await relay_core_view._git(["config", "--get", "remote.origin.url"], cwd=clone)).decode(
                "utf-8", errors="replace").strip()
            if relay_core_view._github_repository(current) == repository.lower():
                return clone
            # The card now lists another repository under this label: the old clone is not reused.
            await asyncio.to_thread(shutil.rmtree, clone, True)
            self._forget(label)
        clone.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        await relay_core_view._git(["init", "--quiet"], cwd=clone)
        await relay_core_view._git(["remote", "add", "origin", origin], cwd=clone)
        return clone

    async def fetch(self, *, label: str, repository: str, core_path: str, project_id: str,
                    token: Callable[[], Awaitable[str]] | None,
                    identity: Callable[[], tuple[str, str]] | None = None) -> tuple[Path, str]:
        """(clone, commit): the label's clone at the newest commit fetched; only the first fetch is waited for."""

        if not _REPOSITORY.fullmatch(repository or ""):
            raise relay_core_view.CoreViewError("core_view_repository_unlisted",
                                                f"The project lists no GitHub repository for {label}.",
                                                step="snapshot")
        key = (label, repository.lower(), core_path)
        cached = self._fetched.get(key) or self._recorded(key)
        if cached is not None and (self.path(label) / ".git").is_dir():
            return self.path(label), cached.commit
        if cached is not None:
            # The folder went away (the size cap, or removed from outside): read as a first fetch, never from memory.
            self._forget(label)
        return await self._fetch_now(key, project_id, token, identity)

    def _record_path(self, label: str) -> Path:
        return self.path(label) / ".git" / RECORD_NAME

    def _recorded(self, key: tuple[str, str, str]) -> _Fetched | None:
        """The commit fetched before this resident started, from the clone's record (never a fetch)."""

        label, repository, core_path = key
        try:
            record = json.loads(self._record_path(label).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or record.get("repository") != repository:
            return None
        commits = record.get("commits")
        commit = commits.get(core_path) if isinstance(commits, dict) else None
        if not isinstance(commit, str) or not _COMMIT_ID.fullmatch(commit) or not (self.path(label) / ".git").is_dir():
            return None
        # Known, but not fetched by this resident: the next sync refreshes it.
        fetched = self._fetched[key] = _Fetched(commit=commit, at=float("-inf"))
        return fetched

    def _write_record(self, key: tuple[str, str, str], commit: str) -> None:
        label, repository, core_path = key
        commits = {k[2]: f.commit for k, f in self._fetched.items() if k[0] == label and k[1] == repository}
        commits[core_path] = commit
        path = self._record_path(label)
        temporary = path.with_suffix(".tmp")
        with contextlib.suppress(OSError):
            temporary.write_text(json.dumps({"repository": repository, "commits": commits}), encoding="utf-8")
            os.replace(temporary, path)

    async def sync(self, project_id: str, token_for: TokenFor, identity_for: IdentityFor | None = None) -> None:
        """Refresh every clone this resident has read, each at most once a minute, a few at a time.

        The resident's loop runs it in the background; a failure keeps the last commit and logs its code.
        """

        due = [key for key, fetched in list(self._fetched.items()) if self._clock() - fetched.at >= self._min_interval]
        gate = asyncio.Semaphore(LINKED_FETCH_CONCURRENCY)

        async def one(key: tuple[str, str, str]) -> None:
            label = key[0]
            async with gate:
                try:
                    _clone, commit = await self._fetch_now(key, project_id, token_for(key[1]),
                                                           _identity_of(identity_for, key[1]))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - reads keep the last commit; the next sync retries
                    LOGGER.warning("Problem Board resident outcome=failed code=%s step=refresh label=%s",
                                   getattr(exc, "code", "") or type(exc).__name__, label)
                    return
            LOGGER.info("Problem Board resident outcome=refreshed code=- step=refresh label=%s commit=%s",
                        label, commit[:12])

        await asyncio.gather(*(one(key) for key in due))

    async def _fetch_now(self, key: tuple[str, str, str], project_id: str,
                         token: Callable[[], Awaitable[str]] | None,
                         identity: Callable[[], tuple[str, str]] | None = None) -> tuple[Path, str]:
        label, repository, core_path = key
        lock = self._locks.setdefault(label, asyncio.Lock())
        async with lock:
            clone = await self._ensure(label, repository)
            cached = self._fetched.get(key)
            if cached is not None and self._clock() - cached.at < self._min_interval:
                return clone, cached.commit
            if not await asyncio.to_thread(_has_commits, clone):
                await self._refuse_before_first_fetch(label, repository, clone, token)
            commit, _branch = await relay_core_view._fetch_newest(
                clone=clone, core_path=core_path, state_root=self.root.parent, project_id=project_id,
                token=token, expected_repository=repository)
            size = await asyncio.to_thread(_tree_bytes, clone)
            if size > self._max_bytes:
                await asyncio.to_thread(shutil.rmtree, clone, True)
                self._forget(label)
                raise relay_core_view.CoreViewError(
                    "core_view_clone_too_large",
                    f"The {label} repository is larger than this machine serves (2 GiB).", step="snapshot")
            # One folder per label: a commit fetched for another repository under this label no longer describes it.
            for other in [k for k in self._fetched if k[0] == label and k[1] != repository]:
                self._fetched.pop(other, None)
            self._fetched[key] = _Fetched(commit=commit, at=self._clock())
            await asyncio.to_thread(self._write_record, key, commit)
            await self._identify(label, clone, identity)
            return clone, commit

    async def _identify(self, label: str, clone: Path, identity: Callable[[], tuple[str, str]] | None) -> None:
        """Give the clone a repository-local commit identity: the resident's name and its Card's commit email.

        The viewer commits a Lab run's records in the results repository's clone; without a local identity that
        commit fails ("Author identity unknown", dry run 2 of 5 Dec 2026). The email comes with the GitHub key the
        Card issues for the fetch, so it is known once a fetch has run; it is set in the clone's own config, never
        the user's global one, and checked again after every fetch so a changed Card email follows. A read never
        fails for it: a missing or refused identity is logged and the next fetch tries again.
        """

        if identity is None:
            return
        name, email = identity()
        if not name or not email:
            if self._identified.get(label) != "":
                self._identified[label] = ""
                LOGGER.warning("Problem Board resident outcome=skipped code=resident_commit_identity_unknown "
                               "step=identity label=%s", label)
            return
        if self._identified.get(label) == email:
            return
        try:
            for setting, value in (("user.name", name), ("user.email", email)):
                await relay_core_view._git(["config", "--local", setting, value], cwd=clone, output=False)
        except Exception as exc:  # noqa: BLE001 - logged by code; reads go on without it
            LOGGER.warning("Problem Board resident outcome=failed code=%s step=identity label=%s",
                           getattr(exc, "code", "") or type(exc).__name__, label)
            return
        self._identified[label] = email
        LOGGER.info("Problem Board resident outcome=set code=- step=identity label=%s", label)

    async def _refuse_before_first_fetch(self, label: str, repository: str, clone: Path,
                                         token: Callable[[], Awaitable[str]] | None) -> None:
        """Review of #1087: an oversized repository, or a disk that cannot hold it, is refused before any object
        is written. GitHub's own size is read with the same key; when it cannot be read, the cap is assumed."""

        expected: int | None = None
        if token is not None:
            key = await token()
            if key:
                expected = await asyncio.to_thread(self._measure, repository, key)
        if expected is not None and expected > self._max_bytes:
            await asyncio.to_thread(shutil.rmtree, clone, True)
            self._forget(label)
            raise relay_core_view.CoreViewError(
                "core_view_clone_too_large",
                f"The {label} repository is larger than this machine serves (2 GiB).", step="snapshot")
        need = expected if expected is not None else self._max_bytes
        if await asyncio.to_thread(self._free_bytes, self.root) < need:
            await asyncio.to_thread(shutil.rmtree, clone, True)
            self._forget(label)
            raise relay_core_view.CoreViewError(
                "core_view_disk_low",
                f"This machine has too little free disk to hold the {label} repository.", step="snapshot")


def _has_commits(clone: Path) -> bool:
    objects = clone / ".git" / "objects"
    if (clone / ".git" / "packed-refs").is_file():
        return True
    refs = clone / ".git" / "refs" / "remotes"
    return objects.is_dir() and refs.is_dir() and any(refs.rglob("*"))


def prune_pins(snapshot_root: Path, keep: int = PINS_KEEP) -> None:
    """Keep the newest ``keep`` entries the viewer wrote under the pins folder (the current pin and the previous)."""

    if not snapshot_root.is_dir():
        return
    entries = []
    for entry in snapshot_root.iterdir():
        with contextlib.suppress(OSError):
            entries.append((entry.stat().st_mtime, entry))
    entries.sort(key=lambda row: row[0], reverse=True)
    for _mtime, entry in entries[keep:]:
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                entry.unlink()


# --- the server -----------------------------------------------------------------------------------------------------

Call = Callable[[str, Mapping[str, Any]], Awaitable[Any]]
TokenFor = Callable[[str], "Callable[[], Awaitable[str]] | None"]
# For one ``owner/repo``: the commit identity (name, email) a clone of it gets, ("", "") until a key was issued.
IdentityFor = Callable[[str], tuple[str, str]]


def _results_setting(settings: Mapping[str, Any]) -> tuple[str, str, str]:
    """The project's results home as its settings name it: (label, path in it, branch); empty when unset or unsafe."""

    experiments = settings.get("experiments") if isinstance(settings.get("experiments"), Mapping) else {}
    results = experiments.get("results") if isinstance(experiments.get("results"), Mapping) else {}
    label = str(results.get("repository") or "")
    if not _LABEL.fullmatch(label):
        return "", "", ""
    raw = str(results.get("path") or ".")
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts:
        return "", "", ""
    return label, str(path), str(results.get("branch") or "")


def places_on_other_machines(settings: Mapping[str, Any], host_id: str) -> list[tuple[str, str]]:
    """The places the project's settings keep on a machine other than ``host_id`` (W1165 4d): ``(kind, machine id)``
    for each journal, the results home and the built-in origin that names another machine. Only the serving machine
    can read them, so PM Center does not show them while this machine serves."""

    found: list[tuple[str, str]] = []
    journals = settings.get("journals") if isinstance(settings.get("journals"), list) else []
    for row in journals:
        if isinstance(row, Mapping) and str(row.get("host") or "") not in ("", host_id):
            found.append(("journals", str(row["host"])))
    experiments = settings.get("experiments") if isinstance(settings.get("experiments"), Mapping) else {}
    for kind, place in (("results", experiments.get("results")), ("builtins", settings.get("builtins"))):
        if isinstance(place, Mapping) and str(place.get("host") or "") not in ("", host_id):
            found.append((kind, str(place["host"])))
    return sorted(set(found))


def _local_results_label(settings: Mapping[str, Any], card_labels: set[str]) -> str:
    """The results label the project's settings name when no card repository has it (a machine-local folder)."""

    label = _results_setting(settings)[0]
    return label if label and label not in card_labels else ""


def _identity_of(identity_for: IdentityFor | None, repository: str) -> Callable[[], tuple[str, str]] | None:
    if identity_for is None or not repository:
        return None
    return lambda: identity_for(repository)


def _cancelled_from_outside() -> bool:
    """True when the running task was asked to stop (``Task.cancel``). Before Python 3.11 the request cannot be told
    apart from a stray cancellation, so every one counts as a request, as it did before."""

    task = asyncio.current_task()
    cancelling = getattr(task, "cancelling", None)
    return task is None or not callable(cancelling) or cancelling() > 0


# W1165 PR 5, condition 2 (agreed on W1165): the places this machine refused, reported on its register so PM Center
# can say so in one sentence. Map the resident's internal names to the Board's allowlisted codes.
# Codes and a fingerprint travel, never a path.
PLACE_OUTSIDE_CODE = "location_outside_allowed_roots"
PLACE_MISSING_CODE = "location_missing"
GITHUB_LINK_MISSING_CODE = "github_not_linked"
_PLACE_CODES = {
    "core_view_location_outside_roots": PLACE_OUTSIDE_CODE,
    "location_outside_allowed_roots": PLACE_OUTSIDE_CODE,
    "core_view_core_unavailable": PLACE_MISSING_CODE,
    "location_missing": PLACE_MISSING_CODE,
    GITHUB_LINK_MISSING_CODE: GITHUB_LINK_MISSING_CODE,
}


def place_code(code: str) -> str:
    """The board's code for one of this resident's refusals of a folder, or "" when it is not one."""

    return _PLACE_CODES.get(str(code or ""), "")


def refused_place(place: str, code: str, value: str) -> dict[str, str] | None:
    """One refused place as the board stores it: the place, the board's code and the sha256 of the refused value
    as the resident read it (the card's location for the content, the settings' path for the built-ins)."""

    mapped = place_code(code)
    if not mapped:
        return None
    return {"place": place, "code": mapped, "fingerprint": hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()}


@dataclass
class ResidentServer:
    """One project's resident: the lease loop, the push hook and the reads.

    ``call(action, payload)`` is the direct HTTPS governed call with the resident's Card. ``token_for(repository)``
    is the resident Card's GitHub key issuer for one ``owner/repo`` (None outside GitHub). ``relay_label`` names this
    relay in logs.
    """

    project_ref: str
    host_id: str
    call: Call
    token_for: TokenFor
    state_root: Path
    relay_label: str = "resident"
    allowed_roots: tuple[str, ...] = ()
    # The commit identity each clone gets (name, Card commit email), so the viewer can commit a run's records.
    identity_for: IdentityFor | None = None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    lease: ResidentLease | None = None
    last_code: str = ""
    mismatches: int = 0
    last_waiting: str = ""   # the "not the serving machine" code the mismatch count is for
    standby: bool = False
    superseded: str = ""     # W1228: the token this process presents while a newer process of its Card serves
    _register_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _reads: set[asyncio.Task[Any]] = field(default_factory=set)
    _slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(MAX_CONCURRENT_READS))
    _clones: ResidentClones | None = None
    _woken: asyncio.Event = field(default_factory=asyncio.Event)
    _release_generation: int = 0
    _sync: asyncio.Task[None] | None = None
    _folder_requests: int = 0
    _warmed: str = ""
    # The source of the commit warmed last, and the card location it was read for: reads keep it while a newer commit
    # warms in the background, so no read waits for a viewer start (the 43 s first open on 5 Dec 2026).
    _served: relay_core_view.CoreSource | None = None
    _served_key: str = ""
    _warm_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _warming: asyncio.Task[None] | None = None
    _warm_again: bool = False
    # The code of the last warm that failed, "" after one that succeeded: while the warm fails, a person's read is
    # not told "getting ready" (that would never end); it reads as before and shows the real reason (review, #1684).
    _warm_failed: str = ""
    _failing: str = ""
    # W1165 4d: the settings commit and places last warned about, so the warning is logged once per commit.
    _places_elsewhere_logged: tuple[str, tuple[tuple[str, str], ...]] | None = None
    # W1165 PR 5: the places this machine refuses now, sent on every register (an empty list clears the board's).
    places: list[dict[str, str]] = field(default_factory=list)
    # W1174 part 1: the first-pages report the next register carries, and when each folder was last tried
    _onboarding_report: dict[str, str] | None = None
    _onboarding_tried: dict[str, float] = field(default_factory=dict)
    run_program: Callable[..., Any] = subprocess.run   # knowledge onboard; a test passes its own
    _place_rows: dict[str, dict[str, str] | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _PROJECT_REF.fullmatch(self.project_ref):
            raise DomainError("work_resident_project_invalid", "Name the project as work:project:<id>.", status=400)
        self.state_root = Path(self.state_root) / self.project_id
        if self._clones is None:
            self._clones = ResidentClones(self.state_root)

    @property
    def project_id(self) -> str:
        return self.project_ref.split(":", 2)[2]

    @property
    def hook_key(self) -> str:
        return f"{INPUT_HOOK_PREFIX}{self.project_ref}"

    # -- the lease --

    async def register(self) -> ResidentLease:
        """Register, or renew with the last token; the answer replaces the lease. Refusals keep their code."""

        async with self._register_lock:
            generation = self._release_generation
            kept = (self.lease.renew_token if self.lease is not None
                    else self.superseded or self._kept_token())
            payload: dict[str, Any] = {"host_id": self.host_id}
            if not kept or self.lease is not None or self.places:
                payload["places"] = [dict(row) for row in self.places]
            report = self._onboarding_report
            if report is not None:
                payload["onboarding"] = dict(report)
            if kept:
                payload["renew_token"] = kept
            try:
                answer = await self._answer_within(self.call(REGISTER_ACTION, payload), REGISTER_TIMEOUT_SECONDS)
                lease = ResidentLease.from_answer(answer if isinstance(answer, Mapping) else {})
                if generation != self._release_generation:
                    raise DomainError("work_resident_released_locally", "This project stopped serving here.",
                                      status=409)
            except DomainError as exc:
                if exc.code == SUPERSEDED_CODE:
                    # A newer process of this Card serves: this one stops serving and waits with its own token; the
                    # kept file is the newer process's now, so it is neither read nor cleared (W1228).
                    if not self.superseded:
                        LOGGER.info("Problem Board resident outcome=superseded code=%s step=register project=%s "
                                    "relay=%s", SUPERSEDED_CODE, self.project_ref, self.relay_label)
                    self.lease = None
                    self.superseded = kept
                    self.last_code = exc.code
                    raise
                if exc.code in {"work_core_view_resident_conflict", "work_core_view_serving_host_mismatch", STANDBY_CODE,
                                "work_core_view_no_serving_host", "work_core_view_resident_card_required",
                                "work_core_view_resident_operation_missing", "work_core_view_serving_host_invalid"}:
                    # A refusal is the board's answer about this machine: no lease is kept, the next try starts over.
                    self.lease = None
                    self._keep_token("")
                self.last_code = exc.code
                LOGGER.warning("Problem Board resident outcome=%s code=%s step=register project=%s relay=%s",
                               "failed" if exc.code == REGISTER_TIMEOUT_CODE else "refused", exc.code,
                               self.project_ref, self.relay_label)
                raise
            if report is not None and self._onboarding_report is report:
                self._onboarding_report = None   # delivered: the board recorded it
            changed = self.lease is None or self.lease.card_revision != lease.card_revision
            moved = self.lease is None or self.lease.knowledge.get("location") != lease.knowledge.get("location")
            previous = self.lease
            if (previous is not None and previous.github_owner_key == lease.github_owner_key
                    and lease.github_link_generation is None and previous.github_link_generation is not None):
                # Healthy renewals may omit link state. Keep its generation as the baseline for a new refusal,
                # while requiring a fresh linked answer before recovering.
                lease = replace(lease, github_link_generation=previous.github_link_generation,
                                github_linked=False if previous.github_linked is False else None)
            self.lease = lease
            self.last_code = ""
            self.superseded = ""
            self._keep_token(lease.renew_token)
            (LOGGER.info if changed else LOGGER.debug)(
                "Problem Board resident outcome=registered code=- step=register project=%s relay=%s revision=%d",
                self.project_ref, self.relay_label, lease.card_revision)
            if moved:
                # W1165 PR 5: the person chose another content place; this machine says at once whether it refuses
                # it (a changed list registers again now), without waiting for the warm
                self._note_place("content", await asyncio.to_thread(self._content_refusal, dict(lease.knowledge)))
            return lease

    def stop_serving(self) -> None:
        """A release ends this project's live lease, including a register answer already in flight."""

        self._release_generation += 1
        self.lease = None
        self._keep_token("")
        self.wake()

    @staticmethod
    async def _answer_within(call: Awaitable[Any], seconds: float) -> Any:
        """The call's answer, or a named timeout after ``seconds``. A call that ignores its cancellation is left behind
        rather than awaited, so a transport that never lets go cannot hold the loop past the timeout (dev-main, 5 Dec
        2026: a renewal failed and nothing retried for 2.5 minutes)."""

        task = asyncio.ensure_future(call)
        done, _ = await asyncio.wait({task}, timeout=seconds)
        if task in done:
            return task.result()
        task.cancel()
        task.add_done_callback(lambda t: t.cancelled() or t.exception())   # consumed: never "exception never retrieved"
        raise DomainError(REGISTER_TIMEOUT_CODE, "The board did not answer this machine's registration in time.",
                          status=504)

    def _lease_path(self) -> Path:
        return Path(self.state_root) / LEASE_FILE

    def _kept_token(self) -> str:
        try:
            value = json.loads(self._lease_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        token = value.get("renew_token") if isinstance(value, dict) else ""
        return token if isinstance(token, str) and 0 < len(token) <= 512 else ""

    def _keep_token(self, token: str) -> None:
        path = self._lease_path()
        try:
            if not token:
                path.unlink(missing_ok=True)
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f".{LEASE_FILE}.{os.getpid()}")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump({"renew_token": token}, handle)
            os.replace(temporary, path)
        except OSError as exc:
            # Only a restart pays for it (it waits out its old lease); serving goes on.
            LOGGER.warning("Problem Board resident outcome=failed code=work_resident_lease_not_kept step=register "
                           "project=%s relay=%s error=%s", self.project_ref, self.relay_label, type(exc).__name__)

    async def run(self) -> None:
        """Register and renew until cancelled; a refusal or a transport failure retries after 30 s (with jitter)."""

        while True:
            try:
                lease = await self.register()
                self.mismatches = 0
                if self._failing:
                    LOGGER.info("Problem Board resident outcome=recovered code=- step=register project=%s relay=%s "
                                "after=%s", self.project_ref, self.relay_label, self._failing)
                    self._failing = ""
                self.sync_soon()
                if self.standby:
                    self.standby = False
                    LOGGER.info("Problem Board resident outcome=serving code=- step=register project=%s relay=%s "
                                "from=standby", self.project_ref, self.relay_label)
                delay = lease.renew_after_seconds
            except asyncio.CancelledError:
                if _cancelled_from_outside():
                    if self._sync is not None:
                        self._sync.cancel()
                    raise
                # A cancellation nobody asked of this task (a transport's own cancel scope leaking out of a call)
                # would end the loop with no log line and no lease; it is a failed registration like any other.
                self.mismatches = 0
                self.last_code = self._failing = "work_resident_register_unavailable"
                LOGGER.warning("Problem Board resident outcome=failed code=work_resident_register_unavailable "
                               "step=register project=%s relay=%s error=CancelledError retry_s=%d", self.project_ref,
                               self.relay_label, int(RETRY_SECONDS))
                delay = RETRY_SECONDS
            except DomainError as exc:
                ended = resident_card_ended(exc)
                if ended:
                    LOGGER.warning("Problem Board resident outcome=stopped code=%s step=register project=%s relay=%s "
                                   "reason=%s", resident_stop_log_code(ended), self.project_ref, self.relay_label,
                                   ended)
                    if self._sync is not None:
                        self._sync.cancel()
                    raise ResidentCardEnded(ended) from exc
                waiting = exc.code in (MISMATCH_CODE, NOT_CHOSEN_CODE)
                self.mismatches = self.mismatches + 1 if waiting and exc.code == self.last_waiting else (
                    1 if waiting else 0)
                self.last_waiting = exc.code if waiting else ""
                delay = RETRY_SECONDS
                waiting_on_self = exc.code in (STANDBY_CODE, SUPERSEDED_CODE)   # W1228: no failure, no back-off
                if not waiting_on_self:
                    self._failing = exc.code
                if exc.code != STANDBY_CODE:
                    self.standby = False   # a stand-by period ends with any other answer; the next one logs again
                if exc.code == STANDBY_CODE:
                    delay = STANDBY_SECONDS
                    if not self.standby:
                        self.standby = True
                        LOGGER.info("Problem Board resident outcome=standby code=%s step=register project=%s "
                                    "relay=%s retry_s=%d", STANDBY_CODE, self.project_ref, self.relay_label,
                                    int(STANDBY_SECONDS))
                if self.mismatches >= MISMATCH_BACKOFF_AFTER:
                    delay = MISMATCH_BACKOFF_SECONDS if exc.code == MISMATCH_CODE else NOT_CHOSEN_BACKOFF_SECONDS
                    if self.mismatches == MISMATCH_BACKOFF_AFTER:
                        LOGGER.warning("Problem Board resident outcome=backoff code=%s step=register project=%s "
                                       "relay=%s mismatches=%d retry_s=%d", exc.code, self.project_ref,
                                       self.relay_label, self.mismatches, int(delay))
            except Exception as exc:  # noqa: BLE001 - a transport failure keeps the loop, logged by type only
                ended = resident_card_ended(exc)
                if ended:
                    LOGGER.warning("Problem Board resident outcome=stopped code=%s step=register project=%s relay=%s "
                                   "reason=%s", resident_stop_log_code(ended), self.project_ref, self.relay_label,
                                   ended)
                    if self._sync is not None:
                        self._sync.cancel()
                    raise ResidentCardEnded(ended) from exc
                self.mismatches = 0
                self.last_code = self._failing = "work_resident_register_unavailable"
                LOGGER.warning("Problem Board resident outcome=failed code=work_resident_register_unavailable "
                               "step=register project=%s relay=%s error=%s retry_s=%d", self.project_ref,
                               self.relay_label, type(exc).__name__, int(RETRY_SECONDS))
                delay = RETRY_SECONDS
            await self._pause(delay + random.uniform(0.0, 1.0))

    def sync_soon(self) -> None:
        """Refresh the clones in the background (each at most once a minute); never more than one sync at a time.

        The operator (5 Dec 2026): "this can be done periodically on the host which serves PM Cener now". A read never
        waits for it.
        """

        if self._clones is None or (self._sync is not None and not self._sync.done()):
            return
        self._sync = asyncio.ensure_future(self._sync_and_warm())

    async def _sync_and_warm(self) -> None:
        await self._clones.sync(self.project_id, self.token_for, self.identity_for)
        await self.warm()

    def _location_key(self) -> str:
        lease = self.lease
        if lease is None:
            return ""
        return json.dumps({"knowledge": dict(lease.knowledge), "repositories": [dict(row) for row in lease.repositories]},
                          sort_keys=True, default=str)

    def _settled(self, source: relay_core_view.CoreSource) -> relay_core_view.CoreSource:
        """The source a read uses: the newest commit once it is warmed; until then the commit warmed last, for the
        same card location, while the warm runs in the background. A read never waits for a viewer start."""

        served = self._served
        if (served is None or not source.snapshot_root or not (source.source_commit or source.machine_digest)
                or not self._warmed
                or warm_key(source) == self._warmed or warm_key(served) != self._warmed
                or self._served_key != self._location_key()):
            return source
        self.warm_soon()
        LOGGER.info("Problem Board resident outcome=kept code=- step=location project=%s relay=%s commit=%s "
                    "newer=%s", self.project_ref, self.relay_label, self._warmed[:12],
                    (source.source_commit or source.machine_digest)[:12])
        return served

    def warm_soon(self) -> None:
        """Warm the newest commit in the background, once at a time. Asked again while one runs, it runs once more
        when that one ends, at the newest state then: never a queue (the operator, 5 Dec 2026: "this is mad even to
        pile those updates requests")."""

        if self._warming is None or self._warming.done():
            self._warming = asyncio.ensure_future(self._warm_coalesced())
        else:
            self._warm_again = True

    async def _warm_coalesced(self) -> None:
        while True:
            self._warm_again = False
            await self.warm()
            if not self._warm_again:
                return

    async def warm(self) -> None:
        """Read once at a commit no read has used yet, so no person waits for the viewer's first start there.

        The first read at a new commit builds that commit's snapshot (13 s on 5 Dec 2026, a Lab P1); the reads after
        it reuse it. The resident's loop does it here, in the background, after each sync and after registration.
        A failure is logged with its code and the next pass tries again; a person's read never waits for it.
        """

        if self.lease is None:
            return
        async with self._warm_lock:
            await self._warm()

    async def _warm(self) -> None:
        started = time.monotonic()
        commit = ""
        key = self._location_key()
        knowledge = dict(self.lease.knowledge) if self.lease else {}
        try:
            try:
                source = await self.source(index_machine=True)
            except relay_core_view.CoreViewError as exc:
                kind = str(knowledge.get("kind") or "")
                if key == self._location_key():
                    # Report only the current content place. An older warm may finish after a settings save.
                    report = kind == "host" or (kind == "git" and exc.code == GITHUB_LINK_MISSING_CODE)
                    self._note_place("content", refused_place("content", exc.code, str(knowledge.get("location") or ""))
                                     if report else None)
                raise
            self._note_place("content", None)
            commit = source.source_commit
            key_warmed = warm_key(source)
            # a git Core is named by its commit; a folder kept on this machine by its index manifest (W1165)
            if not (commit or source.machine_digest) or key_warmed == self._warmed:
                return
            request = relay_core_view.CoreViewRequest(request_id=f"warm-{uuid.uuid4().hex[:12]}",
                                                      tool="viewer_bootstrap", input={})
            answer = await relay_core_view.answer_read(request, source, relay_core_view.package_paths(),
                                                       state_root=self.state_root,
                                                       timeout=relay_core_view.WARM_TIMEOUT_SECONDS)
            if answer.get("isError"):
                # A viewer that served a refusal (a stale index, say) prepared nothing: the warm failed, with the
                # viewer's own code, so reads show that reason, never "getting ready" (review of #1166).
                content = answer.get("structuredContent")
                code = content.get("code") if isinstance(content, Mapping) else ""
                raise relay_core_view.CoreViewError(str(code or "core_view_warm_refused"), "The warm was refused.",
                                                    step="warm")
            if source.snapshot_root and not relay_core_view.reuse_only_supported():
                # As after a person's read: the pins of older commits go, so a quiet project's pins never pile up.
                # A viewer that keeps its own snapshots (reuse-only) prunes them itself, honouring holds.
                await asyncio.to_thread(prune_pins, Path(source.snapshot_root))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a person's read still works, only slower; the next pass retries
            code = getattr(exc, "code", "") or type(exc).__name__
            repeated_link_refusal = code == GITHUB_LINK_MISSING_CODE and self._warm_failed == code
            self._warm_failed = code
            if repeated_link_refusal:
                return
            LOGGER.warning("Problem Board resident outcome=failed code=%s step=warm project=%s relay=%s commit=%s",
                           self._warm_failed, self.project_ref, self.relay_label, commit[:12] or "-")
            return
        self._warm_failed = ""
        self._warmed = key_warmed
        self._served, self._served_key = source, key
        LOGGER.info("Problem Board resident outcome=warmed code=- step=warm project=%s relay=%s commit=%s build=%s "
                    "took_ms=%d", self.project_ref, self.relay_label, commit[:12], viewer_build() or "-",
                    int((time.monotonic() - started) * 1000))

    def _note_place(self, place: str, row: dict[str, str] | None) -> None:
        """One place's refusal now (None: not refused, or not kept on this machine), in a fixed order."""

        self._place_rows[place] = row
        self._set_places([found for name in ("content", "builtins")
                          if (found := self._place_rows.get(name)) is not None])

    def _set_places(self, places: list[dict[str, str]]) -> None:
        """Keep what this machine refuses now; when it changed, log it once (codes only) and register now, so PM
        Center's sentence comes and goes in seconds."""

        if places == self.places:
            return
        self.places = places
        refused = ",".join(f"{row['place']}:{row['code']}" for row in places) or "-"
        (LOGGER.warning if places else LOGGER.info)(
            "Problem Board resident outcome=places code=%s step=warm project=%s relay=%s refused=%s",
            "core_view_place_refused" if places else "-", self.project_ref, self.relay_label, refused)
        self.wake()

    def wake(self) -> None:
        """Register now (W1082): a project admin just approved this machine in the Project dialog, so the board's
        answer is about to change. Ends a mismatch back-off at once instead of after up to ten minutes."""

        self.mismatches = 0
        self._woken.set()

    async def _pause(self, seconds: float) -> None:
        """Wait ``seconds``, or less when woken; a wake that arrived during a registration is not lost."""

        if self._woken.is_set():
            self._woken.clear()
            return
        sleeper = asyncio.ensure_future(self.sleep(seconds))
        waker = asyncio.ensure_future(self._woken.wait())
        try:
            done, _pending = await asyncio.wait({sleeper, waker}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleeper, waker):
                if not task.done():
                    task.cancel()
            await asyncio.gather(sleeper, waker, return_exceptions=True)
        if sleeper in done and not self._woken.is_set():
            sleeper.result()   # the sleep's own end, a cancellation included, is the loop's
        if self._woken.is_set():
            self._woken.clear()
            LOGGER.info("Problem Board resident outcome=woken code=- step=register project=%s relay=%s",
                        self.project_ref, self.relay_label)

    # -- the push --

    def on_input(self, event: Mapping[str, Any]) -> bool:
        """The Data Bus hook: consume this project's resident reads and start each one; leave other events alone."""

        try:
            parsed = parse_input(event)
        except relay_core_view.CoreViewError as exc:
            LOGGER.warning("Problem Board resident outcome=refused code=%s step=input project=%s relay=%s",
                           exc.code, self.project_ref, self.relay_label)
            return True
        if parsed is None:
            return False
        if parsed.project_ref != self.project_ref:
            LOGGER.info("Problem Board resident outcome=ignored code=core_view_input_other_project step=input "
                        "project=%s request=%s relay=%s", self.project_ref, parsed.request_id, self.relay_label)
            return False
        LOGGER.info("Problem Board resident outcome=received code=- step=input project=%s request=%s tool=%s "
                    "relay=%s", self.project_ref, parsed.request_id, parsed.tool, self.relay_label)
        if parsed.tool == MACHINE_FOLDERS_TOOL:
            # Not a console read: no serving lease is needed, only this machine's resident Card on the project.
            if self._folder_requests >= MAX_FOLDER_REQUESTS:
                self._spawn(self._fail(parsed, "core_view_resident_busy",
                                       "This machine is answering other folder requests; try again in a moment.",
                                       "folders", time.monotonic()))
                return True
            self._folder_requests += 1   # counted before the task starts, so a same-moment burst meets the cap
            self._spawn(self._counted_folders(parsed))
            return True
        if len(self._reads) >= MAX_CONCURRENT_READS + MAX_QUEUED_READS:
            self._spawn(self._fail(parsed, "core_view_resident_busy",
                                   "This machine is answering many console reads; try again in a moment.", "queue",
                                   time.monotonic()))
            return True
        if parsed.tool == relay_journal_write.JOURNAL_WRITE_TOOL:
            # W1218 part 2: an agent's journal write (the board admits it only from an agent attending the project).
            self._spawn(self.journal_write(parsed))
            return True
        if parsed.tool in relay_project_files.FILE_TOOLS:
            # The project's files, viewed and edited in the Project dialog (the board admits them only from a person
            # who may view or edit them, and names the person itself).
            self._spawn(self.project_file(parsed))
            return True
        self._spawn(self.serve(parsed))
        return True

    def _spawn(self, coroutine: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coroutine)
        self._reads.add(task)
        task.add_done_callback(self._reads.discard)

    async def close(self) -> None:
        if self._warming is not None and not self._warming.done():
            self._warming.cancel()
            with contextlib.suppress(BaseException):
                await self._warming
        for task in list(self._reads):
            task.cancel()
        for task in list(self._reads):
            with contextlib.suppress(BaseException):
                await task

    # -- one read --

    async def serve(self, read: ResidentInput) -> tuple[bool, str]:
        """Answer one pushed read within :data:`READ_DEADLINE_SECONDS`; past it the read fails with its last step."""

        started = time.monotonic()
        progress = {"step": "queue", "commit": ""}
        try:
            return await asyncio.wait_for(self._serve(read, started, progress), timeout=READ_DEADLINE_SECONDS)
        except asyncio.TimeoutError:
            return await self._fail(read, READ_TIMEOUT_CODE, "This machine did not finish the read in time.",
                                    progress["step"], started, progress["commit"])

    async def _governed(self, action: str, payload: Mapping[str, Any], step: str) -> Any:
        try:
            return await asyncio.wait_for(self.call(action, payload), timeout=CALL_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            raise relay_core_view.CoreViewError("core_view_call_timeout",
                                                "The board did not take this machine's answer in time.",
                                                step=step) from None

    async def _serve(self, read: ResidentInput, started: float, progress: dict[str, str]) -> tuple[bool, str]:
        step = "queue"

        steps: dict[str, int] = {}
        mark = [step, time.monotonic()]

        def at(name: str) -> str:
            # Each step's milliseconds go on the outcome line (p1, 5 Dec 2026: only the total was logged).
            now = time.monotonic()
            steps[mark[0]] = steps.get(mark[0], 0) + int((now - mark[1]) * 1000)
            mark[0], mark[1] = name, now
            progress["step"] = name
            LOGGER.debug("Problem Board resident step=%s project=%s request=%s relay=%s", name, self.project_ref,
                         read.request_id, self.relay_label)
            return name

        commit = ""
        step = at("request")
        try:
            if read.tool not in relay_core_view.CORE_VIEW_TOOLS:
                raise relay_core_view.CoreViewError("core_view_tool_refused",
                                                    "This machine answers only the console's read tools.",
                                                    step="request")
            step = at("lease")
            if self.lease is None or (read.card_revision is not None
                                      and read.card_revision != self.lease.card_revision):
                # Renew first: never answer from a location the card no longer names.
                await self.register()
            request = relay_core_view.CoreViewRequest(request_id=read.request_id, tool=read.tool,
                                                      input=dict(read.input))
            step = at("package")
            paths = relay_core_view.package_paths()
            step = at("location")
            source = self._settled(await self.source())
            commit = progress["commit"] = source.source_commit
            step = at("slot")
            async with self._slots:
                step = at("viewer")
                # A person's read only reads (the operator, 5 Dec 2026: "the read must always only read."): it never
                # builds. A tree not prepared yet answers so, and the one background build is started; three such
                # reads start one build, not three ("3 jobs spawned to do this? mad!").
                answer = await relay_core_view.answer_read(
                    request, source, paths, state_root=self.state_root,
                    reuse_only=relay_core_view.reuse_only_supported() and not self._warm_failed)
            if relay_core_view.snapshot_not_ready(answer):
                self.warm_soon()
            if read.tool == "journal_read" and isinstance(answer, Mapping):
                # W1218 part 2: the entry's version (sha256 of its bytes at this commit), so the agent can edit it.
                version = await asyncio.to_thread(relay_journal_write.entry_version_at, source.repositories or {},
                                                  source.source_pins or {}, answer)
                if version:
                    answer = {**answer, "_meta": {**dict(answer.get("_meta") or {}), "pb_entry_version": version}}
            size = relay_core_view.answer_bytes(answer)
            if source.snapshot_root and not relay_core_view.reuse_only_supported():
                await asyncio.to_thread(prune_pins, Path(source.snapshot_root))
            step = at("publish")
            await self._governed(relay_core_view.PUBLISH_ACTION,
                                 {"request_id": read.request_id, "answer": dict(answer), "source_commit": commit},
                                 "publish")
        except relay_core_view.CoreViewError as exc:
            return await self._fail(read, exc.code, exc.reason, exc.step, started, commit)
        except DomainError as exc:
            if step == "publish":
                at("done")
                relay_core_view.log_outcome("refused", exc.code, step, project=self.project_ref, tool=read.tool,
                                            request=read.request_id, commit=commit,
                                            elapsed_ms=int((time.monotonic() - started) * 1000), steps=steps)
                return False, exc.code
            code = exc.code if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", exc.code or "") else "core_view_relay_error"
            return await self._fail(read, code, "This machine could not prepare the read.", step, started, commit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every read ends with a code, never a traceback to the page
            LOGGER.warning("Problem Board resident outcome=failed code=core_view_relay_error step=%s project=%s "
                           "request=%s relay=%s error=%s", step, self.project_ref, read.request_id,
                           self.relay_label, type(exc).__name__)
            return await self._fail(read, "core_view_relay_error", "This machine could not answer the read.",
                                    step, started, commit)
        at("done")
        steps.pop("done", None)
        relay_core_view.log_outcome("answered", "", "publish", project=self.project_ref, tool=read.tool,
                                    request=read.request_id, commit=commit, answer_size=size,
                                    elapsed_ms=int((time.monotonic() - started) * 1000), steps=steps)
        return True, ""

    async def journal_write(self, read: ResidentInput) -> tuple[bool, str]:
        """W1218 part 2: apply one agent's journal write to the project's journal and answer with where it landed."""

        started = time.monotonic()
        step, commit = "lease", ""
        try:
            if self.lease is None or (read.card_revision is not None
                                      and read.card_revision != self.lease.card_revision):
                await self.register()
            step = "location"
            source = self._settled(await self.source())
            pins = dict(source.source_pins or {})
            core = pins.get("core") if isinstance(pins.get("core"), Mapping) else None
            host_source = not source.builtin and str((self.lease.knowledge if self.lease else {}).get(
                "kind") or "") == "host"
            if source.builtin or (core is None and not host_source):
                raise relay_core_view.CoreViewError("journal_write_not_set_up",
                                                    "PM Center isn't set up for this project, so it has no journal.",
                                                    step="location")
            repositories = dict(source.repositories or {})
            if host_source:
                settings = await asyncio.to_thread(relay_core_view._project_settings, source.project_root)
            else:
                settings = await self._settings_at(Path(repositories[str(core["repository"])]), str(core["commit"]),
                                                   str(core.get("path") or "."))
            roots = [row for row in (settings.get("journals") or []) if isinstance(row, Mapping)]
            step = "write"
            root = relay_journal_write.pick_root(roots, read.input)
            if host_source and not root.get("repository") and not root.get("host"):
                path = PurePosixPath(str(root["path"]))
                if path.is_absolute() or ".." in path.parts or path.parts[:1] == ("~",):
                    raise relay_core_view.CoreViewError(
                        "journal_write_root_unreadable", "The journal must be inside the project folder.", step="write")
                result = await relay_journal_write.write_on_machine(
                    folder=source.project_root, root={**root, "host": self.host_id}, value=read.input,
                    project_ref=self.project_ref, request_id=read.request_id)
            elif str(root.get("host") or ""):
                if str(root["host"]) != self.host_id:
                    raise relay_core_view.CoreViewError("journal_write_root_elsewhere",
                                                        "This journal is kept on another machine.", step="write")
                folder = Path(os.path.expanduser("~")) if str(root["path"]).startswith("~") else Path("/")
                if host_source:
                    self._host_folder(str(root["path"]))
                result = await relay_journal_write.write_on_machine(
                    folder=folder, root={**root, "path": str(root["path"]).lstrip("~/").lstrip("/")},
                    value=read.input, project_ref=self.project_ref, request_id=read.request_id)
            else:
                label = str(root.get("repository") or "")
                clone = repositories.get(label)
                repository = self._repository_for(label) or (
                    relay_core_view._github_repository(str((self.lease.knowledge if self.lease else {}).get(
                        "repository") or "")) if core is not None and label == str(core["repository"]) else "")
                if not clone or not repository:
                    raise relay_core_view.CoreViewError("journal_write_root_unreadable",
                                                        "This machine has no copy of the journal's repository.",
                                                        step="write")
                program, package_root = "", ""
                with contextlib.suppress(Exception):
                    from .push_index_check import knowledge_program

                    program = knowledge_program()
                    package_root = str(relay_core_view.package_paths().get("package_root") or "")
                result = await relay_journal_write.write_in_repository(
                    clone=Path(clone), repository=repository, root=root, value=read.input,
                    state_root=self.state_root, project_id=self.project_id, project_ref=self.project_ref,
                    request_id=read.request_id, token=self.token_for(repository), program=program,
                    package_root=package_root)
                commit = str(result.get("commit") or "")
            step = "publish"
            answer = {"structuredContent": result,
                      "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
            await self._governed(relay_core_view.PUBLISH_ACTION,
                                 {"request_id": read.request_id, "answer": answer, "source_commit": commit},
                                 "publish")
        except relay_core_view.CoreViewError as exc:
            return await self._fail(read, exc.code, exc.reason, exc.step, started, commit)
        except DomainError as exc:
            if step == "publish":
                return False, exc.code
            code = exc.code if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", exc.code or "") else "journal_write_failed"
            reason = str(exc) or "The entry could not be written."
            current = str((exc.details or {}).get("version") or "")
            if current:
                # The agent re-reads and redoes its edits against this version (W1218 part 2).
                reason = f"{reason} Current version: {current}"
            return await self._fail(read, code, reason, step, started, commit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every write ends with a code
            LOGGER.warning("Problem Board resident outcome=failed code=journal_write_failed step=%s project=%s "
                           "request=%s relay=%s error=%s", step, self.project_ref, read.request_id,
                           self.relay_label, type(exc).__name__)
            return await self._fail(read, "journal_write_failed", "The entry could not be written.", step, started,
                                    commit)
        relay_core_view.log_outcome("answered", "", "publish", project=self.project_ref, tool=read.tool,
                                    request=read.request_id, commit=commit,
                                    elapsed_ms=int((time.monotonic() - started) * 1000))
        return True, ""

    async def project_file(self, read: ResidentInput) -> tuple[bool, str]:
        """View or edit one of the project's files in this machine's own clone of its repository."""

        started = time.monotonic()
        step, commit = "lease", ""
        try:
            if self.lease is None or (read.card_revision is not None
                                      and read.card_revision != self.lease.card_revision):
                await self.register()
            step = "location"
            core_path = ""
            catalog = read.tool in (relay_project_files.FILES_LIST_TOOL, relay_project_files.FILES_WRITE_TOOL)
            # W1318: a file the board admitted only by its place in the data folder must be on the catalog
            by_catalog = not catalog and str(read.input.get("listed") or "") == "catalog"
            if catalog or by_catalog:
                # W1318: the list is the data place's own catalog (project-files.yaml), read and written where the
                # card's knowledge lives, never at a path the request names
                knowledge = dict(self.lease.knowledge) if self.lease else {}
                if str(knowledge.get("kind") or "") != "git":
                    raise relay_core_view.CoreViewError(
                        "project_files_place_not_git", "This project's knowledge isn't in a repository, so its "
                        "files are listed from the project's card for now.", step="location")
                alias = relay_project_files.clean_alias(knowledge.get("alias"))
                core_path = relay_project_files.clean_path(knowledge.get("path") or ".") \
                    if str(knowledge.get("path") or ".") not in ("", ".") else ""
                path = ""
                if by_catalog:
                    if relay_project_files.clean_alias(read.input.get("alias")) != alias:
                        raise relay_project_files._refuse("project_file_not_listed",
                                                          "Only a file on the project's list can be opened here.")
                    path = relay_project_files.clean_path(read.input.get("path"))
            else:
                alias = relay_project_files.clean_alias(read.input.get("alias"))
                path = relay_project_files.clean_path(read.input.get("path"))
            source = self._settled(await self.source())
            clone = dict(source.repositories or {}).get(alias)
            repository = self._repository_for(alias)
            if not clone or not repository:
                raise relay_core_view.CoreViewError("project_file_repository_unreadable",
                                                    "This machine has no copy of that file's repository.",
                                                    step="location")
            if by_catalog:
                step = "listed"
                await relay_project_files.require_listed(
                    clone=Path(clone), repository=repository, core_path=core_path, path=path,
                    state_root=self.state_root, project_id=self.project_id, token=self.token_for(repository))
            if read.tool == relay_project_files.FILES_LIST_TOOL:
                step = "read"
                result = await relay_project_files.list_files(
                    clone=Path(clone), repository=repository, core_path=core_path, state_root=self.state_root,
                    project_id=self.project_id, token=self.token_for(repository))
            elif read.tool == relay_project_files.FILE_READ_TOOL:
                step = "read"
                result = await relay_project_files.read_file(
                    clone=Path(clone), repository=repository, path=path, state_root=self.state_root,
                    project_id=self.project_id, token=self.token_for(repository))
            else:
                step = "write"
                program, package_root = "", ""
                with contextlib.suppress(Exception):
                    from .push_index_check import knowledge_program

                    program = knowledge_program()
                    package_root = str(relay_core_view.package_paths().get("package_root") or "")
                if read.tool == relay_project_files.FILES_WRITE_TOOL:
                    result = await relay_project_files.write_catalog(
                        clone=Path(clone), repository=repository, core_path=core_path, files=read.input.get("files"),
                        base_commit=read.input.get("base_commit"), policy=str(read.input.get("file_edits") or ""),
                        requested_by=str(read.input.get("author") or ""), state_root=self.state_root,
                        project_id=self.project_id, project_ref=self.project_ref, request_id=read.request_id,
                        token=self.token_for(repository), program=program, package_root=package_root)
                else:
                    result = await relay_project_files.write_file(
                        clone=Path(clone), repository=repository, path=path,
                        base_version=str(read.input.get("version") or ""),
                        content=str(read.input.get("content") or ""), policy=str(read.input.get("file_edits") or ""),
                        requested_by=str(read.input.get("author") or ""), state_root=self.state_root,
                        project_id=self.project_id, project_ref=self.project_ref, request_id=read.request_id,
                        token=self.token_for(repository), program=program, package_root=package_root)
            commit = str(result.get("commit") or "")
            step = "publish"
            answer = {"structuredContent": result,
                      "content": [{"type": "text", "text": str(result.get("outcome") or "read")}]}
            await self._governed(relay_core_view.PUBLISH_ACTION,
                                 {"request_id": read.request_id, "answer": answer, "source_commit": commit},
                                 "publish")
        except relay_core_view.CoreViewError as exc:
            return await self._fail(read, exc.code, exc.reason, exc.step, started, commit)
        except DomainError as exc:
            if step == "publish":
                return False, exc.code
            code = exc.code if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", exc.code or "") else "project_file_failed"
            return await self._fail(read, code, str(exc) or "The file could not be read here.", step, started, commit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every request ends with a code
            LOGGER.warning("Problem Board resident outcome=failed code=project_file_failed step=%s project=%s "
                           "request=%s relay=%s error=%s", step, self.project_ref, read.request_id,
                           self.relay_label, type(exc).__name__)
            return await self._fail(read, "project_file_failed", "The file could not be read or saved here; try "
                                    "again.", step, started, commit)
        relay_core_view.log_outcome("answered", "", "publish", project=self.project_ref, tool=read.tool,
                                    request=read.request_id, commit=commit,
                                    elapsed_ms=int((time.monotonic() - started) * 1000))
        return True, ""

    async def _counted_folders(self, read: ResidentInput) -> tuple[bool, str]:
        try:
            return await self.folders(read)
        finally:
            self._folder_requests -= 1

    async def folders(self, read: ResidentInput) -> tuple[bool, str]:
        """W1154: list this machine's folders, or make the project's own, inside its approved roots, and answer.

        Input: ``{"op": "list", "folder": <path or "">}`` or ``{"op": "create", "folder": <parent>, "name": <name>}``.
        The answer is ``structuredContent`` with the folder rows (``machine_folders``); a refusal is one code. Paths
        go only into the answer, for the location the person saves; the log carries codes and counts.
        """

        started = time.monotonic()
        op = str(read.input.get("op") or "")
        try:
            if op == "list":
                result = await asyncio.to_thread(machine_folders.list_folders, self.allowed_roots,
                                                 str(read.input.get("folder") or ""))
                count = len(result["folders"])
            elif op == "create":
                result = await asyncio.to_thread(machine_folders.create_folder, self.allowed_roots,
                                                 str(read.input.get("folder") or ""), str(read.input.get("name") or ""))
                count = 1 if result["created"] else 0
            else:
                raise DomainError("work_machine_folder_op_invalid", "Ask this machine to list or make a folder.",
                                  status=422)
        except DomainError as exc:
            return await self._fail(read, exc.code, str(exc), "folders", started)
        except Exception as exc:  # noqa: BLE001 - every request ends with a code, never a traceback to the page
            LOGGER.warning("Problem Board resident outcome=failed code=work_machine_folder_unavailable step=folders "
                           "project=%s request=%s relay=%s error=%s", self.project_ref, read.request_id,
                           self.relay_label, type(exc).__name__)
            return await self._fail(read, "work_machine_folder_unavailable", "This machine could not read its folders.",
                                    "folders", started)
        try:
            await self._governed(relay_core_view.PUBLISH_ACTION,
                                 {"request_id": read.request_id, "answer": {"structuredContent": result},
                                  "source_commit": ""}, "publish")
        except (DomainError, relay_core_view.CoreViewError) as exc:
            LOGGER.warning("Problem Board resident outcome=refused code=%s step=publish project=%s request=%s "
                           "tool=%s relay=%s", exc.code, self.project_ref, read.request_id, MACHINE_FOLDERS_TOOL,
                           self.relay_label)
            return False, exc.code
        LOGGER.info("Problem Board resident outcome=answered code=- step=folders project=%s request=%s op=%s count=%d "
                    "elapsed_ms=%d relay=%s", self.project_ref, read.request_id, op, count,
                    int((time.monotonic() - started) * 1000), self.relay_label)
        return True, ""

    async def _fail(self, read: ResidentInput, code: str, reason: str, step: str, started: float,
                    commit: str = "") -> tuple[bool, str]:
        relay_core_view.log_outcome("failed", code, step, project=self.project_ref, tool=read.tool,
                                    request=read.request_id, commit=commit,
                                    elapsed_ms=int((time.monotonic() - started) * 1000))
        try:
            await self._governed(relay_core_view.FAIL_ACTION, {"request_id": read.request_id, "code": code,
                                                              "reason": reason[: relay_core_view.REASON_MAX]}, "fail")
        except Exception as exc:  # noqa: BLE001 - the page's own timeout tells the person; the code stays logged
            LOGGER.warning("Problem Board resident outcome=refused code=%s step=fail project=%s request=%s relay=%s",
                           getattr(exc, "code", "") or type(exc).__name__, self.project_ref, read.request_id,
                           self.relay_label)
        return False, code

    # -- the source --

    def _repository_for(self, alias: str) -> str:
        for row in (self.lease.repositories if self.lease else ()):
            if str(row.get("alias") or "") == alias:
                return relay_core_view._github_repository(str(row.get("repository") or row.get("url") or "")) or (
                    str(row.get("repository") or "").lower())
        return ""

    async def source(self, *, index_machine: bool = False) -> relay_core_view.CoreSource:
        """What the viewer reads, from the lease's card settings only: built-ins, a host folder, or the Core pinned
        at its default branch's newest commit in the resident's own clone, with every linked repository beside it.

        ``index_machine`` (the background warm only, never a read) first brings the index of each place the project
        keeps on this machine current (W1165, :mod:`machine_index`)."""

        lease = self.lease
        knowledge = dict(lease.knowledge) if lease else {}
        kind = str(knowledge.get("kind") or "")
        if not kind or not str(knowledge.get("location") or knowledge.get("path") or knowledge.get("alias") or ""):
            # No location yet: the board's own pages under "not set up" (W1219 step 2b), else the package's fixture.
            return relay_core_view.builtin_source(Path(relay_core_view.package_paths()["package_root"]),
                                                  snapshot_root=Path(self.state_root) / "not-set-up")
        if kind == "host":
            if index_machine and lease is not None and lease.onboarding:
                # W1174 part 1: a new project's first pages, once, before the folder is read (it may not exist yet)
                await self._onboard(str(knowledge.get("path") or ""), lease.onboarding)
            hosted = await asyncio.to_thread(self._host_source, str(knowledge.get("path") or ""))
            if index_machine:
                settings = relay_core_view._project_settings(hosted.project_root)
                self._log_places_elsewhere(settings, "")
                self._note_place("builtins", self._builtins_refusal(settings))
                await self._index_machine_places(settings, content=hosted.project_root)
            return hosted
        if kind != "git":
            raise relay_core_view.CoreViewError("core_view_location_invalid",
                                                f"The card's knowledge location kind {kind[:16]!r} is not served.",
                                                step="location")
        alias = str(knowledge.get("alias") or "")
        core_path = str(PurePosixPath(str(knowledge.get("path") or ".")))
        if core_path.startswith("/") or ".." in PurePosixPath(core_path).parts:
            raise relay_core_view.CoreViewError("core_view_location_invalid", "The Core's path leaves its repository.",
                                                step="location")
        repository = (relay_core_view._github_repository(str(knowledge.get("repository") or ""))
                      or str(knowledge.get("repository") or "").lower() or self._repository_for(alias))
        assert self._clones is not None
        clone, commit = await self._clones.fetch(label=alias, repository=repository, core_path=core_path,
                                                 project_id=self.project_id, token=self.token_for(repository),
                                                 identity=_identity_of(self.identity_for, repository))
        repositories = {alias: str(clone.resolve())}
        pins: dict[str, Any] = {"core": {"repository": alias, "commit": commit, "path": core_path}}
        wanted: list[tuple[str, str]] = []
        for row in (lease.repositories if lease else ()):
            label = str(row.get("alias") or "")
            linked = (relay_core_view._github_repository(str(row.get("repository") or row.get("url") or ""))
                      or str(row.get("repository") or "").lower())
            if not label or label == alias or not _LABEL.fullmatch(label) or not _REPOSITORY.fullmatch(linked or ""):
                continue
            wanted.append((label, linked))
        # Review of #1087: linked repositories fetch side by side, at most LINKED_FETCH_CONCURRENCY at a time, so the
        # first read after a quiet minute does not pay every fetch in turn.
        gate = asyncio.Semaphore(LINKED_FETCH_CONCURRENCY)

        async def fetch_linked(label: str, linked: str) -> tuple[str, Path, str] | None:
            async with gate:
                try:
                    linked_clone, linked_commit = await self._clones.fetch(
                        label=label, repository=linked, core_path="", project_id=self.project_id,
                        token=self.token_for(linked), identity=_identity_of(self.identity_for, linked))
                except relay_core_view.CoreViewError as exc:
                    # A linked repository this machine cannot read marks only its nodes (v3 point 5).
                    LOGGER.warning("Problem Board resident outcome=skipped code=%s step=linked project=%s label=%s "
                                   "relay=%s", exc.code, self.project_ref, label, self.relay_label)
                    return None
            return label, linked_clone, linked_commit

        for fetched in await asyncio.gather(*(fetch_linked(label, linked) for label, linked in wanted)):
            if fetched is None:
                continue
            label, linked_clone, linked_commit = fetched
            repositories[label] = str(linked_clone.resolve())
            pins[label] = {"repository": label, "commit": linked_commit, "path": ""}
        settings = await self._settings_at(clone, commit, core_path)
        results_label = _local_results_label(settings, {alias, *(label for label, _ in wanted)})
        if results_label:
            repositories[results_label] = str((await self._results_home(results_label, repository)).resolve())
        config_base = relay_core_view._config_from_settings(settings)
        machine_digest = ""
        if index_machine:
            self._log_places_elsewhere(settings, commit)
            self._note_place("builtins", self._builtins_refusal(settings))
            await self._index_machine_places(settings)
        if relay_core_view.machine_supported():
            config_base["machine"] = self.machine()
            machine_digest = await asyncio.to_thread(self._machine_places_digest, settings)
        await self._show_results(settings, repositories, pins, config_base, local=results_label)
        snapshot_root = self.state_root / "pins"
        snapshot_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(snapshot_root, 0o700)
        return relay_core_view.CoreSource(
            project_root=(clone / Path(*PurePosixPath(core_path).parts)).resolve(), source_commit=commit,
            builtin=False, config_base=config_base, source_pins=pins,
            repositories=repositories, snapshot_root=str(snapshot_root.resolve()), machine_digest=machine_digest)

    async def _show_results(self, settings: Mapping[str, Any], repositories: Mapping[str, str],
                            pins: dict[str, Any], config_base: dict[str, Any], *, local: str) -> None:
        """Let the read-only viewer show the experiment's runs and results (W1123 gap 2), and record the results home.

        The viewer reads results from a pinned tree of their own (its ``source_pins.results``, with a matching
        ``results``: "The configured results home needs its own source pin"). The pin is the results folder's newest
        commit; the viewer stays read-only, so a Run there is refused (``viewer_read_only``) and nothing is written.
        A results folder with no commit yet, or none holding the results path, is pinned to nothing: the Lab shows no
        runs, a plain state, never an error. Every outcome is logged with its code.
        """

        label, path, branch = _results_setting(settings)
        checkout = str(repositories.get(label) or "") if label else ""
        commit, code = "", "core_view_results_unset"
        if checkout:
            code = "core_view_results_empty"
            try:
                # A card repository's clone is read at the commit fetched for it; the local folder at its HEAD.
                fetched = pins.get(label) if isinstance(pins.get(label), Mapping) else {}
                head = str(fetched.get("commit") or "") or (await relay_core_view._git(
                    ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], cwd=Path(checkout))).decode(
                    "ascii", errors="replace").strip()
                if _COMMIT_ID.fullmatch(head):
                    await relay_core_view._git(["cat-file", "-e", f"{head}:{path}" if path != "." else head],
                                               cwd=Path(checkout), output=False)
                    commit, code = head, "-"
            except relay_core_view.CoreViewError:
                pass
        elif label:
            code = "core_view_results_unavailable"   # a card repository this machine could not fetch
        if commit:
            pins["results"] = {"repository": label, "commit": commit, "path": path}
            results: dict[str, Any] = {"checkout": checkout, "path": path, "push": False}
            if branch:
                results["branch"] = branch
            config_base["results"] = results
        outcome = "pinned" if commit else "none"
        LOGGER.info("Problem Board resident outcome=%s code=%s step=results project=%s label=%s commit=%s relay=%s",
                    outcome, code, self.project_ref, label or "-", commit[:12] or "-", self.relay_label)
        identified = getattr(self._clones, "_identified", {})
        identity_key = f"{RESULTS_DIRNAME}:{label}" if local else label
        record = {"schema": RESULTS_RECORD_SCHEMA, "project_ref": self.project_ref, "label": label,
                  "folder": checkout, "path": path if label else "", "kind": "local" if local else (
                      "repository" if label else "unset"), "commit": commit, "code": code,
                  "identity": bool(identified.get(identity_key))}
        target = self.state_root / RESULTS_RECORD
        if read_json(target, required=False) != record:
            await asyncio.to_thread(atomic_write_json, target, record)

    async def _results_home(self, label: str, core_repository: str) -> Path:
        """The machine's own results folder for a results label no card repository has (the Lab's local results).

        The project's settings name the results home as a repository label and a folder; when no card repository has
        that label, the serving machine keeps it in a local git repository of its own, never fetched and never pushed
        from here: ``core-view/residents/<project>/results/<label>``. It is made once with ``git init`` and gets the
        same repository-local commit identity as the clones, the Card's commit email coming with the key issued for
        the Core's fetch, so the viewer can commit a run's records in it.
        """

        assert self._clones is not None
        folder = self.state_root / RESULTS_DIRNAME / label
        if not (folder / ".git").is_dir():
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(folder.parent, 0o700)
            await relay_core_view._git(["init", "--quiet"], cwd=folder, output=False)
            LOGGER.info("Problem Board resident outcome=created code=- step=results project=%s label=%s relay=%s",
                        self.project_ref, label, self.relay_label)
        await self._clones._identify(f"{RESULTS_DIRNAME}:{label}", folder,
                                     _identity_of(self.identity_for, core_repository))
        return folder

    async def _settings_at(self, clone: Path, commit: str, core_path: str) -> dict[str, Any]:
        import yaml

        relative = PurePosixPath(core_path)
        for candidate in (relative / relay_core_view.PACKAGE_DATA / "project.yaml", relative / "project.yaml"):
            try:
                text = (await relay_core_view._git(["show", f"{commit}:{candidate}"], cwd=clone)).decode(
                    "utf-8", errors="replace")
            except relay_core_view.CoreViewError:
                continue
            try:
                value = yaml.safe_load(text)
            except yaml.YAMLError:
                value = None
            return dict(value) if isinstance(value, Mapping) else {}
        return {}

    async def _onboard(self, raw: str, values: Mapping[str, Any]) -> None:
        """W1174 part 1: write a new project's first pages into its content folder with ``knowledge onboard``, once.

        claude-e-main's conditions: the folder is resolved with links followed and must lie inside this machine's
        approved roots (the program itself refuses a folder that is a link or holds anything); the board's values go
        to the program as text, the name and namespace checked as slugs; the outcome is reported on the next register
        and logged with its code, never the folder or the goal. A refused folder is tried again at most every ten
        minutes, while the board still asks."""

        if not relay_core_view.onboard_supported():
            return
        key = raw
        now = time.monotonic()
        if now - self._onboarding_tried.get(key, -ONBOARDING_RETRY_SECONDS) < ONBOARDING_RETRY_SECONDS:
            return
        self._onboarding_tried[key] = now
        code = await asyncio.to_thread(self._onboard_folder, raw, values)
        self._onboarding_report = {"state": "written"} if code == "written" else {"state": "refused", "code": code}
        (LOGGER.info if code == "written" else LOGGER.warning)(
            "Problem Board resident outcome=%s code=%s step=onboard project=%s relay=%s",
            "written" if code == "written" else "refused", "-" if code == "written" else code, self.project_ref,
            self.relay_label)

    def _onboard_folder(self, raw: str, values: Mapping[str, Any]) -> str:
        """Run ``knowledge onboard`` for the folder; answer ``written`` or the refusal's code."""

        name, namespace = str(values.get("name") or ""), str(values.get("namespace") or "knowledge")
        if not raw or not ONBOARDING_SLUG.fullmatch(name) or not ONBOARDING_SLUG.fullmatch(namespace):
            return "onboarding_value_invalid"
        resolved = Path(raw).expanduser().resolve(strict=False)
        roots = [Path(root).expanduser().resolve() for root in self.allowed_roots if root]
        if not any(resolved == root or root in resolved.parents for root in roots) or resolved in roots:
            return "onboarding_folder_outside_roots"
        try:
            paths = relay_core_view.package_paths()
        except relay_core_view.CoreViewError as exc:
            return exc.code
        program = str(paths.get("knowledge") or "")
        if not program:
            return "knowledge_program_missing"
        # A project has no goal any more (removed 9 Dec 2026): its knowledge base starts with its title as the
        # summary, never "Unset".
        title = str(values.get("title") or name)[:200]
        args = [program, "onboard", "--package", str(paths["package_root"]), "--folder", str(resolved),
                "--name", name, "--title", title, "--summary", title, "--namespace", namespace,
                "--date", time.strftime("%Y-%m-%d", time.gmtime())]
        try:
            done = self.run_program(args, capture_output=True, text=True, timeout=ONBOARDING_TIMEOUT_SECONDS,
                                    check=False)
        except subprocess.TimeoutExpired:
            return "onboarding_timeout"
        except (OSError, subprocess.SubprocessError):
            return "onboarding_program_failed"
        try:
            answer = json.loads((done.stdout or "").strip().splitlines()[-1]) if (done.stdout or "").strip() else {}
        except (ValueError, IndexError):
            answer = {}
        if done.returncode == 0 and answer.get("record_type") == "project_initialization":
            return "written"
        found = str(answer.get("code") or "") if isinstance(answer, Mapping) else ""
        return found if ONBOARDING_CODE.fullmatch(found) else "onboarding_failed"

    def _host_folder(self, raw: str) -> Path:
        """The card's ``host:`` folder resolved on this machine, inside an approved root; refused with the codes the
        board's place sentence maps (W1165 PR 5, :func:`place_code`)."""

        if not raw:
            raise relay_core_view.CoreViewError("core_view_location_invalid", "The card names no host folder.",
                                                step="location")
        folder = Path(raw).expanduser()
        try:
            resolved = folder.resolve(strict=True)
        except OSError:
            raise relay_core_view.CoreViewError("core_view_core_unavailable",
                                                "The card's host folder is not on this machine.",
                                                step="location") from None
        roots = [Path(root).expanduser().resolve() for root in self.allowed_roots if root]
        if not any(resolved == root or root in resolved.parents for root in roots):
            raise relay_core_view.CoreViewError("core_view_location_outside_roots",
                                                "The card's host folder is outside this machine's approved roots.",
                                                step="location")
        return resolved

    def _content_refusal(self, knowledge: Mapping[str, Any]) -> dict[str, str] | None:
        """W1165 PR 5: the card's content folder refused by this machine, from the same check as a read (never the
        viewer); None for a git Core or a folder it serves. The fingerprint is of the card's location as sent."""

        if str(knowledge.get("kind") or "") != "host":
            return None
        try:
            self._host_folder(str(knowledge.get("path") or ""))
        except relay_core_view.CoreViewError as exc:
            return refused_place("content", exc.code, str(knowledge.get("location") or ""))
        return None

    def _host_source(self, raw: str) -> relay_core_view.CoreSource:
        """A ``host:`` Core, read in place: inside an approved root, with no symlink leaving it."""

        resolved = self._host_folder(raw)
        config_base = relay_core_view.project_config(resolved)
        # W1165: the folder has no commit, so what names it for the warm is its index manifest (and the guide's, when
        # it links one kept here); the viewer keeps the layout it derives from that index in the resident's own
        # snapshot folder, never in the person's folder. With the serving machine's own index folder, that index is
        # the generation the background pass built, named for the viewer so a read stays on the one it warmed.
        if relay_core_view.index_out_supported():
            index_out = self._index_out()
            generation = _current_generation(index_out)
            config_base["index_out"] = str(index_out)
            if generation:
                config_base["index_generation"] = generation
            digests = [f"content:{_file_digest(index_out / generation / 'manifest.json') if generation else 'none'}"]
        else:
            digests = [f"content:{_file_digest(resolved / 'data' / 'index' / 'manifest.json')}"]
        if relay_core_view.machine_supported():
            config_base["machine"] = self.machine()
            builtins = self._machine_places_digest(relay_core_view._project_settings(resolved))
            if builtins:
                digests.append(builtins)
        snapshot_root = self.state_root / "pins"
        snapshot_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(snapshot_root, 0o700)
        return relay_core_view.CoreSource(project_root=resolved, source_commit="", builtin=False,
                                          config_base=config_base, snapshot_root=str(snapshot_root.resolve()),
                                          machine_digest="+".join(digests))

    def _index_out(self) -> Path:
        """The resident's own folder for the content folder's index generations (W1165), private to this user."""

        out = self.state_root / "index" / "content"
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(out, 0o700)
        return out.resolve()

    def machine(self) -> dict[str, Any]:
        """This machine as its own host configuration describes it (W1165): its id, its user's home and the folders
        its owner approved. The viewer resolves a place kept on one of the project's machines only with it; it is
        never taken from the board."""

        return {"host": self.host_id, "home": str(Path.home()),
                "allowed": [str(root) for root in self.allowed_roots if root]}

    def _machine_builtins(self, settings: Mapping[str, Any]) -> Path | None:
        """The built-in origin's folder when the settings keep it on this machine inside an approved folder."""

        builtins = settings.get("builtins")
        if not isinstance(builtins, Mapping) or str(builtins.get("host") or "") != self.host_id:
            return None
        folder = Path(str(builtins.get("path") or "")).expanduser()
        if not any(is_inside(folder, root) for root in self.allowed_roots if root):
            return None
        return folder

    def _builtins_refusal(self, settings: Mapping[str, Any]) -> dict[str, str] | None:
        """W1165 PR 5: the built-in origin kept on this machine in a folder its owner doesn't allow, or one it
        doesn't have; None when it is fine or kept elsewhere."""

        builtins = settings.get("builtins")
        if not isinstance(builtins, Mapping) or str(builtins.get("host") or "") != self.host_id:
            return None
        raw = str(builtins.get("path") or "")
        folder = Path(raw).expanduser()
        if not any(is_inside(folder, root) for root in self.allowed_roots if root):
            return refused_place("builtins", PLACE_OUTSIDE_CODE, raw)
        if not folder.is_dir():
            return refused_place("builtins", PLACE_MISSING_CODE, raw)
        return None

    def _log_places_elsewhere(self, settings: Mapping[str, Any], commit: str) -> None:
        """The warm's warning for places the settings keep on another machine (W1165 4d): logged once per settings
        commit (a host folder has none: once per set of places), with the kind and the machine id only, never a
        path. The board refuses new such places; this names those saved before."""

        found = places_on_other_machines(settings, self.host_id)
        key = (commit, tuple(found))
        if not found or key == self._places_elsewhere_logged:
            return
        self._places_elsewhere_logged = key
        for kind, host in found:
            LOGGER.warning("Problem Board resident outcome=warned code=core_view_place_on_another_machine step=warm "
                           "project=%s place=%s host=%s relay=%s", self.project_ref, kind, host, self.relay_label)

    async def _index_machine_places(self, settings: Mapping[str, Any], *, content: Path | None = None) -> None:
        """The background pass's index step for the places the project keeps on this machine (W1165 4b): its content
        folder (a ``host:`` Core) and its built-in origin. A failure is logged by :mod:`machine_index` and the warm
        goes on; the viewer then refuses what is not current, with its own code."""

        places: list[machine_index.MachinePlace] = []
        if content is not None:
            index_out = self._index_out() if relay_core_view.index_out_supported() else None
            places.append(machine_index.MachinePlace("content", content, index_out=index_out))
        origin = self._machine_builtins(settings)
        if origin is not None and origin.is_dir():
            if relay_core_view.builtins_origin_supported():
                places.append(machine_index.MachinePlace("builtins", origin))
            else:
                LOGGER.warning("Problem Board resident outcome=skipped code=builtins_origin_unsupported step=index "
                               "project=%s place=builtins", self.project_ref)
        if not places:
            return
        try:
            paths = relay_core_view.package_paths()
        except relay_core_view.CoreViewError as exc:
            LOGGER.warning("Problem Board resident outcome=skipped code=%s step=index project=%s", exc.code,
                           self.project_ref)
            return
        program = str(paths.get("knowledge") or "")
        if not program:
            LOGGER.warning("Problem Board resident outcome=skipped code=knowledge_program_missing step=index project=%s",
                           self.project_ref)
            return
        cache_root = self.state_root / "index-cache"
        cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        await machine_index.index_places(places, program=program, package_root=str(paths["package_root"]),
                                         cache_root=cache_root, project_ref=self.project_ref,
                                         host=self.host_id if relay_core_view.index_host_supported() else "")

    def _machine_places_digest(self, settings: Mapping[str, Any]) -> str:
        """What names the places the project keeps on this machine for the warm (W1165): the built-in origin's
        index manifest, as the viewer names its snapshot. A place on another machine adds nothing (the viewer
        refuses it); one outside the approved folders, or with no index yet, is named as such, so a fix rewarms."""

        builtins = settings.get("builtins")
        if not isinstance(builtins, Mapping) or str(builtins.get("host") or "") != self.host_id:
            return ""
        folder = self._machine_builtins(settings)
        if folder is None:
            return "outside"
        try:
            manifest = (folder / "builtins-index" / "manifest.json").read_bytes()
        except OSError:
            return "missing"
        return "builtins:" + hashlib.sha256(manifest).hexdigest()[:16]


# --- the supervisor's part ------------------------------------------------------------------------------------------

def _current_generation(index_out: Path) -> str:
    """The name of the generation ``current`` names in the resident's index folder (W1165); "" when there is none yet
    or the name is not a generation (the viewer then answers that PM Center is getting ready)."""

    try:
        name = (index_out / "current").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not name.startswith("gen-") or "/" in name or "\\" in name or name == "gen-" or not (index_out / name).is_dir():
        return ""
    return name


def _file_digest(path: Path) -> str:
    """A file's sha256, the first 16 hex characters; ``missing`` when it can't be read (the viewer then says why)."""

    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return "missing"


def warm_key(source: relay_core_view.CoreSource) -> str:
    """What a warm prepares: the commit, the places the project keeps on this machine (W1165), which change without a
    commit, and the installed viewer's build, which an install in place changes without a commit or a relay restart.
    The viewer names its snapshots by its build too, so a new build at the same commit must be warmed again, or a
    person's read finds no snapshot for it (W1166, 6 Dec 2026)."""

    key = source.source_commit + (f"+{source.machine_digest}" if source.machine_digest else "")
    build = viewer_build()
    return key + (f"@{build}" if build else "")


def viewer_build() -> str:
    """The installed PM Center viewer's build, cheaply: its program's path, size and modification time, and the
    package's release record. Empty when no viewer is installed (a read then says so itself)."""

    try:
        paths = relay_core_view.package_paths()
    except relay_core_view.CoreViewError:
        return ""
    digest = hashlib.sha256()
    program = str(paths.get("project_viewer") or "")
    try:
        found = os.stat(program)
        digest.update(f"{program}:{found.st_size}:{found.st_mtime_ns}".encode())
    except OSError:
        digest.update(b"-")
    try:
        digest.update(Path(str(paths.get("package_root") or ""), "release.yaml").read_bytes())
    except OSError:
        digest.update(b"-")
    return digest.hexdigest()[:16]


def results_home(config_path: str | Path, field_root: str | Path, project_ref: str) -> dict[str, Any]:
    """The results home this machine's resident uses for one project, for ``pb host resident results-home``.

    An agent running a Lab Run on the serving machine passes ``run-live --repository <label>=<folder>`` (route A of
    W1123): the Run commits each landed unit in that folder with the folder's own commit identity, and the serving
    machine's read-only viewer then shows it. The resident writes what it last handed the viewer at every read and
    background refresh; this only reads that record and checks the folder. Every refusal has a code and a plain
    sentence, and the outcome is logged with its code, never the commit email.
    """

    def refuse(code: str, message: str, status: int = 409) -> DomainError:
        LOGGER.warning("Problem Board resident outcome=refused code=%s step=results-home project=%s", code,
                       project_ref)
        return DomainError(code, message, status=status)

    if not _PROJECT_REF.fullmatch(project_ref or ""):
        raise refuse("work_resident_project_invalid", "Name the project as work:project:<id>.", 400)
    if not any(row.project_ref == project_ref for row in load_residents(config_path)):
        raise refuse("resident_results_home_not_served",
                     "This machine does not serve PM Center for that project, so it keeps no results home for it.")
    project_id = project_ref.split(":", 2)[2]
    record = read_json(Path(field_root).parent / "core-view" / "residents" / project_id / RESULTS_RECORD,
                       required=False)
    if record.get("schema") != RESULTS_RECORD_SCHEMA:
        raise refuse("resident_results_home_not_ready",
                     "PM Center has not been read on this machine yet. Open it once, then try again.")
    label, folder = str(record.get("label") or ""), str(record.get("folder") or "")
    if not label:
        raise refuse("resident_results_home_unset",
                     "The project's settings name no results home, so a Run has nowhere to keep its results.")
    if not folder or not (Path(folder) / ".git").exists():
        raise refuse("resident_results_home_unavailable",
                     "This machine could not prepare the project's results folder. Open PM Center once, then try "
                     "again; if it stays, check the machine's access to the project's repositories.")
    if not record.get("identity"):
        raise refuse("resident_results_home_identity_unknown",
                     "The results folder has no commit identity yet, so a Run could not save its results. Open PM "
                     "Center once so this machine sets it, then try again.")
    LOGGER.info("Problem Board resident outcome=answered code=- step=results-home project=%s label=%s", project_ref,
                label)
    return {"schema": RESULTS_RECORD_SCHEMA, "project_ref": project_ref, "label": label, "folder": folder,
            "path": str(record.get("path") or "."), "kind": str(record.get("kind") or ""),
            "runs": "yes" if record.get("commit") else "none yet",
            "run_live_argument": f"--repository {label}={folder}",
            "rule": "Pass run_live_argument to run-live for a Lab Run on this machine; the board's Lab shows its "
                    "results after the Run commits them."}


@dataclass(frozen=True)
class ResidentChannel:
    """The connector's view of a resident: a profile and stable labels, never a worker."""

    profile: str
    worker_name: str
    worker_identity: str
    project_ref: str


def resident_channel(host_id: str, resident: ResidentConfig) -> ResidentChannel:
    digest = hashlib.sha256(f"{host_id}\0{resident.project_ref}".encode("utf-8")).hexdigest()[:12]
    return ResidentChannel(profile=resident.profile, worker_name=f"resident-{digest}",
                           worker_identity=f"resident:{resident.project_ref}", project_ref=resident.project_ref)


def _written_at(path: Path) -> int:
    """When ``path`` was last written (0 when it cannot be read): an authorize rewrites residents.json."""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


class ResidentRunner:
    """One task per configured resident in the login relay process, independent of every worker turn.

    ``connector(host, channel, replacement_epoch=...)`` is the relay's Card connector (the same one a worker uses)
    and yields a Data Bus client with ``set_event_hook`` and ``github_key``. ``direct(host, channel, action,
    project_ref, payload)`` is the direct HTTPS governed call with that Card. ``direct_session(host, channel)``, when
    given, returns a kept governed session for that Card (``kept_session.KeptGovernedSession``): the resident then
    makes its register, publish and fail calls on it instead of opening a session per call, and closes it with its
    Card session.
    """

    def __init__(self, *, connector: Any, direct: Callable[..., Awaitable[Any]],
                 direct_session: Callable[[Any, Any], Any] | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 on_card_ended: Callable[[Any, "ResidentConfig"], Awaitable[None]] | None = None,
                 on_link: Callable[[Any, ResidentChannel, card_link.CardLinkNotice], tuple[bool, str, str]] | None = None
                 ) -> None:
        self._connector = connector
        self._direct = direct
        self._direct_session = direct_session
        self._sleep = sleep
        # W1165: what the relay does once a resident's Card is revoked (leave residents.json, drop the local Card).
        self._on_card_ended = on_card_ended
        self._on_link = on_link
        self._tasks: dict[tuple[str, str], asyncio.Task[Any]] = {}
        # The residents whose Card ended: never started again by this relay, even if forgetting them failed.
        self._ended: set[tuple[str, str]] = set()
        # The residents waiting for a reconnect, with residents.json as it was when they stopped: started again once
        # that file is written again (an authorize writes it) or the board wakes them.
        self._reconnect: dict[tuple[str, str], int] = {}
        self.servers: dict[str, ResidentServer] = {}
        self._github_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._github_missing: dict[tuple[str, str], tuple[int | None, int]] = {}
        self._github_unlinked_generation: dict[tuple[str, str], int] = {}

    def wake(self, project_ref: str) -> bool:
        """Have ``project_ref``'s resident register now (a project admin approved this machine). False when this
        relay runs none for it yet: ``reconcile`` then starts one, which registers at once anyway."""

        server = self.servers.get(project_ref)
        if server is None:
            for key in [key for key in self._reconnect if key[0] == project_ref]:
                self._reconnect.pop(key, None)   # the next reconcile starts it again
            return False
        server.wake()
        return True

    def release(self, project_ref: str) -> bool:
        """Stop this project's reads now; its next register learns whether it is stand-by. Keep its Card."""

        server = self.servers.get(project_ref)
        if server is None:
            return False
        server.stop_serving()
        return True

    def on_input(self, host: Any, channel: ResidentChannel, server: ResidentServer,
                 event: Mapping[str, Any]) -> bool:
        """The resident Card's one hook takes viewer input and board link pushes for its project."""

        try:
            link = card_link.resident_push_notice(event)
        except DomainError as exc:
            LOGGER.warning("Problem Board resident link outcome=refused code=%s step=input project=%s",
                           exc.code, server.project_ref)
            return True
        if link is None:
            return server.on_input(event)
        if link.project_ref != server.project_ref:
            return False   # another project's resident hook owns it
        if self._on_link is None:
            LOGGER.warning("Problem Board resident link outcome=refused code=work_relay_card_link_unavailable "
                           "step=input project=%s", server.project_ref)
            return True
        handled, _summary, code = self._on_link(host, channel, link)
        LOGGER.log(logging.INFO if handled else logging.WARNING,
                   "Problem Board resident link outcome=%s code=%s step=input project=%s action=%s link=%s",
                   "taken" if handled else "refused", code or "-", server.project_ref, link.action, link.link_id)
        return True

    def reconcile(self, host: Any, config_path: str | Path, state_root: Path,
                  attached: tuple[ResidentConfig, ...] = ()) -> None:
        """Start a task for each resident in ``residents.json`` and each project the machine is switched on for
        (``attached``, W1177 machine-flow merge); stop the ones no longer named. A project in ``residents.json`` keeps
        its own resident Card: the machine Card does not serve it a second time."""

        wanted = {(row.project_ref, row.profile): row for row in load_residents(config_path)}
        named = {project for project, _profile in wanted}
        for row in attached:
            if row.project_ref not in named and _PROJECT_REF.fullmatch(row.project_ref):
                wanted[(row.project_ref, row.profile)] = row
                named.add(row.project_ref)
        for key, task in list(self._tasks.items()):
            if key not in wanted or task.done():
                if key not in wanted:
                    task.cancel()
                self._tasks.pop(key, None)
        written = _written_at(residents_path(config_path))
        for key, resident in wanted.items():
            if key in self._tasks or key in self._ended:
                continue
            if key in self._reconnect:
                if self._reconnect[key] == written:
                    continue
                self._reconnect.pop(key, None)
                LOGGER.info("Problem Board resident outcome=retrying code=- step=connect project=%s reason=reconnected",
                            resident.project_ref)
            self._tasks[key] = asyncio.ensure_future(self._run_one(host, resident, state_root, config_path))

    async def _card_ended(self, host: Any, resident: "ResidentConfig", code: str, relay: str) -> None:
        """W1165: stop serving ``resident`` for good, once: forget it here, logged, never retried."""

        self._ended.add((resident.project_ref, resident.profile))
        self.servers.pop(resident.project_ref, None)
        forgotten = False
        if resident.machine:
            # The machine's own Card: its presence read withdraws it when the board removed it; nothing to forget here
            LOGGER.warning("Problem Board resident outcome=stopped code=%s step=forget project=%s relay=%s reason=%s "
                           "machine=true", RESIDENT_CARD_ENDED_LOG_CODE, resident.project_ref, relay, code)
            return
        if self._on_card_ended is not None:
            try:
                await self._on_card_ended(host, resident)
                forgotten = True
            except Exception as exc:  # noqa: BLE001 - logged by code; the resident still stops
                LOGGER.warning("Problem Board resident outcome=failed code=work_resident_forget_failed step=forget "
                               "project=%s relay=%s error=%s", resident.project_ref, relay,
                               getattr(exc, "code", "") or type(exc).__name__)
        LOGGER.warning("Problem Board resident outcome=forgotten code=%s step=forget project=%s relay=%s reason=%s "
                       "forgotten=%s", RESIDENT_CARD_ENDED_LOG_CODE, resident.project_ref, relay, code, forgotten)

    async def _run_one(self, host: Any, resident: ResidentConfig, state_root: Path,
                       config_path: str | Path | None = None) -> None:
        channel = resident_channel(str(host.host_id), resident)
        epoch = 0
        while True:
            epoch += 1
            server: ResidentServer | None = None
            kept = self._direct_session(host, channel) if self._direct_session is not None else None
            try:
                async with self._connector(host, channel, replacement_epoch=epoch) as client:
                    issuer = getattr(client, "github_key", None)
                    # The Card's commit email, per repository, from the key it issued: the clones' commit identity.
                    emails: dict[str, str] = {}
                    resident_name = f"{getattr(host, 'host_label', '') or host.host_id} resident"

                    def token_for(repository: str, _issuer: Any = issuer) -> Callable[[], Awaitable[str]] | None:
                        if not repository or _issuer is None:
                            return None

                        async def token() -> str:
                            lease = server.lease if server is not None else None
                            owner_key = lease.github_owner_key if lease else ""
                            scope = (resident.project_ref, owner_key or channel.worker_name)
                            async with self._github_locks.setdefault(scope, asyncio.Lock()):
                                lease = server.lease if server is not None else None
                                if lease is None or (lease.github_owner_key or channel.worker_name) != scope[1]:
                                    raise relay_core_view.CoreViewError(
                                        "core_view_github_key_refused", "The serving lease changed.", step="snapshot")
                                generation = lease.github_link_generation
                                if (owner_key and lease.github_linked is False and generation is not None
                                        and self._github_unlinked_generation.get(scope) != generation):
                                    self._github_unlinked_generation[scope] = generation
                                    self._github_missing.setdefault(scope, (generation, lease.github_check))
                                elif lease.github_linked is True:
                                    self._github_unlinked_generation.pop(scope, None)
                                if scope in self._github_missing:
                                    refused_at, check = self._github_missing[scope]
                                    link_changed = (lease.github_linked and generation is not None
                                                    and (refused_at is None or generation > refused_at))
                                    if not link_changed and lease.github_check <= check:
                                        raise relay_core_view.CoreViewError(
                                            GITHUB_LINK_MISSING_CODE,
                                            "The serving machine's owner hasn't connected GitHub.", step="snapshot")
                                    if link_changed:
                                        self._github_missing.pop(scope)
                                    else:
                                        # Consume the owner's check before the call. A timeout or transport failure
                                        # leaves the known refusal in place until another check or a linked revision.
                                        self._github_missing[scope] = (refused_at, lease.github_check)
                                try:
                                    issued = await asyncio.wait_for(_issuer(resident.project_ref, repository),
                                                                    timeout=CALL_TIMEOUT_SECONDS)
                                except Exception as exc:  # noqa: BLE001 - record the refusal without the token
                                    if getattr(exc, "code", "") == GITHUB_LINK_MISSING_CODE:
                                        self._github_missing[scope] = (generation, lease.github_check)
                                    if scope in self._github_missing:
                                        raise relay_core_view.CoreViewError(
                                            GITHUB_LINK_MISSING_CODE,
                                            "The serving machine's owner hasn't connected GitHub.", step="snapshot") from exc
                                    raise relay_core_view.CoreViewError(
                                        "core_view_github_key_refused",
                                        "Connection Hub gave this machine's resident no GitHub key for "
                                        f"{repository}: {getattr(exc, 'code', '') or type(exc).__name__}.",
                                        step="snapshot") from exc
                                self._github_missing.pop(scope, None)
                                emails[repository] = str(getattr(issued, "commit_email", "") or "")
                                return str(getattr(issued, "token", "") or "")

                        return token

                    async def call(action: str, payload: Mapping[str, Any]) -> Any:
                        if kept is not None:
                            return await kept.action(object_ref=resident.project_ref, action=action,
                                                     payload=dict(payload))
                        return await self._direct(host, channel, action, resident.project_ref, dict(payload))

                    server = ResidentServer(
                        project_ref=resident.project_ref, host_id=resident.slot_host or str(host.host_id), call=call,
                        token_for=token_for,
                        identity_for=lambda repository: (resident_name, emails.get(repository, "")),
                        state_root=state_root, relay_label=channel.worker_name,
                        allowed_roots=() if resident.slot_host else tuple(getattr(host, "allowed_roots", ()) or ()))
                    self.servers[resident.project_ref] = server
                    client.set_event_hook(server.hook_key,
                                          lambda event: self.on_input(host, channel, server, event))
                    try:
                        await server.run()
                    finally:
                        with contextlib.suppress(Exception):
                            client.set_event_hook(server.hook_key, None)
            except asyncio.CancelledError:
                if server is not None:
                    await server.close()
                if kept is not None:
                    await kept.aclose()
                raise
            except Exception as exc:  # noqa: BLE001 - the Card session failed: logged by code, retried
                ended = exc.code if isinstance(exc, ResidentCardEnded) else resident_card_ended(exc)
                if ended:
                    if server is not None:
                        await server.close()
                    if kept is not None:
                        await kept.aclose()
                    if ended in RESIDENT_CARD_ENDED_CODES:
                        await self._card_ended(host, resident, ended, channel.worker_name)
                        return
                    # A refused refresh: the Card may be live. Keep the row and the profile; wait for a reconnect.
                    self.servers.pop(resident.project_ref, None)
                    self._reconnect[(resident.project_ref, resident.profile)] = (
                        _written_at(residents_path(config_path)) if config_path is not None else 0)
                    if not isinstance(exc, ResidentCardEnded):
                        LOGGER.warning("Problem Board resident outcome=stopped code=%s step=connect project=%s "
                                       "relay=%s reason=%s", RESIDENT_CARD_RECONNECT_LOG_CODE, resident.project_ref,
                                       channel.worker_name, ended)
                    return
                LOGGER.warning("Problem Board resident outcome=failed code=%s step=connect project=%s relay=%s",
                               getattr(exc, "code", "") or type(exc).__name__, resident.project_ref,
                               channel.worker_name)
            if server is not None:
                await server.close()
            if kept is not None:
                await kept.aclose()
            await self._sleep(RETRY_SECONDS + random.uniform(0.0, 5.0))

    async def aclose(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task


__all__ = [
    "RESIDENT_CARD_ENDED_CODES", "ResidentCardEnded", "ResidentChannel", "ResidentRunner", "resident_card_ended",
    "resident_channel",
    "INPUT_HOOK_PREFIX", "REGISTER_ACTION", "RESIDENT_SCOPE", "ResidentClones", "ResidentConfig", "ResidentInput",
    "ResidentLease", "ResidentServer", "results_home", "load_residents", "parse_input", "prune_pins", "remove_resident",
    "resident_client_metadata", "resident_client_name", "resident_profile_name", "residents_path", "set_resident",
]
