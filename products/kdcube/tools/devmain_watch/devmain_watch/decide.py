"""The dev-main watch's decision: checks and history in, one verdict and at most one safe action out.

Pure and deterministic, so every rule is tested without a running KDCube. The runner (``run.py``) gathers the checks,
calls ``decide`` and performs the action; this module never touches a process, a file or the network.

Two safe actions (the operator's 2026-12-04 directive; agreed by both projects on 2026-12-04):
- ``kdcube_start``       the engine answers but the referent stack's app containers have not been running for
                         three consecutive passes;
- ``docker_restart``     the Docker engine or its VM has not answered for three consecutive passes (W129: the operator
                         answered "yes"; the conditions both projects agreed: no window lock, stale ones included,
                         three consecutive failed passes, and an alert before and after the restart).
Free space on the host's data volume below 20 GiB is an incident (W288, 13 Dec 2026: the disk filled while the old
warning, raised once when the watch started, said the same at 19 GB as at 0.3 GB). It is raised again each time free
space crosses a lower band (10 GiB, then 5 GiB); it never frees disk for it (only the runner trims the Go build cache over its cap, on any disk). Memory pressure blocks the Docker restart and
alerts instead (Quickstart's "Docker hung under memory pressure": on 2-3
Dec a restart did not relieve an fseventsd and swap hang; a person restarts fseventsd). Redis pool exhaustion and a
board that does not answer alert only, as does a public tunnel that is down. Never a refresh, a rollback, a prune, a
descriptor or a Card change: those stay runtime windows agreed with Quickstart. Nothing runs while an announced
runtime window holds the window lock, or while a kdcube, docker compose or docker build process is running on the
host (an implicit window: another team may be mid-refresh).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Optional

ACTIONS = ("kdcube_start", "docker_restart")
STACK_DOWN_PASSES = 3
DOCKER_DOWN_PASSES = 3
ACTION_COOLDOWN_SECONDS = 15 * 60
MAX_ATTEMPTS_PER_INCIDENT = 3
CERT_WARN_DAYS = 30
CERT_CRIT_DAYS = 7
# The host's data volume, in GiB (2^30 bytes): an incident below the first band, raised again at each lower band.
DISK_BANDS_GIB = (20.0, 10.0, 5.0)
# A band holds until free space rises this far above its threshold, so a disk hovering at a threshold does not open
# and close the incident on every pass.
DISK_BAND_HYSTERESIS_GIB = 1.0
GIB = 2 ** 30
# Docker's own disk (on Docker Desktop the VM's fixed-size disk): the free space a refresh needs before it starts, the
# runtime profile's pre-refresh gate, in decimal GB (a package refresh peaked at about 10.7 GB on 2026-12-06, and the
# gate keeps the bottom of such a build above the 3 GB roll-back line).
VM_DISK_WARN_GB = 14.0
# The system's open files and its table of file entries (vnodes). On 22 Dec 2026 "too many open files in system" came
# at 232,000 of 368,640 open files (63 %), so the first limit alone gives almost no warning: macOS answers the same
# error when no vnode can be reused, and there are only 263,168. ``kern.num_vnodes`` sits at its maximum on a healthy
# Mac (unused entries stay as a cache), so only the free ones say anything.
FILE_HANDLES_HIGH_PCT = 60.0
VNODES_FREE_LOW_PCT = 20.0
# Either one clears only this many points past its threshold, so a reading at a threshold does not flap.
FILE_TABLE_HYSTERESIS_PCT = 5.0
FILE_TABLE_PROBLEMS = ("file_handles_high", "vnodes_low")
# Docker's virtual machine is one process, and macOS gives one process half of the system's open files. It held 173,200
# in the minute before the crash of 22 Dec 2026. All else on the Mac holds about 15,000, so Docker can reach its own limit
# while the system stays under the 60 % above: its count has a line of its own. The clean-up in ``docker_files`` starts at
# 120,000; this line says that it was not enough.
DOCKER_FILES_LIMIT = 184_320
DOCKER_FILES_HIGH = 150_000
DOCKER_FILES_CLEAR = 140_000


@dataclass(frozen=True)
class Checks:
    """One pass of read-only observations. ``None`` means the check could not be made."""
    observed_at: float
    engine_answers: bool
    vm_network_hung: bool = False           # backend log: virtio_net TX timeout / no route to host
    app_containers_running: bool = True     # chat-proc, chat-ingress, metrics, web-proxy Up (whatever their health)
    chat_proc_healthy: bool = True
    secrets_healthy: bool = True
    board_answers: Optional[bool] = True    # None: could not be checked (never read as down)
    tunnel_up: Optional[bool] = None        # the public tunnel's two local processes; None: no tunnel here, or unread
    window_process: bool = False            # a kdcube / docker compose / docker build process is running
    pool_exhaustion: bool = False           # "Too many connections" in chat-ingress, last 2 minutes
    cert_days_left: Optional[float] = None  # the nearer of the vault server and client certificates
    disk_free_gb: Optional[float] = None    # the host's data volume, decimal GB (10^9 bytes); bands are in GiB
    vm_disk_free_gb: Optional[float] = None # Docker's own disk, read inside chat-proc; None: not readable
    memory_pressure: Optional[bool] = False # swap >= 90 %, fseventsd >= 2 GB resident, or kernel level warning+; None: unread
    memory_readings: tuple = ()             # e.g. ("swap_used_pct=92", "fseventsd_mb=7100", "free_mb=50", "pressure_level=4")
    open_files: Optional[int] = None        # kern.num_files
    max_files: Optional[int] = None         # kern.maxfiles
    docker_files: Optional[int] = None      # open files of Docker's virtual machine; None: few in all, unread, or no Docker
    free_vnodes: Optional[int] = None       # kern.free_vnodes: entries that can be reused
    max_vnodes: Optional[int] = None        # kern.maxvnodes
    go_cache_gb: Optional[float] = None     # the shared Go build cache (`go env GOCACHE`), decimal GB; read every 10 min


@dataclass(frozen=True)
class State:
    """What the watch remembers between passes (persisted as allow-listed JSON by the runner)."""
    incident_id: Optional[str] = None
    incident_opened_at: Optional[float] = None
    consecutive: dict = field(default_factory=dict)   # problem code -> consecutive passes seen
    attempts: int = 0                                 # safe actions tried in this incident
    last_action: Optional[str] = None
    last_action_at: Optional[float] = None
    action_times: dict = field(default_factory=dict)  # safe action -> when it last ran; kept through a recovery
    handed_off: bool = False                          # stopped acting; a person has the diagnosis
    disk_band: Optional[float] = None                 # the lowest disk band (GiB) free space is under; None: above
    problems: tuple = ()                              # the open incident's problems on the last pass


@dataclass(frozen=True)
class Decision:
    verdict: str                     # "ok", "warn", "incident", "handed_off", "window"
    problems: tuple = ()             # codes, most severe first
    warnings: tuple = ()             # codes that never trigger an action
    action: Optional[str] = None
    reason: str = ""
    state: State = field(default_factory=State)


def disk_band(c: Checks, previous: Optional[float] = None) -> Optional[float]:
    """The lowest band (GiB) the data volume's free space is under, or None above them all; None when unread.

    ``previous`` is the band of the last pass: a band is left only once free space is
    ``DISK_BAND_HYSTERESIS_GIB`` above its threshold, so a reading that wobbles across a threshold keeps its band."""
    if c.disk_free_gb is None:
        return previous
    free_gib = c.disk_free_gb * 1e9 / GIB
    band = None
    for threshold in DISK_BANDS_GIB:
        hold = previous is not None and threshold >= previous
        if free_gib < threshold + (DISK_BAND_HYSTERESIS_GIB if hold else 0.0):
            band = threshold
    return band


def disk_band_lowered(previous: Optional[float], current: Optional[float]) -> bool:
    """True when free space has just crossed into a lower band: the incident is raised again."""
    return current is not None and (previous is None or current < previous)


def _pct(part: Optional[int], whole: Optional[int]) -> Optional[float]:
    return 100 * part / whole if part is not None and whole else None


def file_table_problems(c: Checks, previous: tuple = ()) -> list[str]:
    """``file_handles_high`` and ``vnodes_low``. ``previous`` is the last pass's problems: one that was raised stays
    until its reading is clearly better, and also while it cannot be read, since a full table stops the reading too."""
    found = []
    used, free = _pct(c.open_files, c.max_files), _pct(c.free_vnodes, c.max_vnodes)
    held = "file_handles_high" in previous
    if held if used is None else used >= FILE_HANDLES_HIGH_PCT - (FILE_TABLE_HYSTERESIS_PCT if held else 0.0):
        found.append("file_handles_high")
    held = "vnodes_low" in previous
    if held if free is None else free < VNODES_FREE_LOW_PCT + (FILE_TABLE_HYSTERESIS_PCT if held else 0.0):
        found.append("vnodes_low")
    return found


def problems_of(c: Checks, band: Optional[float] = None, previous: tuple = ()) -> list[str]:
    """Problem codes, most severe first. Each maps to at most one safe action."""
    found = []
    if not c.engine_answers or c.vm_network_hung:
        found.append("docker_unreachable")
    if c.memory_pressure:
        found.append("memory_pressure")
    if c.engine_answers and not c.vm_network_hung:
        if not c.app_containers_running:
            found.append("stack_down")
        elif not c.chat_proc_healthy or not c.secrets_healthy:
            found.append("service_unhealthy")
        if c.pool_exhaustion:
            found.append("redis_pool_exhausted")
        if c.board_answers is False:
            found.append("board_down")
    if c.tunnel_up is False:
        found.append("tunnel_down")
    if c.cert_days_left is not None and c.cert_days_left <= CERT_CRIT_DAYS:
        found.append("vault_cert_critical")
    found += file_table_problems(c, previous)
    if c.docker_files is not None and c.docker_files >= (
            DOCKER_FILES_CLEAR if "docker_files_high" in previous else DOCKER_FILES_HIGH):
        found.append("docker_files_high")
    if band is not None:
        found.append("disk_low")
    return found


def warnings_of(c: Checks) -> list[str]:
    found = []
    if c.cert_days_left is not None and CERT_CRIT_DAYS < c.cert_days_left <= CERT_WARN_DAYS:
        found.append("vault_cert_expiring")
    if c.vm_disk_free_gb is not None and c.vm_disk_free_gb < VM_DISK_WARN_GB:
        found.append("vm_disk_low")
    return found


def _file_table_short(problems) -> bool:
    """With the file table short, a command that cannot even start reads as "Docker does not answer" or "no container
    runs". Neither reading is evidence then, so no safe action follows from it: a person decides."""
    return any(p in problems for p in FILE_TABLE_PROBLEMS)


