"""W1355: ``pb agents resume|stop`` on this machine, run by its running relay.

The operator, 10 Dec 2026 (W1355): "i wan tthe team coord to be able to start the team members on operator request."
Then: "then this command must be added". The board's half is the coordinator's ``project.agent.control``; this is the
machine's half, for whoever can run pb as the machine's user (the same authority as starting tmux by hand).

pb never starts or stops an agent itself. The relay's record of the sessions it started (``machine-agents.json``) has
no file lock: only the relay's ``Dispatcher`` serializes it. So pb writes one request file into the field, wakes the
relay on a local socket (``local_wake``: the file is durable, the socket only shortens the wait), and the relay runs
it through the same ``AgentRunner.resume`` or ``stop`` as the board's play button, one at a time with the board's
requests. The session it starts is recorded the same way, so the board shows Stop and Terminal for it.

Files, in ``<field>/machine-agent-local/``, each written whole through a temporary file and renamed:

- ``<id>.request.json`` (pb): ``{request_id, action, worker_name, requested_at}``. Never argv, a path or a flag.
- ``<id>.taken.json`` (the relay): the request renamed, inside the Dispatcher's lock, right before it runs. pb withdraws
  a request by removing ``<id>.request.json``; the rename and that removal can't both succeed, so a withdrawn request
  never runs, and a taken one is always answered.
- ``<id>.outcome.json`` (the relay): the runner's own answer, ``{request_id, state, code?, worker_name?}``.

pb removes the outcome once it has read it; a request older than ``STALE_SECONDS`` is dropped by the relay unrun.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..contract.errors import DomainError

logger = logging.getLogger(__name__)

FOLDER = "machine-agent-local"
GONE_FILE = "machine-agents-gone.json"
ACTIONS = ("resume", "stop")
WAIT_SECONDS = 20.0          # how long pb waits for the relay to take its request, then withdraws it
TAKEN_SECONDS = 60.0         # once taken, how long pb waits for the answer: a stop's 20 s and the start's 3 s watch, and more
STALE_SECONDS = 120.0        # a request the relay finds older than this was given up by its pb: dropped unrun
SERVER_PROBE_SECONDS = 30.0  # the relay's look without a wake
_ID = re.compile(r"al_[A-Za-z0-9_-]{16,64}\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,199}\Z")
_STAMP = "%Y-%m-%dT%H:%M:%SZ"

# The sentences pb prints for each refusal (the relay's own codes, and the three of this path).
SENTENCES = {
    "work_agent_already_running": "That agent is already running on this machine.",
    "work_agent_run_line_not_recorded": "This agent's start line wasn't recorded on this machine. Start it here by "
                                        "hand once.",
    "work_agent_not_running": "It isn't a session this machine's relay started, so it can't be stopped here.",
    "work_agent_not_recorded_here": "No agent by that name works from this machine.",
    "work_agent_local_relay_unreachable": "The relay on this machine isn't running. Start it with "
                                          "`pb relay-service start`.",
    "work_agent_local_unknown_agent": "No agent by that name works from this machine.",
    "work_agent_local_timed_out": "The relay didn't take the request in 20 s, so it was withdrawn and nothing ran; "
                                  "look at `pb agents`.",
    "work_agent_local_no_answer": "The relay took the request but didn't answer in time; look at `pb agents` for what "
                                  "happened.",
    "work_agent_local_request_invalid": "Use `pb agents resume <agent>`, `pb agents stop <agent>` or "
                                        "`pb agents resume --all-stopped-since <UTC time>`.",
}


def _refuse(code: str, message: str = "") -> DomainError:
    return DomainError(code, message or SENTENCES.get(code, code), status=409)


def folder(field_root: str | Path) -> Path:
    return Path(field_root) / FOLDER


def _write(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
                                         suffix=".tmp", delete=False)
    try:
        with handle:
            handle.write(json.dumps(dict(data), sort_keys=True))
        os.chmod(handle.name, 0o600)
        os.replace(handle.name, path)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(data) if isinstance(data, Mapping) else None


def parse_since(text: str) -> float:
    """A UTC time as ``2026-12-10T13:00:00Z`` (or without seconds, or a space for the T): epoch seconds."""

    value = str(text or "").strip().replace(" ", "T")
    for shape in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%MZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(value, shape).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    raise _refuse("work_agent_local_request_invalid",
                  "--all-stopped-since takes a UTC time such as 2026-12-10T13:00:00Z.")


# --- pb's side -------------------------------------------------------------------------------------------------------
def ask(field_root: str | Path, action: str, worker_name: str, *, wait: float = WAIT_SECONDS,
        taken_wait: float = TAKEN_SECONDS, notify: Callable[[str | Path], bool] | None = None,
        clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep, wall: Callable[[], float] = time.time) -> dict[str, Any]:
    """Ask this machine's relay to resume or stop one agent, and wait for its answer: the runner's payload
    (``state`` running, stopped or refused with ``code``). Raises the local path's own refusals."""

    from .local_wake import notify_machine_agents

    if action not in ACTIONS or not _NAME.match(str(worker_name or "")):
        raise _refuse("work_agent_local_request_invalid")
    request_id = "al_" + secrets.token_urlsafe(18)
    base = folder(field_root)
    request_path, outcome_path = base / f"{request_id}.request.json", base / f"{request_id}.outcome.json"
    _write(request_path, {"request_id": request_id, "action": action, "worker_name": worker_name,
                          "requested_at": datetime.fromtimestamp(wall(), timezone.utc).strftime(_STAMP)})
    if not (notify or notify_machine_agents)(field_root):
        # nobody listens on this field's socket: no relay runs here, so nothing would take the request
        request_path.unlink(missing_ok=True)
        raise _refuse("work_agent_local_relay_unreachable")
    deadline, taken = clock() + max(0.0, float(wait)), False
    while True:
        outcome = _read(outcome_path)
        if outcome is not None:
            outcome_path.unlink(missing_ok=True)
            return outcome
        if not taken and not request_path.exists():
            taken, deadline = True, clock() + max(0.0, float(taken_wait))   # the relay runs it now: wait for its answer
        if clock() >= deadline:
            if taken:
                raise _refuse("work_agent_local_no_answer")
            try:
                request_path.unlink()   # withdrawn before the relay took it: it never runs
            except FileNotFoundError:
                taken, deadline = True, clock() + max(0.0, float(taken_wait))   # taken just now: its answer follows
                continue
            raise _refuse("work_agent_local_timed_out")
        sleep(0.2)


