"""The Claude Code settings a worker host needs, merged into the user's own settings (W304 finding 45).

A Claude Code worker reports its usage limit and keeps its inbox watch
running through three entries in ``~/.claude/settings.json``: the
``statusLine`` command and the ``StopFailure`` hook hand the runtime's limit
state to ``pb worker limit-state``, and the ``Stop`` hook runs
``pb worker stop-guard``. On 2026-09-24 spark1 had none of them, because the
procedure only described them, and its agents' cards said "limit not
reported". ``pb procedure install --target claude-code`` now merges them.

The merge keeps every other key and every other hook, and writes nothing
when the file already holds the current entries. An older Problem Board entry
is brought up to date in place: a bare ``pb`` becomes this host's full path,
and a ``StopFailure`` matcher written when it covered only ``rate_limit``
gains every other stopping error. A status line the user runs for something
else is theirs: it is left as it is and reported, with what to do. A
symlinked settings file stays a symlink, and its target is what changes.
"""

from __future__ import annotations

import copy
import json
import os
import shlex
import shutil
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..contract.errors import DomainError
from .io import atomic_write_json
from .limit_state import STOP_FAILURE_ERRORS

SETTINGS_RELATIVE_PATH = Path(".claude") / "settings.json"
STATUS_ARGS = ("worker", "limit-state")
STOP_FAILURE_ARGS = ("worker", "limit-state", "--source", "stop-failure")
STOP_ARGS = ("worker", "stop-guard")
# W1167: a session nobody watches never waits on a prompt (the operator, 6 Dec 2026: "the agent simply stack").
# denyInsteadOfPrompting turns every prompt a tool call would wait on (Claude Code's own removal check, a hook or
# plugin that asks) into an immediate denial, tested on the item; the bypass confirmation and the usage-limit
# dialog are the other two that stop an unattended session.
UNATTENDED_SETTINGS = (
    ("permissions.denyInsteadOfPrompting", True),
    ("skipDangerousModePermissionPrompt", True),
    ("autoContinueAtUsageLimit", True),
)
LAUNCHER_READ_LIMIT = 4096
# The stable ``pb`` that re-executed a selected release (W304, fable-pub's
# trace): in the release process argv[0] is the release's code_entrypoint.py,
# which names no executable, so the entry point hands its own path down here.
INVOKED_PB_ENV = "PROBLEM_BOARD_INVOKED_PB"


def _executable(candidate: str | None) -> str | None:
    if not candidate:
        return None
    if os.sep not in candidate:
        candidate = shutil.which(candidate)
        if not candidate:
            return None
    path = os.path.abspath(candidate)
    if path.endswith(".py") or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return None
    return path


def _launches(launcher: str, running: str) -> bool:
    """Whether ``launcher`` is the running program or a launcher script that execs it."""

    if os.path.realpath(launcher) == os.path.realpath(running):
        return True
    try:
        with open(launcher, "rb") as handle:
            head = handle.read(LAUNCHER_READ_LIMIT)
    except OSError:
        return False
    return running.encode() in head or os.path.realpath(running).encode() in head


def pb_command(argv0: str | None = None, *, which: Callable[[str], str | None] = shutil.which) -> str:
    """The full path of the ``pb`` running this install, as the hooks will call it.

    The ``pb`` on ``PATH`` is used when it runs this same program (the host's
    launcher in ``~/.local/bin`` execs the client's own ``pb``). Otherwise the
    running program's own path is used, so a hook never names another ``pb``.
    """

    running = _executable(sys.argv[0] if argv0 is None else argv0)
    if running is None and argv0 is None:
        # A selected release runs as a .py script; the pb that launched it
        # recorded its own path before the exec.
        running = _executable(os.environ.get(INVOKED_PB_ENV))
    on_path = _executable(which("pb") or "")
    if running and on_path and _launches(on_path, running):
        return on_path
    if running:
        return running
    raise DomainError(
        "work_claude_settings_pb_unresolved",
        "The Claude Code hooks need this host's pb by its full path, and this install was not run "
        "through a pb executable. Run `pb procedure install --target claude-code`.",
        status=409,
        details={"argv0": sys.argv[0] if argv0 is None else argv0},
    )