def _action_for(problem: str, c: Checks, consecutive: dict) -> Optional[str]:
    if _file_table_short(consecutive):
        return None
    if problem == "stack_down" and consecutive.get(problem, 0) >= STACK_DOWN_PASSES:
        return "kdcube_start"
    if problem == "docker_unreachable" and consecutive.get(problem, 0) >= DOCKER_DOWN_PASSES:
        # Memory first (Quickstart's condition 1): under memory pressure, or with memory unread, alert, never restart.
        return "docker_restart" if c.memory_pressure is False else None
    # service_unhealthy, redis_pool_exhausted, board_down, tunnel_down, vault_cert_critical, disk_low, the file table:
    return None   # alert only


# Problems that keep an incident open but have no safe action. A pass where only these remain counts, for the action
# limits, as recovered: a disk that stays low for days, or a tunnel that stays down for hours, must not carry Docker
# restarts from one outage into the next.
NO_ACTION_PROBLEMS = ("disk_low", "tunnel_down", "docker_files_high") + FILE_TABLE_PROBLEMS


def recent_actions(s: State, now: float) -> dict:
    """The safe actions still in their cooldown, and when each ran. A recovery between two outages does not end it."""
    times = dict(s.action_times)
    if s.last_action and s.last_action_at is not None:   # a state saved before each action had its own time
        times.setdefault(s.last_action, s.last_action_at)
    return {action: at for action, at in times.items() if now - at < ACTION_COOLDOWN_SECONDS}