def stopped_since(field_root: str | Path, worker_names: Sequence[str], since: float) -> list[str]:
    """The agents among ``worker_names`` this machine saw stop at or after ``since``: stopped by its relay (the
    record's ``stopped_at``), or found gone by its relay (``machine-agents-gone.json``, the first time its program was
    seen gone, kept across relay restarts; after a machine restart that is when the relay came back)."""

    root = Path(field_root)
    record = _read(root / "machine-agents.json") or {}
    gone = _read(root / GONE_FILE) or {}
    found = []
    for name in worker_names:
        stamps = [str((record.get(name) or {}).get("stopped_at") or ""), str(gone.get(name) or "")]
        for stamp in stamps:
            try:
                at = datetime.strptime(stamp, _STAMP).replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                continue
            if at >= since:
                found.append(name)
                break
    return found


# --- the relay's side ------------------------------------------------------------------------------------------------
_GONE_LOCK = threading.Lock()


def mark_gone(field_root: str | Path, worker_name: str, gone: bool, *, wall: Callable[[], float] = time.time) -> None:
    """The relay saw this agent's program gone (keep the first time) or running again (forget it)."""

    path = Path(field_root) / GONE_FILE
    with _GONE_LOCK:
        rows = _read(path) or {}
        if gone and not rows.get(worker_name):
            rows[worker_name] = datetime.fromtimestamp(wall(), timezone.utc).strftime(_STAMP)
        elif not gone and worker_name in rows:
            rows.pop(worker_name)
        else:
            return
        _write(path, rows)