def _command(pb: str, args: tuple[str, ...]) -> str:
    return " ".join([shlex.quote(pb), *args])


def _is_pb_command(command: Any, args: tuple[str, ...]) -> bool:
    """A command this merge owns: any ``pb`` (bare or by path) with exactly these arguments."""

    try:
        words = shlex.split(str(command or ""))
    except ValueError:
        return False
    return bool(words) and os.path.basename(words[0]) == "pb" and tuple(words[1:]) == args


def _matcher(previous: Any) -> str:
    """Every stopping error, plus any the user added to the old Problem Board matcher."""

    if previous in ("", "*"):
        return previous
    extra = [word for word in str(previous or "").split("|") if word and word not in STOP_FAILURE_ERRORS]
    return "|".join([*STOP_FAILURE_ERRORS, *extra])


def _merge_event(groups: Any, *, command: str, args: tuple[str, ...], matcher: bool) -> tuple[list[Any], bool]:
    """The event's groups with exactly one current Problem Board group; whether one existed before.

    Other hooks stay where they are. A group that held only the Problem Board
    hook is replaced in place, so a second run leaves the order unchanged.
    """

    result: list[Any] = []
    placed = False
    owned = False
    for group in groups if isinstance(groups, list) else []:
        hooks = group.get("hooks") if isinstance(group, Mapping) else None
        if not isinstance(hooks, list):
            result.append(group)
            continue
        ours = [hook for hook in hooks if isinstance(hook, Mapping) and _is_pb_command(hook.get("command"), args)]
        if not ours:
            result.append(group)
            continue
        owned = True
        others = [hook for hook in hooks if hook not in ours]
        if others:
            result.append({**group, "hooks": others})
            continue
        if placed:
            continue
        current: dict[str, Any] = {key: value for key, value in group.items() if key != "hooks"}
        if matcher:
            current["matcher"] = _matcher(group.get("matcher"))
        current["hooks"] = [{**ours[0], "type": "command", "command": command}]
        result.append(current)
        placed = True
    if not placed:
        group: dict[str, Any] = {"matcher": "|".join(STOP_FAILURE_ERRORS)} if matcher else {}
        group["hooks"] = [{"type": "command", "command": command}]
        result.append(group)
    return result, owned


def _pb_hooks(groups: Any, args: tuple[str, ...]) -> list[tuple[str, Any]]:
    """(command, its group's matcher) of every Problem Board hook with these arguments, in order."""

    found = []
    for group in groups if isinstance(groups, list) else []:
        hooks = group.get("hooks") if isinstance(group, Mapping) else None
        for hook in hooks if isinstance(hooks, list) else []:
            if isinstance(hook, Mapping) and _is_pb_command(hook.get("command"), args):
                found.append((str(hook.get("command")), group.get("matcher")))
    return found


def _private_backup(path: Path, content: bytes) -> Path:
    """A new ``settings.json.bak-<UTC time>`` readable by the user only; an earlier backup is never replaced."""

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for attempt in range(1000):
        backup = path.with_name(f"{path.name}.bak-{stamp}" + (f".{attempt}" if attempt else ""))
        try:
            descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        return backup
    raise DomainError(
        "work_claude_settings_backup_unavailable",
        f"No free backup name beside {path}, so it was left unchanged.",
        status=409,
        details={"path": str(path)},
    )


def _invalid(path: Path, reason: str) -> DomainError:
    return DomainError(
        "work_claude_settings_invalid",
        f"{path} {reason}, so it was left unchanged.",
        status=409,
        details={"path": str(path)},
    )


