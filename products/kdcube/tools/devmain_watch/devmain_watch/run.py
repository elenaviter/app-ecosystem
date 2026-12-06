"""One pass of the dev-main watch: gather, decide, act at most once, record, alert.

Run every minute by the launchd agent (``launchd/tech.kdcube.devmain-watch.plist``):

    python -m devmain_watch.run [--dry-run] [--home ~/.kdcube/devmain-watch]

Files under ``--home`` (allow-listed fields only, never log text or values):
- ``state.json``         what ``decide`` remembers between passes;
- ``incidents/<id>.json`` one record per incident: checks, verdicts, actions and their receipts, appended per pass;
- ``ACTIVE``             one line while an incident is open; both coordinators' guard turns check it and relay
                         session-to-session (the watch never writes to a session socket, and sends no board mail:
                         a launchd job has no worker session);
- ``WINDOW``             written by any team's installer at a runtime window's announcement, removed at its ALL
                         CLEAR; one line: ``<project> <item or correlation id> <start ISO> <expected-end ISO>``.
                         While it exists the watch only observes; a lock 30 minutes past its expected end is stale:
                         the watch alerts and still never acts.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from . import checks as checks_mod
from .decide import DISK_WARN_GB, VM_DISK_WARN_GB, Checks, Decision, State, decide

ACTION_COMMANDS = {
    "kdcube_start": lambda cfg: ["kdcube", "start", "--workdir", str(cfg.workdir)],
    "docker_restart": lambda cfg: ["docker", "desktop", "restart"],
}
ACTION_TIMEOUTS = {"kdcube_start": 600, "docker_restart": 300}
# Actions both coordinators hear about before they run, not only after (W129: a Docker Desktop restart also stops the
# operator's other local stack).
ANNOUNCED_ACTIONS = {"docker_restart": "about to restart Docker Desktop"}


def _state_from(raw: dict) -> State:
    fields = {f.name for f in dataclasses.fields(State)}
    return State(**{k: v for k, v in raw.items() if k in fields})


def load_state(path: Path) -> State:
    try:
        return _state_from(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError):
        return State()


def save_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True))
    tmp.replace(path)


STALE_AFTER_SECONDS = 30 * 60


def window_lock_stale(text: str, now: float) -> bool:
    """True when the WINDOW line's expected end (4th field, ISO UTC) passed more than 30 minutes ago."""
    import datetime as dt
    parts = text.split()
    if len(parts) < 4:
        return False
    try:
        end = dt.datetime.fromisoformat(parts[3].replace("Z", "+00:00"))
    except ValueError:
        return False
    if end.tzinfo is None:
        end = end.replace(tzinfo=dt.timezone.utc)
    return now - end.timestamp() > STALE_AFTER_SECONDS


def perform(action: str, cfg: checks_mod.Config, *, dry_run: bool,
            runner: Callable = subprocess.run) -> dict:
    """Run one safe action; the receipt records the command name, exit code and duration, never its output."""
    argv = ACTION_COMMANDS[action](cfg)
    started = time.time()
    if dry_run:
        return {"action": action, "argv0": argv[0], "dry_run": True, "rc": None, "seconds": 0}
    try:
        done = runner(argv, capture_output=True, text=True, timeout=ACTION_TIMEOUTS[action])
        rc = done.returncode
    except subprocess.TimeoutExpired:
        rc = 124
    except OSError:
        rc = 127
    return {"action": action, "argv0": argv[0], "dry_run": False, "rc": rc, "seconds": round(time.time() - started, 1)}


