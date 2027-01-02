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
- ``go_cache.json``      the last Go build cache reading and the last trim's time;
- ``go_cache_trims.jsonl`` one line per Go build cache trim: sizes before and after, exit code, duration.
- ``temp_folders.json``  the last reading of the largest temporary folders and their owners, taken only while the
                         disk is low (``disk_low`` or ``vm_disk_low``), at most every ``TEMP_FOLDERS_EVERY_SECONDS``.
- ``DOCKER_FILES_ON``, ``docker_files.json``, ``docker_files.jsonl``: see ``docker_files``.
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
from . import docker_files, handles, space
from .decide import DISK_BANDS_GIB, DOCKER_FILES_CLEAR, FILE_TABLE_PROBLEMS, GIB, VM_DISK_WARN_GB, Checks, Decision, State, decide, disk_band_lowered

ACTION_COMMANDS = {
    "kdcube_start": lambda cfg: ["kdcube", "start", "--workdir", str(cfg.workdir)],
    "docker_restart": lambda cfg: ["docker", "desktop", "restart"],
}
# A Docker Desktop restart that works takes under a minute. On 14 Dec 2026 a restart on a full disk ran out its 300 s
# and the watch waited silently all that time; a person's restart in the same outage gave up after 90 s. Past this
# bound the restart is handed to a person (``handed_off``), never tried again by the watch.
ACTION_TIMEOUTS = {"kdcube_start": 600, "docker_restart": 150}
# Actions a person takes over when they run out of time: the watch records it and stops acting in this incident.
HAND_OFF_ON_TIMEOUT = {"docker_restart": ("docker desktop restart timed out; a person takes over (Quickstart's "
                                          "'Docker hung or answering errors'); the watch will not restart it again")}
# The shared Go build cache is read at most this often (``du`` takes ~15 s on a large cache), and trimmed at most this
# often.
GO_CACHE_EVERY_SECONDS = 10 * 60
# The Go build cache's cap, decimal GB. Go has no size cap of its own and trims only entries unused for five days; on
# 17 Dec 2026 the agents' cache on dev-main grew about 4 GiB in 20 minutes (review `go test` runs), on a disk that a
# platform refresh needs 20 GiB of. Over the cap, outside any window and with no Go build running, the watch runs
# `go clean -cache` (rebuildable compiler output only; never the module cache). The runtime profile's "After a
# refresh" step 5 names the same cap.
GO_CACHE_CAP_GB = 2.0
GO_CLEAN_TIMEOUT = 120
# A Go command that builds with the cache; the runtime profile's check for "no Go build is running".
GO_BUILD_PATTERN = r"(^|/)go (build|test|vet|run|install)( |$)"
# Only a Go command younger than this counts as a build. A `go run` stays alive as its program's parent and uses the
# cache only while it compiles, at its start: on 17 Dec 2026 a PM Center viewer had run as `go run` for 3 hours on
# dev-main, and counting it would have kept the cap from ever trimming.
GO_BUILD_RECENT_SECONDS = 10 * 60
# While the disk is low, the largest temporary folders and their owners are read at most this often (one ``du`` over
# them; W335).
TEMP_FOLDERS_EVERY_SECONDS = 10 * 60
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
# A lock whose line does not parse has no expected end: it is taken to end this long after it was written.
MALFORMED_LOCK_END_SECONDS = 4 * 3600


def window_lock_stale(text: str, now: float) -> bool:
    """True when the WINDOW line's expected end (4th field, ISO UTC) passed more than 30 minutes ago.

    A line without a readable expected end is never stale here; with the file's mtime,
    ``window_lock_warnings`` gives it one."""
    return "window_lock_stale" in window_lock_warnings(text, now, None)


def window_lock_warnings(text: str, now: float, written_at: Optional[float]) -> set:
    """The warnings a WINDOW lock raises: ``window_lock_stale`` 30 minutes past its expected end, and
    ``window_lock_malformed`` when its line is not ``<project> <item> <start ISO> <expected-end ISO>``.

    A malformed lock still holds the watch to observing (fail safe), but no longer silently: it is reported,
    and it goes stale ``MALFORMED_LOCK_END_SECONDS`` after it was written (the file's mtime)."""
    import datetime as dt
    parts = text.split()
    end: Optional[float] = None
    if len(parts) >= 4:
        try:
            parsed = dt.datetime.fromisoformat(parts[3].replace("Z", "+00:00"))
            end = (parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)).timestamp()
        except ValueError:
            end = None
    found = set()
    if end is None:
        found.add("window_lock_malformed")
        if written_at is not None:
            end = written_at + MALFORMED_LOCK_END_SECONDS
    if end is not None and now - end > STALE_AFTER_SECONDS:
        found.add("window_lock_stale")
    return found