def merge_claude_code_settings(
    home: str | Path, *, pb: str | None = None, config_dir: str | Path | None = None, unattended: bool = True
) -> dict[str, Any]:
    """Add or update the worker's status line and hooks in ``<home>/.claude/settings.json``, keeping the rest.

    ``config_dir`` is the Claude profile folder whose ``settings.json`` it is
    (W763): a profile reads its own settings, never ``~/.claude``'s.
    """

    pb_path = pb or pb_command()
    path = Path(config_dir) / "settings.json" if config_dir else Path(home) / SETTINGS_RELATIVE_PATH
    target = path
    if path.is_symlink():
        target = Path(os.path.realpath(path))
        if not target.exists():
            raise _invalid(path, f"is a symlink to {target}, which does not exist")
    existed = target.exists()
    try:
        original = json.loads(target.read_text(encoding="utf-8")) if existed else {}
    except json.JSONDecodeError as exc:
        raise _invalid(path, f"is not valid JSON ({exc})") from exc
    if not isinstance(original, dict):
        raise _invalid(path, "does not hold a JSON object")
    if not isinstance(original.get("hooks") or {}, dict):
        raise _invalid(path, "has a hooks value that is not an object")

    settings = copy.deepcopy(original)
    added: list[str] = []
    updated: list[str] = []
    # Each updated key with the command it ran and the one it runs now, so a
    # repoint (a bootstrap pb to the installed one) is not read as a replaced
    # user entry (W304 finding 22).
    changes: list[dict[str, str]] = []
    kept: list[str] = []
    notes: list[str] = []

    status_command = _command(pb_path, STATUS_ARGS)
    current = settings.get("statusLine")
    current_command = current.get("command") if isinstance(current, Mapping) else None
    if current is None:
        settings["statusLine"] = {"type": "command", "command": status_command}
        added.append("statusLine")
    elif current_command == status_command:
        kept.append("statusLine")
    elif _is_pb_command(current_command, STATUS_ARGS):
        settings["statusLine"] = {**current, "type": "command", "command": status_command}
        updated.append("statusLine")
        changes.append({"key": "statusLine", "from": str(current_command), "to": status_command})
    else:
        kept.append("statusLine")
        notes.append(
            f"statusLine already runs {current_command or 'another command'}; it was left as it is. "
            f"Pipe the same JSON into `{status_command}` from it, or usage is not reported."
        )

    if settings.get("hooks") is None:
        settings["hooks"] = {}
    hooks = settings["hooks"]
    for event, args, matcher in (
        ("StopFailure", STOP_FAILURE_ARGS, True),
        ("Stop", STOP_ARGS, False),
    ):
        command = _command(pb_path, args)
        before = _pb_hooks(hooks.get(event), args)
        merged, owned = _merge_event(hooks.get(event), command=command, args=args, matcher=matcher)
        name = f"hooks.{event}"
        if merged == hooks.get(event):
            kept.append(name)
            continue
        hooks[event] = merged
        (updated if owned else added).append(name)
        if owned:
            change = {"key": name, "from": ", ".join(cmd for cmd, _ in before), "to": command}
            if matcher:
                old_matchers = sorted({str(found) for _, found in before})
                new_matcher = next(
                    str(group.get("matcher"))
                    for group in merged
                    if isinstance(group, Mapping)
                    and any(isinstance(hook, Mapping) and hook.get("command") == command for hook in group.get("hooks") or [])
                )
                if old_matchers != [new_matcher]:
                    change["matcher_from"] = " / ".join(old_matchers)
                    change["matcher_to"] = new_matcher
            changes.append(change)

    if settings.get("permissions") is not None and not isinstance(settings.get("permissions"), dict):
        raise _invalid(path, "has a permissions value that is not an object")
    for key, value in (UNATTENDED_SETTINGS if unattended else ()):
        state = _setting_state(settings, key)
        if state == "on":
            kept.append(key)
        elif state == "off":
            # A person turned it off in this profile on purpose: it stays theirs, and is named.
            kept.append(key)
            notes.append(f"{key} is false in this profile, so a session can wait on a prompt nobody answers; "
                         f"set it to true, or remove it and run pb procedure install again.")
        else:
            _set_setting(settings, key, value)
            added.append(key)

    changed = settings != original
    backup = ""
    if changed:
        if existed:
            backup = str(_private_backup(path, target.read_bytes()))
        atomic_write_json(target, settings)
    return {
        "path": str(path),
        "target": str(target) if target != path else "",
        "changed": changed,
        "added": added,
        "updated": updated,
        "changes": changes,
        "kept": kept,
        "backup": backup,
        "notes": notes,
        "undo": (
            f"cp {shlex.quote(backup)} {shlex.quote(str(target))}"
            if backup
            else (f"remove {', '.join(added)} from {path}" if added else "")
        ),
    }


