"""The dev-main watch's decision: checks and history in, one verdict and at most one safe action out.

Pure and deterministic, so every rule is tested without a running KDCube. The runner (``run.py``) gathers the checks,
calls ``decide`` and performs the action; this module never touches a process, a file or the network.

Two safe actions (the operator's 2026-12-04 directive; agreed by both projects on 2026-12-04):
- ``kdcube_start``       the engine answers but the referent stack's app containers have not been running for
                         three consecutive passes;
- ``docker_restart``     the Docker engine or its VM has not answered for three consecutive passes (W129: the operator
                         answered "yes"; the conditions both projects agreed: no window lock, stale ones included,
                         three consecutive failed passes, and an alert before and after the restart).
Memory pressure blocks the Docker restart and alerts instead (Quickstart's "Docker hung under memory pressure": on 2-3
Dec a restart did not relieve an fseventsd and swap hang; a person restarts fseventsd). Redis pool exhaustion and a
board that does not answer alert only. Never a refresh, a rollback, a prune, a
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
DISK_WARN_GB = 20.0
# Docker's own disk (on Docker Desktop the VM's fixed-size disk): the free space a refresh needs before it starts, the
# runtime profile's pre-refresh gate, in decimal GB (a package refresh peaked at about 10.7 GB on 2026-12-06, and the
# gate keeps the bottom of such a build above the 3 GB roll-back line).
VM_DISK_WARN_GB = 14.0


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
    window_process: bool = False            # a kdcube / docker compose / docker build process is running
    pool_exhaustion: bool = False           # "Too many connections" in chat-ingress, last 2 minutes
    cert_days_left: Optional[float] = None  # the nearer of the vault server and client certificates
    disk_free_gb: Optional[float] = None
    vm_disk_free_gb: Optional[float] = None # Docker's own disk, read inside chat-proc; None: not readable
    memory_pressure: Optional[bool] = False # swap >= 90 %, fseventsd >= 2 GB resident, or kernel level warning+; None: unread
    memory_readings: tuple = ()             # e.g. ("swap_used_pct=92", "fseventsd_mb=7100", "free_mb=50", "pressure_level=4")


@dataclass(frozen=True)
class State:
    """What the watch remembers between passes (persisted as allow-listed JSON by the runner)."""
    incident_id: Optional[str] = None
    incident_opened_at: Optional[float] = None
    consecutive: dict = field(default_factory=dict)   # problem code -> consecutive passes seen
    attempts: int = 0                                 # safe actions tried in this incident
    last_action: Optional[str] = None
    last_action_at: Optional[float] = None
    handed_off: bool = False                          # stopped acting; a person has the diagnosis


@dataclass(frozen=True)
class Decision:
    verdict: str                     # "ok", "warn", "incident", "handed_off", "window"
    problems: tuple = ()             # codes, most severe first
    warnings: tuple = ()             # codes that never trigger an action
    action: Optional[str] = None
    reason: str = ""
    state: State = field(default_factory=State)


def problems_of(c: Checks) -> list[str]:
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
    if c.cert_days_left is not None and c.cert_days_left <= CERT_CRIT_DAYS:
        found.append("vault_cert_critical")
    return found


def warnings_of(c: Checks) -> list[str]:
    found = []
    if c.cert_days_left is not None and CERT_CRIT_DAYS < c.cert_days_left <= CERT_WARN_DAYS:
        found.append("vault_cert_expiring")
    if c.disk_free_gb is not None and c.disk_free_gb < DISK_WARN_GB:
        found.append("disk_low")
    if c.vm_disk_free_gb is not None and c.vm_disk_free_gb < VM_DISK_WARN_GB:
        found.append("vm_disk_low")
    return found


def _action_for(problem: str, c: Checks, consecutive: dict) -> Optional[str]:
    if problem == "stack_down" and consecutive.get(problem, 0) >= STACK_DOWN_PASSES:
        return "kdcube_start"
    if problem == "docker_unreachable" and consecutive.get(problem, 0) >= DOCKER_DOWN_PASSES:
        # Memory first (Quickstart's condition 1): under memory pressure, or with memory unread, alert, never restart.
        return "docker_restart" if c.memory_pressure is False else None
    return None   # service_unhealthy, redis_pool_exhausted, board_down, vault_cert_critical: alert, a person decides


def decide(c: Checks, s: State, *, window_open: bool = False) -> Decision:
    problems = problems_of(c)
    warnings = warnings_of(c)
    consecutive = {p: s.consecutive.get(p, 0) + 1 for p in problems}

    if not problems:
        # Recovered (or never broken): close any incident and forget its counters.
        return Decision("warn" if warnings else "ok", (), tuple(warnings), None,
                        "recovered" if s.incident_id else "", State())

    incident_id = s.incident_id or f"devmain-{int(c.observed_at)}"
    opened = s.incident_opened_at or c.observed_at
    base = replace(s, incident_id=incident_id, incident_opened_at=opened, consecutive=consecutive)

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

    if ("docker_unreachable" in problems and consecutive.get("docker_unreachable", 0) >= DOCKER_DOWN_PASSES
            and c.memory_pressure is not False):
        readings = ", ".join(c.memory_readings) or "memory could not be read"
        return Decision("incident", tuple(problems), tuple(warnings), None,
                        f"memory pressure ({readings}): Docker Desktop is not restarted; a person restarts fseventsd "
                        "(Quickstart, Docker hung under memory pressure)", base)

    for problem in problems:
        action = _action_for(problem, c, consecutive)
        if action is None:
            continue
        if s.last_action_at is not None and c.observed_at - s.last_action_at < ACTION_COOLDOWN_SECONDS:
            return Decision("incident", tuple(problems), tuple(warnings), None,
                            f"{s.last_action} ran {int(c.observed_at - s.last_action_at)} s ago; cooling down", base)
        if s.attempts >= MAX_ATTEMPTS_PER_INCIDENT:
            handed = replace(base, handed_off=True)
            return Decision("handed_off", tuple(problems), tuple(warnings), None,
                            f"{s.attempts} safe actions did not recover {problem}; handing to a person", handed)
        acted = replace(base, attempts=s.attempts + 1, last_action=action, last_action_at=c.observed_at)
        return Decision("incident", tuple(problems), tuple(warnings), action, f"{problem} -> {action}", acted)

    return Decision("incident", tuple(problems), tuple(warnings), None, _no_action_reason(problems, consecutive, c), base)


# The safe action each problem may get, and how many consecutive passes it needs first.
_PENDING_ACTIONS = {
    "stack_down": ("kdcube_start", STACK_DOWN_PASSES),
    "docker_unreachable": ("docker_restart", DOCKER_DOWN_PASSES),
}


def _no_action_reason(problems: list[str], consecutive: dict, c: Checks) -> str:
    """Why no action ran this pass, per problem. A problem with a safe action that has not yet had its run of
    passes is waiting, not without an action: "no safe action" there read as a dead end in the 4 Dec record
    (one docker_unreachable pass between two window locks)."""
    waiting, none = [], []
    for problem in problems:
        pending = _PENDING_ACTIONS.get(problem)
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