def bounded_runner(argv, *, timeout: float, **_ignored) -> subprocess.CompletedProcess:
    """``subprocess.run``'s shape over ``checks.bounded_run``: the whole process group is killed at the deadline and
    the call never waits past it. Raises ``TimeoutExpired`` then, as ``subprocess.run`` does; output is not kept."""
    rc, _ = checks_mod.bounded_run(argv, timeout)
    if rc == checks_mod.TIMED_OUT:
        raise subprocess.TimeoutExpired(list(argv), timeout)
    if rc == checks_mod.NOT_RUN:
        raise FileNotFoundError(argv[0])
    return subprocess.CompletedProcess(list(argv), rc, stdout="", stderr="")


def perform(action: str, cfg: checks_mod.Config, *, dry_run: bool,
            runner: Callable = bounded_runner) -> dict:
    """Run one safe action; the receipt records the command name, exit code and duration, never its output."""
    argv = ACTION_COMMANDS[action](cfg)
    started = time.time()
    if dry_run:
        return {"action": action, "argv0": argv[0], "dry_run": True, "rc": None, "seconds": 0}
    timed_out = False
    try:
        done = runner(argv, capture_output=True, text=True, timeout=ACTION_TIMEOUTS[action])
        rc = done.returncode
    except subprocess.TimeoutExpired:
        rc, timed_out = 124, True
    except OSError:
        rc = 127
    return {"action": action, "argv0": argv[0], "dry_run": False, "rc": rc, "timed_out": timed_out,
            "timeout_seconds": ACTION_TIMEOUTS[action], "seconds": round(time.time() - started, 1)}