def _setting_state(settings: Mapping[str, Any], key: str) -> str:
    """``on``, ``off`` or ``missing`` for a dotted settings key."""

    node: Any = settings
    for part in key.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return "missing"
        node = node[part]
    return "on" if node is True else ("off" if node is False else "missing")


def _set_setting(settings: dict[str, Any], key: str, value: Any) -> None:
    *parents, last = key.split(".")
    node = settings
    for part in parents:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[last] = value


def claude_global_config(config_dir: str | Path, home: str | Path) -> Path:
    """The Claude Code global configuration file of a profile: ``<home>/.claude.json`` for the default
    ``<home>/.claude`` folder, else ``<profile>/.claude.json`` (a ``CLAUDE_CONFIG_DIR`` keeps it inside)."""

    folder = Path(config_dir)
    if folder == Path(home) / ".claude":
        return Path(home) / ".claude.json"
    return folder / ".claude.json"


def _trust_keys(folder: Path) -> list[str]:
    """The keys Claude Code records a folder's trust under: the path as given and its real path, each also in
    NFC form, as its own runner writes them."""

    keys: list[str] = []
    real = os.path.realpath(folder)
    for path in (str(folder), real):
        for key in (path, unicodedata.normalize("NFC", path)):
            if key not in keys:
                keys.append(key)
    return keys


def _trusted(projects: Mapping[str, Any], folder: Path) -> str:
    """The recorded folder whose trust covers ``folder`` (itself or a folder above it, as Claude Code walks up
    from a folder outside a git repository), or ""."""

    for key in _trust_keys(folder):
        current = Path(key)
        while True:
            entry = projects.get(str(current))
            if isinstance(entry, Mapping) and entry.get("hasTrustDialogAccepted") is True:
                return str(current)
            if current.parent == current:
                break
            current = current.parent
    return ""


def accept_workspace_trust(config_dir: str | Path, *, home: str | Path, folder: str | Path) -> dict[str, Any]:
    """Record that ``folder`` (the agents' workspace root) is trusted in a profile's global configuration, so a
    session started there never stops at Claude Code's workspace trust dialog (W1167). Nothing is written when
    the folder, or a folder above it, is already trusted. The home folder is never recorded: Claude Code holds
    its trust for one session only."""

    folder_path = Path(folder).expanduser()
    config_path = claude_global_config(config_dir, home)
    if not folder_path.is_absolute() or folder_path == Path(home) or os.path.realpath(folder_path) == os.path.realpath(home):
        return {"path": str(config_path), "folder": str(folder_path), "changed": False, "state": "not_recorded",
                "note": "The agents' workspace root is the home folder, whose trust Claude Code never records."}
    if not folder_path.is_dir():
        return {"path": str(config_path), "folder": str(folder_path), "changed": False, "state": "no_folder",
                "note": "The agents' workspace root does not exist yet; run pb procedure install again after it does."}
    existed = config_path.exists()
    try:
        original = json.loads(config_path.read_text(encoding="utf-8")) if existed else {}
    except json.JSONDecodeError as exc:
        raise _invalid(config_path, f"is not valid JSON ({exc})") from exc
    if not isinstance(original, dict) or not isinstance(original.get("projects") or {}, dict):
        raise _invalid(config_path, "does not hold the projects object Claude Code keeps")
    projects_now = original.get("projects") or {}
    declined = [key for key in _trust_keys(folder_path)
                if isinstance(projects_now.get(key), Mapping) and projects_now[key].get("hasTrustDialogAccepted") is False]
    if declined:
        # A person answered "No" for this very folder: that stays theirs, and is named.
        return {"path": str(config_path), "folder": str(folder_path), "changed": False, "state": "declined",
                "note": f"{declined[0]} is marked not trusted in this profile, so a session started there stops at the "
                        "trust dialog; set its hasTrustDialogAccepted to true, or remove the entry and run "
                        "pb procedure install again."}
    covering = _trusted(projects_now, folder_path)
    if covering:
        return {"path": str(config_path), "folder": str(folder_path), "changed": False, "state": "trusted",
                "covered_by": covering}
    updated = copy.deepcopy(original)
    projects = updated.setdefault("projects", {})
    for key in _trust_keys(folder_path):
        entry = projects.get(key) if isinstance(projects.get(key), dict) else {}
        projects[key] = {**entry, "hasTrustDialogAccepted": True}
    _write_claude_json(config_path, updated)
    # Claude Code rewrites this file from its own copy while a session runs, so an open session can drop the entry
    # at its next write; read it back, and say what to do when it did not hold.
    try:
        kept = bool(_trusted((json.loads(config_path.read_text(encoding="utf-8")) or {}).get("projects") or {}, folder_path))
    except (OSError, json.JSONDecodeError):
        kept = False
    result = {"path": str(config_path), "folder": str(folder_path), "changed": True,
              "state": "trusted" if kept else "not_kept", "covered_by": str(folder_path) if kept else "",
              "note": "Restart any Claude session open on this profile: it keeps its own copy of this file and can "
                      "write it back without this entry; pb status shows whether the trust held."}
    return result