def decide(c: Checks, s: State, *, window_open: bool = False) -> Decision:
    s = replace(s, action_times=recent_actions(s, c.observed_at))
    band = disk_band(c, s.disk_band)
    problems = problems_of(c, band, s.problems)
    warnings = warnings_of(c)
    consecutive = {p: s.consecutive.get(p, 0) + 1 for p in problems}
    if s.incident_id and not [p for p in problems if p not in NO_ACTION_PROBLEMS]:
        s = replace(s, attempts=0, last_action=None, last_action_at=None, handed_off=False)

    if not problems:
        # Recovered (or never broken): close any incident and forget its counters, not the cooldowns still running.
        return Decision("warn" if warnings else "ok", (), tuple(warnings), None,
                        "recovered" if s.incident_id else "", State(action_times=s.action_times))

    incident_id = s.incident_id or f"devmain-{int(c.observed_at)}"
    opened = s.incident_opened_at or c.observed_at
    base = replace(s, incident_id=incident_id, incident_opened_at=opened, consecutive=consecutive, disk_band=band,
                   problems=tuple(problems))

    if window_open or c.window_process:
        # A pass under a window never counts toward an action: the counters start again at zero, so an action needs its
        # full run of consecutive passes after the window ends. 4 Dec, about 21:56Z: Docker hung during Quickstart's
        # reload, one pass fell between their two locks with the count at 9, and a live watch would have restarted
        # Docker in the middle of their own recovery.
        why = "an announced runtime window holds the lock" if window_open else "a kdcube/compose/build process is running"
        return Decision("window", tuple(problems), tuple(warnings), None, why + "; observing only",
                        replace(base, consecutive={}))
    if s.handed_off:
        return Decision("handed_off", tuple(problems), tuple(warnings), None,
                        "stopped after repeated failure; a person has the diagnosis", base)

    if (not _file_table_short(problems) and "docker_unreachable" in problems and consecutive.get("docker_unreachable", 0) >= DOCKER_DOWN_PASSES
            and c.memory_pressure is not False):
        readings = ", ".join(c.memory_readings) or "memory could not be read"
        return Decision("incident", tuple(problems), tuple(warnings), None,
                        f"memory pressure ({readings}): Docker Desktop is not restarted; a person restarts fseventsd "
                        "(Quickstart, Docker hung under memory pressure)", base)

    for problem in problems:
        action = _action_for(problem, c, consecutive)
        if action is None:
            continue
        # Each action waits for its own last run only. On 22 Dec 2026 the host restarted, the watch brought Docker back
        # on its third pass, and the shared cooldown then refused to start the stack for 13 minutes, until a person did.
        last_run = s.action_times.get(action)
        if last_run is not None:
            return Decision("incident", tuple(problems), tuple(warnings), None,
                            f"{action} ran {int(c.observed_at - last_run)} s ago; cooling down", base)
        if s.attempts >= MAX_ATTEMPTS_PER_INCIDENT:
            handed = replace(base, handed_off=True)
            return Decision("handed_off", tuple(problems), tuple(warnings), None,
                            f"{s.attempts} safe actions did not recover {problem}; handing to a person", handed)
        acted = replace(base, attempts=s.attempts + 1, last_action=action, last_action_at=c.observed_at,
                        action_times={**s.action_times, action: c.observed_at})
        return Decision("incident", tuple(problems), tuple(warnings), action, f"{problem} -> {action}", acted)

    return Decision("incident", tuple(problems), tuple(warnings), None,
                    _no_action_reason(problems, consecutive, c, band), base)