def notify(title: str, text: str, runner: Callable = subprocess.run) -> None:
    """A macOS notification on the host; best effort, never raises."""
    script = f'display notification {json.dumps(text[:180])} with title {json.dumps(title[:60])}'
    try:
        runner(["osascript", "-e", script], capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001 - an alert must never stop the watch
        pass


def one_pass(cfg: checks_mod.Config, home: Path, *, dry_run: bool = False,
             gather: Callable[[checks_mod.Config], Checks] = checks_mod.gather,
             runner: Callable = subprocess.run) -> Decision:
    state_path, active = home / "state.json", home / "ACTIVE"
    previous = load_state(state_path)
    observed = gather(cfg)
    window_path = home / "WINDOW"
    window_open = window_path.exists()
    decision = decide(observed, previous, window_open=window_open)
    if window_open:
        try:
            stale = window_lock_stale(window_path.read_text(), observed.observed_at)
        except OSError:
            stale = False
        if stale:
            decision = dataclasses.replace(decision, warnings=tuple(sorted(set(decision.warnings) | {"window_lock_stale"})))

    receipt: Optional[dict] = None
    if decision.action:
        if decision.action in ANNOUNCED_ACTIONS:
            before = (f"{decision.verdict}: {', '.join(decision.problems)}; {ANNOUNCED_ACTIONS[decision.action]}"
                      + (" (dry run)" if dry_run else ""))
            active.write_text(f"{decision.state.incident_id} {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {before}\n")
            notify("dev-main watch", before, runner=runner)
        receipt = perform(decision.action, cfg, dry_run=dry_run, runner=runner)

    incident_id = decision.state.incident_id or previous.incident_id
    if incident_id:
        path = home / "incidents" / f"{incident_id}.json"
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            record = {"incident_id": incident_id, "passes": []}
        record["passes"].append({"observed_at": observed.observed_at, "checks": dataclasses.asdict(observed),
                                 "verdict": decision.verdict, "problems": list(decision.problems),
                                 "warnings": list(decision.warnings), "reason": decision.reason,
                                 "receipt": receipt})
        record["passes"] = record["passes"][-500:]
        save_json(path, record)

    opened = decision.state.incident_id and not previous.incident_id
    closed = previous.incident_id and not decision.state.incident_id
    handed = decision.verdict == "handed_off" and not previous.handed_off
    if opened or handed or receipt:
        line = (f"{decision.verdict}: {', '.join(decision.problems) or 'recovered'}; {decision.reason}"
                + (f"; action {receipt['action']} rc={receipt['rc']}" if receipt else "")
                + (" (dry run)" if dry_run else ""))
        active.write_text(f"{decision.state.incident_id} {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n")
        notify("dev-main watch", line, runner=runner)
    if closed:
        active.unlink(missing_ok=True)
        notify("dev-main watch", f"recovered: {previous.incident_id}", runner=runner)

    # Warnings (vault certificate expiring, low disk) never act; they alert once when they appear or change.
    warn_path = home / "warnings.json"
    try:
        previous_warnings = json.loads(warn_path.read_text())
    except (OSError, ValueError):
        previous_warnings = []
    current_warnings = sorted(decision.warnings)
    if current_warnings != previous_warnings:
        if current_warnings:
            details = []
            if "disk_low" in current_warnings and observed.disk_free_gb is not None:
                details.append(f"free disk on the host {observed.disk_free_gb:.1f} GB (< {DISK_WARN_GB:.0f} GB)")
            if "vm_disk_low" in current_warnings and observed.vm_disk_free_gb is not None:
                details.append(f"Docker's disk {observed.vm_disk_free_gb:.1f} GB free (< {VM_DISK_WARN_GB:.0f} GB, too little "
                               "for a refresh): reclaim before the next window (runtime profile, 'After a refresh')")
            if "window_lock_stale" in current_warnings:
                details.append("the WINDOW lock is 30+ minutes past its expected end; the watch stays observe-only")
            if "vault_cert_expiring" in current_warnings and observed.cert_days_left is not None:
                details.append(f"host-vault certificate expires in {observed.cert_days_left:.0f} days")
            line = "warning: " + "; ".join(details or current_warnings)
            notify("dev-main watch", line, runner=runner)
        save_json(warn_path, current_warnings)

    save_json(state_path, dataclasses.asdict(decision.state))
    return decision


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", type=Path, default=Path.home() / ".kdcube/devmain-watch")
    parser.add_argument("--dry-run", action="store_true", help="decide and record, but run no action")
    args = parser.parse_args(argv)
    d = one_pass(checks_mod.Config(), args.home, dry_run=args.dry_run)
    print(json.dumps({"verdict": d.verdict, "problems": list(d.problems), "warnings": list(d.warnings),
                      "action": d.action, "reason": d.reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