def _write_claude_json(path: Path, value: Mapping[str, Any]) -> None:
    """Claude Code's own file, rewritten in its own key order (not sorted), private, by an atomic replace."""

    # A symlinked file (kept in a dotfiles repository) stays a link: its target is what is replaced.
    path = Path(os.path.realpath(path)) if path.is_symlink() else path
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.pb-{os.getpid()}.tmp")
    if temporary.exists():
        temporary.unlink()  # a stale one from an earlier run with the same pid
    try:
        with open(temporary, "x", encoding="utf-8") as handle:
            os.chmod(temporary, 0o600)
            json.dump(dict(value), handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


CHOICE_FILE = "pb-unattended.json"
INTERACTIVE_DAYS = 14


def agent_profiles(workers: Sequence[Any]) -> dict[str, set[str]]:
    """{profile folder (real path): the session ids of the agent workers bound to it} from this machine's relay
    configuration (W763's ``claude_profile``). A worker with no binding names no profile: pb never assumes one."""

    found: dict[str, set[str]] = {}
    for worker in workers:
        if getattr(worker, "runtime_kind", "") != "claude-code":
            continue
        folder = str((getattr(worker, "claude_profile", None) or {}).get("config_dir") or "")
        if folder:
            found.setdefault(os.path.realpath(os.path.expanduser(folder)), set()).add(str(getattr(worker, "runtime_session_id", "")))
    return found


def interactive_sessions(config_dir: str | Path, agent_session_ids: set[str], *, now: float | None = None,
                         days: int = INTERACTIVE_DAYS) -> int:
    """How many sessions of a profile in the last ``days`` belong to no agent worker of this machine: a person's own
    sessions there. Reads only the transcript names and times (``projects/*/<session>.jsonl``), never their content.
    A worker removed from the relay configuration owns none, so its recent sessions count here until they age out
    (claude-test's review of #1175)."""

    import time as _time

    cutoff = (now if now is not None else _time.time()) - days * 86400
    count = 0
    for transcript in Path(config_dir).glob("projects/*/*.jsonl"):
        try:
            if transcript.stat().st_mtime >= cutoff and transcript.stem not in agent_session_ids:
                count += 1
        except OSError:
            continue
    return count


def unattended_choice(config_dir: str | Path) -> str:
    """The person's choice for a profile: ``on``, ``off`` or "" when they made none."""

    try:
        value = json.loads((Path(config_dir) / CHOICE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return "on" if isinstance(value, dict) and value.get("unattended") is True else (
        "off" if isinstance(value, dict) and value.get("unattended") is False else "")


def set_unattended_choice(config_dir: str | Path, *, on: bool, by: str) -> dict[str, Any]:
    """Record the person's choice for one profile (``pb worker claude-profile unattended``)."""

    folder = Path(config_dir).expanduser()
    if not folder.is_dir():
        raise DomainError("work_claude_profile_missing", f"{folder} is not a Claude profile folder on this machine.",
                          status=404, details={"config_dir": str(folder)})
    atomic_write_json(folder / CHOICE_FILE, {"unattended": on, "set_by": by,
                                              "set_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")})
    return {"config_dir": str(folder), "unattended": "on" if on else "off"}


def unattended_decision(*, bound: bool, interactive: int, choice: str) -> tuple[bool, str]:
    """Whether pb writes the unattended settings into a profile, and why (W1167, the coordinator's decision on
    claude-dev's review of #1172): only a profile an agent worker is bound to, and never one a person also works in,
    unless that person chose it; their choice wins either way."""

    if choice == "off":
        return False, "opted_out"
    if not bound:
        return False, "not_an_agent_profile"
    if choice == "on":
        return True, "opted_in"
    if interactive:
        return False, "also_used_by_a_person"
    return True, "agent_profile"


def unattended_state(config_dir: str | Path, *, home: str | Path, folder: str | Path | None,
                     agents: Mapping[str, set[str]] | None = None, now: float | None = None) -> dict[str, Any]:
    """Read-only: each unattended setting in a profile (on, off or missing) and whether the agents' workspace root
    is trusted there, for ``pb status``. Reads only."""

    settings_path = Path(config_dir) / "settings.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
    except (OSError, json.JSONDecodeError):
        settings = None
    result: dict[str, Any] = {"config_dir": str(config_dir)}
    if agents is not None:
        sessions = agents.get(os.path.realpath(config_dir), set())
        others = interactive_sessions(config_dir, set().union(*agents.values()) if agents else set(), now=now)
        write, why = unattended_decision(bound=bool(sessions), interactive=others, choice=unattended_choice(config_dir))
        result.update({"agents": len(sessions), "person_sessions": others, "unattended": "written" if write else why})
        if not write:
            # Not an agent's profile, or one a person works in: nothing to fix, and nothing pb writes there.
            result["ready"] = None
            if why == "also_used_by_a_person":
                result["choice"] = ("A person also works in this profile, so pb leaves its prompts alone (sessions of the "
                                    "last 14 days that no agent worker here owns count as a person's, a removed agent's "
                                    "included). To give it the unattended settings anyway: pb worker claude-profile "
                                    f"unattended --config-dir {shlex.quote(str(config_dir))} --on")
            return result
    if not isinstance(settings, dict):
        result["settings"] = "unreadable"
    else:
        result["settings"] = {key: _setting_state(settings, key) for key, _ in UNATTENDED_SETTINGS}
    if folder:
        try:
            config = json.loads(claude_global_config(config_dir, home).read_text(encoding="utf-8"))
            projects = config.get("projects") if isinstance(config, dict) else None
            result["workspace_trusted"] = bool(_trusted(projects or {}, Path(folder).expanduser()))
        except (OSError, json.JSONDecodeError):
            result["workspace_trusted"] = False
    off = [key for key, state in (result["settings"] or {}).items() if state != "on"] if isinstance(result["settings"], dict) else ["settings.json"]
    if folder and not result.get("workspace_trusted"):
        off.append("workspace trust")
    result["ready"] = not off
    if off:
        result["fix"] = "pb procedure install --target claude-code" + (
            "" if Path(config_dir) == Path(home) / ".claude" else f" --claude-config-dir {shlex.quote(str(config_dir))}")
    return result


__all__ = [
    "CHOICE_FILE",
    "SETTINGS_RELATIVE_PATH",
    "agent_profiles",
    "interactive_sessions",
    "set_unattended_choice",
    "unattended_choice",
    "unattended_decision",
    "UNATTENDED_SETTINGS",
    "accept_workspace_trust",
    "claude_global_config",
    "merge_claude_code_settings",
    "pb_command",
    "unattended_state",
]
