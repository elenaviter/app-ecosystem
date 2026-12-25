"""Copy one caller state root's credentials into the macOS security-tool store, then select that store.

The step that moves a macOS machine from the Python caller to the Go caller without a Keychain dialog. The Keychain
lets an item's creator read it without asking; the Python caller created every item through ``keyring``, so a Go
binary reading them would raise a dialog per item. This copy runs from the Python caller's own interpreter (the
creator, so its reads are silent), writes each value as a NEW item through ``/usr/bin/security`` under the
selection's namespaced service name (``SECURITY_TOOL_SERVICE_SUFFIX``), reads it back through the same tool and
compares, and only when every item read back equal writes ``native-store.json``. From then on both callers use the
copied items; the originals are left exactly as they were, so removing the file is the rollback.

It never changes an item's access list, never deletes or rewrites an original, and never prints or returns a value:
the report holds service names, credential refs, the owning profile or session, outcomes, and for each value found
its size in bytes and how many store items its copy takes. The security tool reads one line of at most 4096 bytes;
a value that doesn't fit one line (an OAuth profile's token set, about 5400 bytes) is written as the native store's
chunked manifest and its chunks, so the dry run's item count says what the copy will write.

Run it with the relay stopped. Each OAuth profile credential is copied under the credential lock a refresh takes, so
no refresh rotates a token in the middle of its copy; a refresh by a relay still running after the copy would leave
the copy stale.

Every native call has a deadline (``CALL_TIMEOUT_SECONDS``). The first one that passes stops the copy: a call that
does not return is waiting for a dialog, and the next would wait for another. The security tool is run with that
timeout itself, and ``subprocess.run`` kills a child that passes it; the copy's own guard waits a few seconds longer
(``DEADLINE_MARGIN_SECONDS``), so the tool's kill comes first and no ``security`` process outlives the run. The guard
is what bounds a read through ``keyring``, which has no timeout of its own. A write whose guard passed may still land
after its item's lock is released: harmless with the relay stopped, since nothing rotates the original meanwhile, and a
rerun overwrites the copy.

A state root with no credentials at all selects the security-tool store at once: there is nothing to copy, and the
caller's next admissions are written there.
"""

from __future__ import annotations

import hmac
import json
import os
import platform
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app_foundation.secrets import MacOSSecurityToolBackend, NativeSecretError, NativeSecretValueStore
from filelock import FileLock, Timeout

from connection_hub.caller.authorization.profile_session import credential_lock_path, default_credential_lock_dir
from connection_hub.caller.authorization.session import (
    OAUTH_PROFILE_KEYRING_SERVICE,
    OAUTH_SESSION_KEYRING_SERVICE,
    OAuthSessionStore,
)
from connection_hub.caller.credentials import KEYRING_SERVICE
from connection_hub.caller.errors import CredentialError
from connection_hub.caller.native_store import (
    MACOS_SECURITY_TOOL_BACKEND,
    NATIVE_STORE_FILE,
    NATIVE_STORE_FORMAT,
    SECURITY_TOOL_SERVICE_SUFFIX,
    read_native_store_selection,
)
from connection_hub.caller.paths import StatePaths
from connection_hub.caller.state import ProfileStore

CALL_TIMEOUT_SECONDS = 20.0
DEADLINE_MARGIN_SECONDS = 5.0   # the copy's guard waits this much past the tool's own timeout
LOCK_TIMEOUT_SECONDS = 10.0
REPORT_SCHEMA = "connection_hub.native_store_copy.v1"


@dataclass(frozen=True, slots=True)
class CopyTarget:
    """One credential: the base service it lives under, its account, and what owns it."""

    service: str
    credential_ref: str
    owner: str          # "profile:<name>" or "session:<id>"
    locked: bool        # an OAuth profile credential: copied under its credential lock