def notify(title: str, text: str, runner: Callable = bounded_runner) -> None:
    """A macOS notification on the host; best effort, never raises."""
    script = f'display notification {json.dumps(text[:180])} with title {json.dumps(title[:60])}'
    try:
        runner(["osascript", "-e", script], capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001 - an alert must never stop the watch
        pass


def _load_go_cache(home: Path) -> dict:
    try:
        value = json.loads((home / "go_cache.json").read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_go_cache(home: Path, value: dict) -> None:
    try:
        save_json(home / "go_cache.json", value)
    except OSError:
        # Read before the pass decides: a full disk must never stop the pass before its action. The reading is still
        # used; it is only measured again on the next pass.
        pass


def go_cache_reading(observed: Checks, home: Path, *,
                     measure: Callable[[], Optional[float]] = checks_mod.go_cache_gb) -> Optional[float]:
    """The Go build cache's size: measured at most every ``GO_CACHE_EVERY_SECONDS`` (the last reading is kept in
    ``go_cache.json``). The cap needs it on every disk; the low-disk alert names it too."""
    last = _load_go_cache(home)
    try:
        if observed.observed_at - float(last["at"]) < GO_CACHE_EVERY_SECONDS:
            return last["gb"]
    except (KeyError, TypeError, ValueError):
        pass
    gb = measure()
    _save_go_cache(home, {**last, "at": observed.observed_at, "gb": None if gb is None else round(gb, 2)})
    return gb


def temp_folders_reading(observed: Checks, decision: Decision, home: Path, *,
                         measure: Callable[[], Optional[list]]) -> Optional[list]:
    """The largest temporary folders and their owners (``space.largest_temp_folders``), only while the disk is low
    (``disk_low`` or ``vm_disk_low``), measured at most every ``TEMP_FOLDERS_EVERY_SECONDS`` and kept in
    ``temp_folders.json``. Read-only. Taken after the pass's action, so it never delays one; a reading that cannot be
    saved is still used."""
    if "disk_low" not in decision.problems and "vm_disk_low" not in decision.warnings:
        return None
    path = home / "temp_folders.json"
    try:
        last = json.loads(path.read_text())
        if observed.observed_at - float(last["at"]) < TEMP_FOLDERS_EVERY_SECONDS:
            return last["folders"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        folders = measure()
    except Exception:  # noqa: BLE001 - naming owners is a help; it must never stop the pass
        folders = None
    try:
        save_json(path, {"at": observed.observed_at, "folders": folders})
    except OSError:
        pass
    return folders


def file_holders_reading(decision: Decision, *, measure: Callable[[], Optional[dict]]) -> Optional[dict]:
    """Who holds the most open files (``handles.holders``), on every pass while the file table is a problem, so the
    incident shows who grew. Read-only, and taken after the pass's action, so it never delays one."""
    if not any(p in decision.problems for p in FILE_TABLE_PROBLEMS + ("docker_files_high",)):
        return None
    try:
        return measure()
    except Exception:  # noqa: BLE001 - naming holders is a help; it must never stop the pass
        return None


def _etime_seconds(etime: str) -> Optional[int]:
    """``ps -o etime`` (``[[dd-]hh:]mm:ss``) in seconds; None when it does not parse."""
    days, _, clock = etime.rpartition("-")
    try:
        parts = [int(x) for x in clock.split(":")]
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + part
        return seconds + (int(days) * 86400 if days else 0)
    except ValueError:
        return None


def process_list() -> tuple[int, str]:
    """``ps -axo etime=,command=``, bounded: ``(rc, stdout)``."""
    return checks_mod.bounded_run(["ps", "-axo", "etime=,command="], 5)


def go_build_running(processes: Callable[[], tuple[int, str]] = process_list) -> Optional[bool]:
    """True while a Go command that uses the build cache started less than ``GO_BUILD_RECENT_SECONDS`` ago; None when
    the process list cannot be read (then nothing is trimmed). A long-lived ``go run`` is not a build."""
    import re
    rc, out = processes()
    if rc != 0:
        return None
    pattern = re.compile(GO_BUILD_PATTERN)
    for line in out.splitlines():
        etime, _, command = line.strip().partition(" ")
        if not pattern.search(command.strip()):
            continue
        age = _etime_seconds(etime)
        if age is None or age < GO_BUILD_RECENT_SECONDS:
            return True
    return False


def trim_go_cache(observed: Checks, home: Path, decision: Decision, *, window_open: bool, dry_run: bool,
                  runner: Callable = bounded_runner,
                  measure: Callable[[], Optional[float]] = checks_mod.go_cache_gb,
                  processes: Callable[[], tuple[int, str]] = process_list) -> Optional[dict]:
    """``go clean -cache`` when the cache is over ``GO_CACHE_CAP_GB``; the receipt is appended to
    ``go_cache_trims.jsonl``. Never inside a window (a lock or a window process), never in a pass that ran a
    recovery action, never while a Go build runs or when that is unknown, and at most every
    ``GO_CACHE_EVERY_SECONDS``. Only this user's cache, as ``go env GOCACHE`` names it; never the module cache."""
    before = observed.go_cache_gb
    if before is None or before <= GO_CACHE_CAP_GB:
        return None
    if window_open or observed.window_process or decision.action:
        return None
    last = _load_go_cache(home)
    try:
        if observed.observed_at - float(last["trim_at"]) < GO_CACHE_EVERY_SECONDS:
            return None
    except (KeyError, TypeError, ValueError):
        pass
    if go_build_running(processes) is not False:
        return None
    started = time.time()
    receipt = {"at": observed.observed_at, "cap_gb": GO_CACHE_CAP_GB, "before_gb": round(before, 2),
               "dry_run": dry_run}
    after: Optional[float] = before
    if not dry_run:
        try:
            done = runner(["go", "clean", "-cache"], capture_output=True, text=True, timeout=GO_CLEAN_TIMEOUT)
            rc = getattr(done, "returncode", None)
        except subprocess.TimeoutExpired:
            rc = 124
        except OSError:
            rc = 127
        after = measure()
        receipt.update(rc=rc, seconds=round(time.time() - started, 1),
                       after_gb=None if after is None else round(after, 2),
                       freed_gb=None if after is None else round(max(before - after, 0.0), 2))
    _save_go_cache(home, {"at": observed.observed_at, "gb": None if after is None else round(after, 2),
                          "trim_at": observed.observed_at})
    try:
        home.mkdir(parents=True, exist_ok=True)
        with (home / "go_cache_trims.jsonl").open("a") as out:
            out.write(json.dumps(receipt, sort_keys=True) + "\n")
    except OSError:
        pass
    return receipt


def one_pass(cfg: checks_mod.Config, home: Path, *, dry_run: bool = False,
             gather: Callable[[checks_mod.Config], Checks] = checks_mod.gather,
             runner: Callable = bounded_runner,
             go_cache: Callable[[], Optional[float]] = checks_mod.go_cache_gb,
             processes: Callable[[], tuple[int, str]] = process_list,
             temp_folders: Optional[Callable[[], Optional[list]]] = None,
             file_holders: Callable[[], Optional[dict]] = handles.holders,
             docker_open_files: Callable[[], Optional[int]] = docker_files.docker_open_files) -> Decision:
    state_path, active = home / "state.json", home / "ACTIVE"
    if temp_folders is None:
        temp_folders = lambda: space.largest_temp_folders(  # noqa: E731
            cfg.temp_root, workspace_roots=cfg.workspace_roots)
    previous = load_state(state_path)
    observed = gather(cfg)
    observed = dataclasses.replace(observed, go_cache_gb=go_cache_reading(observed, home, measure=go_cache))
    if (observed.open_files or 0) >= DOCKER_FILES_CLEAR:       # the whole Mac's count is never below Docker's
        try:
            observed = dataclasses.replace(observed, docker_files=docker_open_files())
        except Exception:  # noqa: BLE001 - a count that fails must never stop the pass
            pass
    window_path = home / "WINDOW"
    window_open = window_path.exists()
    decision = decide(observed, previous, window_open=window_open)
    if window_open:
        try:
            lock_warnings = window_lock_warnings(
                window_path.read_text(), observed.observed_at, window_path.stat().st_mtime)
        except OSError:
            lock_warnings = set()
        if lock_warnings:
            decision = dataclasses.replace(decision, warnings=tuple(sorted(set(decision.warnings) | lock_warnings)))

    stopped = docker_files.warnings(home)
    if stopped:
        decision = dataclasses.replace(decision, warnings=tuple(sorted(set(decision.warnings) | stopped)))

    receipt: Optional[dict] = None
    if decision.action:
        if decision.action in ANNOUNCED_ACTIONS:
            before = (f"{decision.verdict}: {', '.join(decision.problems)}; {ANNOUNCED_ACTIONS[decision.action]}"
                      + (" (dry run)" if dry_run else ""))
            try:
                active.write_text(f"{decision.state.incident_id} {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {before}\n")
            except OSError:
                pass   # nothing written before the action may stop it: on a full disk the notification still goes
            notify("dev-main watch", before, runner=runner)
        receipt = perform(decision.action, cfg, dry_run=dry_run, runner=runner)
        if receipt.get("timed_out") and decision.action in HAND_OFF_ON_TIMEOUT:
            # A restart that ran out of time is not retried: the incident goes to a person, and both coordinators
            # hear it through ACTIVE now rather than after the next pass (14 Dec 2026: rc=124 after 300 s, recorded
            # as a plain incident, while a person was already restarting Docker by hand).
            decision = dataclasses.replace(
                decision, verdict="handed_off",
                reason=f"{decision.reason}; {HAND_OFF_ON_TIMEOUT[decision.action]}",
                state=dataclasses.replace(decision.state, handed_off=True))

    folders = temp_folders_reading(observed, decision, home, measure=temp_folders)
    holding = file_holders_reading(decision, measure=file_holders)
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
                                 "receipt": receipt, "temp_folders": folders, "file_holders": holding})
        record["passes"] = record["passes"][-500:]
        save_json(path, record)

    opened = decision.state.incident_id and not previous.incident_id
    closed = previous.incident_id and not decision.state.incident_id
    handed = decision.verdict == "handed_off" and not previous.handed_off
    # Low disk is raised again at each lower band (20, 10, 5 GiB), never on a pass that stays in its band.
    deeper = disk_band_lowered(previous.disk_band, decision.state.disk_band)
    # An incident can stay open for days on a low disk: a problem that appears in it, or one that clears while it
    # stays open, is raised too, or a Docker outage inside a low-disk incident would be silent.
    still_open = bool(previous.incident_id and decision.state.incident_id)
    appeared = [p for p in decision.problems if p not in previous.problems] if still_open else []
    cleared = [p for p in previous.problems if p not in decision.problems] if still_open else []
    if opened or handed or receipt or deeper or appeared or cleared:
        disk = (f"; free disk on the host {observed.disk_free_gb * 1e9 / GIB:.1f} GiB, under "
                f"{decision.state.disk_band:.0f} GiB" if deeper and observed.disk_free_gb is not None else "")
        if disk and observed.go_cache_gb is not None:
            disk += f"; Go build cache {observed.go_cache_gb:.1f} GB (go clean -cache: runtime profile, 'After a refresh')"
        if disk and folders:
            disk += "; " + space.summary(folders)
        line = (f"{decision.verdict}: {', '.join(decision.problems) or 'recovered'}; {decision.reason}"
                + (f"; action {receipt['action']} rc={receipt['rc']}" if receipt else "") + disk
                + (f"; {handles.summary(holding)}" if holding else "")
                + (f"; new: {', '.join(appeared)}" if appeared else "")
                + (f"; recovered: {', '.join(cleared)}; still: {', '.join(decision.problems)}" if cleared else "")
                + (" (dry run)" if dry_run else ""))
        active.write_text(f"{decision.state.incident_id} {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n")
        notify("dev-main watch", line, runner=runner)
    if closed:
        active.unlink(missing_ok=True)
        notify("dev-main watch", f"recovered: {previous.incident_id}", runner=runner)

    # Warnings (vault certificate expiring, Docker's disk, the window lock) never act; they alert once when they appear or change.
    warn_path = home / "warnings.json"
    try:
        previous_warnings = json.loads(warn_path.read_text())
    except (OSError, ValueError):
        previous_warnings = []
    current_warnings = sorted(decision.warnings)
    if current_warnings != previous_warnings:
        if current_warnings:
            details = []
            if "vm_disk_low" in current_warnings and observed.vm_disk_free_gb is not None:
                details.append(f"Docker's disk {observed.vm_disk_free_gb:.1f} GB free (< {VM_DISK_WARN_GB:.0f} GB, too little "
                               "for a refresh): reclaim before the next window (runtime profile, 'After a refresh')"
                               + (f"; {space.summary(folders)}" if folders else ""))
            if "window_lock_malformed" in current_warnings:
                details.append("the WINDOW lock's line is not '<project> <item> <start ISO> <expected-end ISO>'; the "
                               "watch stays observe-only, and takes the lock as ending 4 h after it was written")
            if "window_lock_stale" in current_warnings:
                details.append("the WINDOW lock is 30+ minutes past its expected end; the watch stays observe-only")
            if "vault_cert_expiring" in current_warnings and observed.cert_days_left is not None:
                details.append(f"host-vault certificate expires in {observed.cert_days_left:.0f} days")
            if docker_files.STOPPED in current_warnings:
                details.append("emptying Docker's file cache freed little twice and stopped itself; "
                               "see docker_files.jsonl")
            line = "warning: " + "; ".join(details or current_warnings)
            notify("dev-main watch", line, runner=runner)
        save_json(warn_path, current_warnings)

    trim_go_cache(observed, home, decision, window_open=window_open, dry_run=dry_run, runner=runner, measure=go_cache,
                  processes=processes)
    blocked = ("a window is open" if window_open or observed.window_process else
               f"this pass ran {decision.action}" if decision.action else
               None if observed.engine_answers else "Docker does not answer")
    try:
        docker_files.keep_low(home, now=observed.observed_at, total=observed.open_files, blocked=blocked,
                              dry_run=dry_run, runner=runner, measure=docker_open_files)
    except Exception:  # noqa: BLE001 - housekeeping must never stop the pass before its state is saved
        pass
    save_json(state_path, dataclasses.asdict(decision.state))
    return decision


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", type=Path, default=Path.home() / ".kdcube/devmain-watch")
    parser.add_argument("--dry-run", action="store_true", help="decide and record, but run no action")
    parser.add_argument("--board-url", help="public health probe URL (defaults to the runtime's bundled setting)")
    args = parser.parse_args(argv)
    config = checks_mod.Config() if args.board_url is None else checks_mod.Config(board_url=args.board_url)
    d = one_pass(config, args.home, dry_run=args.dry_run)
    print(json.dumps({"verdict": d.verdict, "problems": list(d.problems), "warnings": list(d.warnings),
                      "action": d.action, "reason": d.reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