def pending(field_root: str | Path, *, wall: Callable[[], float] = time.time) -> list[dict[str, Any]]:
    """The requests waiting in this field, oldest first. A malformed one is removed; a stale one is removed unrun."""

    base = folder(field_root)
    try:
        paths = sorted(base.glob("al_*.request.json"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return []
    for path in [*base.glob("al_*.outcome.json"), *base.glob("al_*.taken.json")]:   # left by a pb or relay that ended
        try:
            if wall() - path.stat().st_mtime > STALE_SECONDS:
                path.unlink(missing_ok=True)
        except OSError:
            continue
    found = []
    for path in paths:
        row = _read(path)
        request_id = path.name[: -len(".request.json")]
        valid = (row is not None and row.get("request_id") == request_id and _ID.match(request_id)
                 and row.get("action") in ACTIONS and _NAME.match(str(row.get("worker_name") or "")))
        try:
            age = wall() - path.stat().st_mtime
        except OSError:
            continue
        if not valid or age > STALE_SECONDS:
            path.unlink(missing_ok=True)
            logger.warning("Problem Board local agent request outcome=dropped code=%s",
                           "work_agent_local_request_invalid" if not valid else "work_agent_local_stale")
            continue
        found.append({"request_id": request_id, "action": row["action"], "worker_name": row["worker_name"]})
    return found


def take(field_root: str | Path, request_id: str) -> bool:
    """The relay takes a request right before it runs it: False when its pb has withdrawn it (nothing runs)."""

    base = folder(field_root)
    try:
        os.rename(base / f"{request_id}.request.json", base / f"{request_id}.taken.json")
    except FileNotFoundError:
        return False
    return True


def answer(field_root: str | Path, request_id: str, payload: Mapping[str, Any]) -> None:
    base = folder(field_root)
    _write(base / f"{request_id}.outcome.json", {**dict(payload), "request_id": request_id})
    (base / f"{request_id}.taken.json").unlink(missing_ok=True)


class LocalAgentServer:
    """Beside the relay's cycle: waits for pb's wake (or its own probe), and runs each waiting request through the
    relay's Dispatcher, one at a time with the board's. After a start it calls ``on_started``, so every channel turns
    now and the new session's ``board_start`` reaches the board in that turn, not at the next interval."""

    def __init__(self, load_host: Callable[[], Any], dispatcher: Callable[[Any], Any],
                 on_started: Callable[[], None]) -> None:
        self.load_host = load_host
        self.dispatcher = dispatcher
        self.on_started = on_started
        self.task: Any = None

    def ensure_started(self) -> None:
        import asyncio

        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._serve(), name="problem-board-local-agents")

    async def stop(self, field_root: str | Path | None = None) -> None:
        import asyncio

        from .local_wake import notify_machine_agents

        task, self.task = self.task, None
        if task is not None and not task.done():
            if field_root is not None:
                notify_machine_agents(field_root)   # release the listener's thread before the cancel
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def serve_once(self, host: Any) -> int:
        """Run every waiting request; the number run."""

        import asyncio

        ran = 0
        for request in await asyncio.to_thread(pending, host.field_root):
            raw = {"request_id": request["request_id"], "action": request["action"],
                   "worker_name": request["worker_name"]}
            request_id = request["request_id"]
            try:
                payload = await self.dispatcher(host).run_here(
                    host, raw, take=lambda request_id=request_id: take(host.field_root, request_id))
            except Exception as exc:  # noqa: BLE001 - pb hears the end, never the text
                payload = {"state": "refused", "code": "work_agent_run_failed"}
                logger.warning("Problem Board local agent request outcome=failed code=%s", type(exc).__name__)
            if payload is None:   # its pb withdrew it before its turn: nothing ran, nobody waits for an answer
                logger.info("Problem Board local agent request outcome=withdrawn agent=%s", request["worker_name"])
                continue
            await asyncio.to_thread(answer, host.field_root, request["request_id"], payload)
            logger.info("Problem Board machine agent outcome=%s code=%s action=%s agent=%s requested_by=local",
                        str(payload.get("state") or ""), str(payload.get("code") or "-"), request["action"],
                        request["worker_name"])
            ran += 1
            if payload.get("state") == "running":
                self.on_started()
        return ran

    async def _serve(self) -> None:
        import asyncio

        from .local_wake import MachineAgentsWakeListener, notify_machine_agents

        while True:
            try:
                host = await asyncio.to_thread(self.load_host)
                break
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a later probe reloads the config
                await asyncio.sleep(SERVER_PROBE_SECONDS)
        with MachineAgentsWakeListener(host.field_root) as wake:
            while True:
                try:
                    host = await asyncio.to_thread(self.load_host)
                    await self.serve_once(host)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - the next pass retries
                    logger.warning("Problem Board local agent server pass failed", exc_info=True)
                try:
                    await asyncio.to_thread(wake.wait, SERVER_PROBE_SECONDS)
                except asyncio.CancelledError:
                    notify_machine_agents(host.field_root)   # release the listener's thread, as the outbox server does
                    raise


# --- the command: pb agents resume|stop ------------------------------------------------------------------------------
_SHOWN = {"running": "started; Stop and Terminal follow on the board", "stopped": "stopped"}


def _channels(host: Any) -> list[Any]:
    return [c for c in host.workers if c.state != "disabled" and c.runtime_kind in ("claude-code", "codex")]


def _named(host: Any, name: str) -> str:
    """An agent of this machine by its stable name or its alias; else the refusal."""

    for channel in _channels(host):
        if name in (channel.worker_name, str(getattr(channel, "worker_alias", "") or "")):
            return channel.worker_name
    raise _refuse("work_agent_local_unknown_agent")


def handles(argv: Sequence[str]) -> bool:
    """True for ``pb agents resume|stop ...``, which pb runs itself; plain ``pb agents`` stays the client program's."""

    words, skip = [], False
    for word in argv:
        if skip:
            skip = False
        elif word in ("--format", "--config"):
            skip = True
        elif not word.startswith("-"):
            words.append(word)
    return len(words) >= 2 and words[0] == "agents" and words[1] in ACTIONS


def main(argv: Sequence[str], *, out: Any = None, load_host: Callable[[str | None], Any] | None = None,
         asker: Callable[..., dict[str, Any]] = ask) -> int:
    import argparse
    import sys

    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="pb agents", add_help=True)
    parser.add_argument("command", choices=["agents"])
    parser.add_argument("action", choices=list(ACTIONS))
    parser.add_argument("agent", nargs="?", default="")
    parser.add_argument("--all-stopped-since", dest="since", default="")
    parser.add_argument("--config", default=None)
    parser.add_argument("--format", choices=("brief", "json"), default=os.environ.get("PB_FORMAT") or "brief")
    words = list(argv)
    try:
        args = parser.parse_args(words)
    except SystemExit as exc:
        return int(exc.code or 0)
    rows: list[dict[str, Any]] = []
    try:
        if bool(args.agent) == bool(args.since) or (args.since and args.action != "resume"):
            raise _refuse("work_agent_local_request_invalid")
        if load_host is None:
            from .host_config import HostRelayConfig, resolve_host_config_path

            host = HostRelayConfig.load(resolve_host_config_path(args.config))
        else:
            host = load_host(args.config)
        if args.agent:
            names = [_named(host, args.agent)]
        else:
            names = stopped_since(host.field_root, [c.worker_name for c in _channels(host)], parse_since(args.since))
        for name in names:
            try:
                outcome = asker(host.field_root, args.action, name)
            except DomainError as exc:
                if exc.code == "work_agent_local_relay_unreachable" or len(names) == 1:
                    raise
                outcome = {"state": "refused", "code": exc.code}
            rows.append({"worker_name": name, **{k: v for k, v in outcome.items() if k != "worker_name"}})
    except DomainError as exc:
        failure = {"code": exc.code, "message": str(exc) or SENTENCES.get(exc.code, "")}
        if args.format == "json":
            out.write(json.dumps({"ok": False, "error": failure}, sort_keys=True) + "\n")
        else:
            out.write(f"ERROR {exc.code}\n{failure['message']}\n")
        return 1
    ok = all(row.get("state") in ("running", "stopped") for row in rows)
    if args.format == "json":
        out.write(json.dumps({"ok": ok, "result": {"agents": rows}}, sort_keys=True) + "\n")
        return 0 if ok else 1
    out.write("OK\n" if ok else f"ERROR {next(r.get('code') for r in rows if r.get('state') not in _SHOWN)}\n")
    if not rows:
        out.write("No agent of this machine stopped since then.\n")
    for row in rows:
        state = str(row.get("state") or "")
        said = _SHOWN.get(state) or f"{row.get('code')}: {SENTENCES.get(str(row.get('code')), 'refused')}"
        out.write(f"{row['worker_name']}: {said}\n")
    return 0 if ok else 1


__all__ = ["ACTIONS", "LocalAgentServer", "SENTENCES", "answer", "ask", "handles", "take", "main", "mark_gone", "parse_since", "pending",
           "stopped_since"]