@dataclass(slots=True)
class CopyItem:
    target: CopyTarget
    outcome: str = "pending"   # present | missing | copied | mismatch | failed
    code: str = ""
    value_bytes: int = 0       # sizes only, never the value
    store_items: int = 0       # the items its copy takes: 1, or its chunks and their manifest

    def to_dict(self) -> dict[str, Any]:
        row = {
            "service": self.target.service,
            "credential_ref": self.target.credential_ref,
            "owner": self.target.owner,
            "outcome": self.outcome,
        }
        if self.code:
            row["code"] = self.code
        if self.store_items:
            row["value_bytes"] = self.value_bytes
            row["store_items"] = self.store_items
        return row


@dataclass(slots=True)
class CopyReport:
    state_root: str
    apply: bool
    already_selected: bool = False
    selection_written: bool = False
    stopped: str = ""
    items: list[CopyItem] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.items:
            counts[item.outcome] = counts.get(item.outcome, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": REPORT_SCHEMA,
            "state_root": self.state_root,
            "apply": self.apply,
            "already_selected": self.already_selected,
            "selection_written": self.selection_written,
            "stopped": self.stopped,
            "counts": self.counts(),
            "items": [item.to_dict() for item in self.items],
        }


class _CallTimedOut(Exception):
    pass


def _with_deadline(call: Callable[[], Any], seconds: float) -> Any:
    """Run one native call with a deadline. A call past it is left behind in a daemon thread, never waited for."""

    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = call()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller's thread
            box["error"] = exc

    worker = threading.Thread(target=run, name="native-store-copy", daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise _CallTimedOut()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def copy_targets(paths: StatePaths) -> list[CopyTarget]:
    """Every credential the state root's records name, in a stable order."""

    targets: list[CopyTarget] = []
    for profile in ProfileStore(paths.profiles).list():
        if profile.auth_type == "oauth":
            targets.append(CopyTarget(OAUTH_PROFILE_KEYRING_SERVICE, profile.credential_ref,
                                      f"profile:{profile.name}", locked=True))
        else:
            targets.append(CopyTarget(KEYRING_SERVICE, profile.credential_ref, f"profile:{profile.name}",
                                      locked=False))
    if paths.oauth_sessions.exists():
        for session in OAuthSessionStore(paths.oauth_sessions).list():
            targets.append(CopyTarget(OAUTH_SESSION_KEYRING_SERVICE, session.credential_ref,
                                      f"session:{session.session_id}", locked=False))
    return targets


def _write_selection(root: Path) -> None:
    document = json.dumps({"format": NATIVE_STORE_FORMAT, "backend": MACOS_SECURITY_TOOL_BACKEND}) + "\n"
    handle, temporary = tempfile.mkstemp(prefix=".native-store.", dir=root)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(document)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, root / NATIVE_STORE_FILE)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def copy_to_security_tool(
    paths: StatePaths,
    *,
    apply: bool = False,
    source_backend: Any = None,
    target_backend: Any = None,
    platform_name: str | None = None,
    credential_lock_dir: Path | None = None,
    call_timeout: float = CALL_TIMEOUT_SECONDS,
    enforce_native_backend: bool = True,
) -> CopyReport:
    """Without ``apply``: read each original and say which are present. With it: copy, read back, select.

    Raises CredentialError when the platform has no security tool or the state root's selection is unusable.
    """

    platform_name = platform_name or platform.system()
    if platform_name != "Darwin":
        raise CredentialError(
            "native_store_copy_unsupported",
            "The security-tool store exists only on macOS; nothing to copy on this machine.",
        )
    report = CopyReport(state_root=str(paths.root), apply=apply)
    selection = read_native_store_selection(paths.root, platform_name=platform_name)
    targets = copy_targets(paths)
    report.items = [CopyItem(target) for target in targets]
    target_tool = target_backend or MacOSSecurityToolBackend(timeout_seconds=call_timeout)
    # the margin only lets the security tool's own kill come first; a backend given by the caller has no child to kill
    guard = call_timeout + (DEADLINE_MARGIN_SECONDS if target_backend is None else 0.0)
    if not selection.is_default:
        # Already selected: only confirm each copy is there. Nothing is written.
        report.already_selected = True
        for item in report.items:
            store = NativeSecretValueStore(service=selection.service(item.target.service), backend=target_tool,
                                           platform_name=platform_name, enforce_native_backend=enforce_native_backend)
            if not _step(report, item, lambda store=store, item=item: store.get(item.target.credential_ref),
                         guard, present_outcome="copied"):
                break
        return report

    lock_dir = credential_lock_dir or default_credential_lock_dir()
    for item in report.items:
        source = NativeSecretValueStore(service=item.target.service, backend=source_backend,
                                        platform_name=platform_name, enforce_native_backend=enforce_native_backend)
        target = NativeSecretValueStore(service=item.target.service + SECURITY_TOOL_SERVICE_SUFFIX,
                                        backend=target_tool, platform_name=platform_name,
                                        enforce_native_backend=enforce_native_backend)
        lock = None
        if item.target.locked:
            lock_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            lock = FileLock(str(credential_lock_path(lock_dir, item.target.credential_ref)),
                            timeout=LOCK_TIMEOUT_SECONDS, mode=0o600)
        try:
            if lock is not None:
                lock.acquire()
        except Timeout:
            item.outcome, item.code = "failed", "native_store_copy_lock_timeout"
            continue
        try:
            if not _copy_one(report, item, source, target, apply=apply, call_timeout=guard):
                break
        finally:
            if lock is not None:
                lock.release()

    if apply and not report.stopped and all(item.outcome in {"copied", "missing"} for item in report.items):
        _write_selection(paths.root)
        report.selection_written = True
    return report


