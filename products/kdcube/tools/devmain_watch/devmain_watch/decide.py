"""The dev-main watch's decision: checks and history in, one verdict and at most one safe action out.

Pure and deterministic, so every rule is tested without a running KDCube. The runner (``run.py``) gathers the checks,
calls ``decide`` and performs the action; this module never touches a process, a file or the network.

Safe actions only (the operator's 2026-12-04 directive; project environment, "What runs where"):
- ``docker_restart``     the Docker engine or its VM does not answer for two consecutive passes;
- ``kdcube_start``       the engine answers but the referent stack's app containers are not running;
- ``ingress_restart``    chat-ingress logs Redis pool exhaustion on two consecutive passes;
- ``relay_kickstart``    the stack is healthy, the board does not answer and the relay channel sits in backoff.
Never a refresh, a rollback, a prune, a descriptor or a Card change: those stay runtime windows agreed with Quickstart.
Nothing runs while an announced runtime window holds the window lock.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Optional

ACTIONS = ("docker_restart", "kdcube_start", "ingress_restart", "relay_kickstart")
ACTION_COOLDOWN_SECONDS = 15 * 60
MAX_ATTEMPTS_PER_INCIDENT = 3
CERT_WARN_DAYS = 30
CERT_CRIT_DAYS = 7
DISK_WARN_GB = 20.0


@dataclass(frozen=True)
class Checks:
    """One pass of read-only observations. ``None`` means the check could not be made."""
    observed_at: float
    engine_answers: bool
    vm_network_hung: bool = False           # backend log: virtio_net TX timeout / no route to host
    app_containers_running: bool = True     # chat-proc, chat-ingress, metrics, web-proxy up
    chat_proc_healthy: bool = True
    secrets_healthy: bool = True
    board_answers: bool = True
    relay_in_backoff: bool = False
    pool_exhaustion: bool = False           # "Too many connections" in chat-ingress, last 2 minutes
    cert_days_left: Optional[float] = None  # the nearer of the vault server and client certificates
    disk_free_gb: Optional[float] = None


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
    else:
        if not c.app_containers_running:
            found.append("stack_down")
        elif not c.chat_proc_healthy or not c.secrets_healthy:
            found.append("service_unhealthy")
        if c.pool_exhaustion:
            found.append("redis_pool_exhausted")
        if not c.board_answers:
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
    return found


def _action_for(problem: str, c: Checks, consecutive: dict) -> Optional[str]:
    if problem == "docker_unreachable" and consecutive.get(problem, 0) >= 2:
        return "docker_restart"
    if problem == "stack_down":
        return "kdcube_start"
    if problem == "redis_pool_exhausted" and consecutive.get(problem, 0) >= 2:
        return "ingress_restart"
    if (problem == "board_down" and c.relay_in_backoff and c.app_containers_running
            and c.chat_proc_healthy and c.secrets_healthy):
        return "relay_kickstart"
    return None   # service_unhealthy, vault_cert_critical and a board_down without backoff go to a person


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

    if window_open:
        return Decision("window", tuple(problems), tuple(warnings), None,
                        "an announced runtime window holds the lock; observing only", base)
    if s.handed_off:
        return Decision("handed_off", tuple(problems), tuple(warnings), None,
                        "stopped after repeated failure; a person has the diagnosis", base)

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

    return Decision("incident", tuple(problems), tuple(warnings), None,
                    "no safe action for " + ", ".join(problems) + "; a person decides", base)