# The safe action each problem may get, and how many consecutive passes it needs first.
_PENDING_ACTIONS = {
    "stack_down": ("kdcube_start", STACK_DOWN_PASSES),
    "docker_unreachable": ("docker_restart", DOCKER_DOWN_PASSES),
}


# Where a person frees the host's disk. Before removing any git tree there, check that no runtime names it as its
# platform source (13 Dec 2026: a tidy removed the tree a runtime's install-meta.json named as repo_root).
DISK_STEPS = ("free space by the runtime profile's 'After a refresh: reclaim and record'; never remove a git tree a "
              "runtime's install-meta.json names as repo_root")


def _no_action_reason(problems: list[str], consecutive: dict, c: Checks, band: Optional[float] = None) -> str:
    """Why no action ran this pass, per problem. A problem with a safe action that has not yet had its run of
    passes is waiting, not without an action: "no safe action" there read as a dead end in the 4 Dec record
    (one docker_unreachable pass between two window locks)."""
    waiting, none = [], []
    for problem in problems:
        if problem == "disk_low" and c.disk_free_gb is not None and band is not None:
            go_cache = f"; Go build cache {c.go_cache_gb:.1f} GB" if c.go_cache_gb is not None else ""
            none.append(f"disk_low ({c.disk_free_gb * 1e9 / GIB:.1f} GiB free on the host, under {band:.0f} GiB{go_cache}: "
                        f"{DISK_STEPS}; the watch frees no disk for this beyond its Go build cache cap)")
            continue
        if problem == "file_handles_high" and c.open_files is not None and c.max_files:
            none.append(f"file_handles_high ({c.open_files} of {c.max_files} open files, "
                        f"{_pct(c.open_files, c.max_files):.0f} %)")
            continue
        if problem == "docker_files_high":
            none.append(f"docker_files_high (Docker holds {c.docker_files} files open, its limit is {DOCKER_FILES_LIMIT}: "
                        "end what reads many files in a shared folder)")
            continue
        if problem == "vnodes_low" and c.free_vnodes is not None and c.max_vnodes:
            none.append(f"vnodes_low ({c.free_vnodes} of {c.max_vnodes} file entries free, "
                        f"{_pct(c.free_vnodes, c.max_vnodes):.0f} %)")
            continue
        pending = _PENDING_ACTIONS.get(problem)
        if pending and _file_table_short(problems):
            none.append(f"{problem} (no {pending[0]} while the file table is short: the check itself may have failed)")
            continue
        if problem == "docker_unreachable" and c.memory_pressure is not False:
            # Under memory pressure (or with memory unread) the restart never comes: say so, don't count toward it.
            none.append(problem + " (no Docker restart while memory is under pressure or unread)")
            continue
        if pending and consecutive.get(problem, 0) < pending[1]:
            waiting.append(f"{problem} pass {consecutive.get(problem, 0)} of {pending[1]} before {pending[0]}")
        else:
            none.append(problem)
    parts = []
    if waiting:
        parts.append("waiting: " + ", ".join(waiting))
    if none:
        parts.append("no safe action for " + ", ".join(none) + "; a person decides")
    return "; ".join(parts)