def _step(report: CopyReport, item: CopyItem, call: Callable[[], Any], call_timeout: float, *,
          present_outcome: str) -> bool:
    """One read; sets the item's outcome. False when the copy must stop."""

    try:
        value = _with_deadline(call, call_timeout)
    except _CallTimedOut:
        item.outcome, item.code = "failed", "native_store_copy_call_timeout"
        report.stopped = "native_store_copy_call_timeout"
        return False
    except NativeSecretError as exc:
        item.outcome, item.code = "failed", exc.code
        return True
    item.outcome = present_outcome if value is not None else "missing"
    return True


def _copy_one(report: CopyReport, item: CopyItem, source: NativeSecretValueStore, target: NativeSecretValueStore,
              *, apply: bool, call_timeout: float) -> bool:
    """Read the original; with ``apply``, write the copy and read it back. False when the copy must stop."""

    ref = item.target.credential_ref
    try:
        value = _with_deadline(lambda: source.get(ref), call_timeout)
        if value is None:
            item.outcome = "missing"
            return True
        item.value_bytes = len(value.encode("utf-8"))
        item.store_items = target.items_for(ref, value)
        if not apply:
            item.outcome = "present"
            return True
        _with_deadline(lambda: target.replace(ref, value), call_timeout)
        back = _with_deadline(lambda: target.get(ref), call_timeout)
        same = back is not None and hmac.compare_digest(back.encode("utf-8"), value.encode("utf-8"))
    except _CallTimedOut:
        item.outcome, item.code = "failed", "native_store_copy_call_timeout"
        report.stopped = "native_store_copy_call_timeout"
        return False
    except NativeSecretError as exc:
        item.outcome, item.code = "failed", exc.code
        return True
    finally:
        value = back = None  # noqa: F841 - no value outlives its item
    if not same:
        item.outcome, item.code = "mismatch", "native_store_copy_read_back_differs"
        return True
    item.outcome = "copied"
    return True


__all__ = [
    "CALL_TIMEOUT_SECONDS",
    "CopyItem",
    "CopyReport",
    "CopyTarget",
    "copy_targets",
    "copy_to_security_tool",
]
