"""W1233: an agent's read of the team asks this machine's relay for it afresh.

The coordinator, 8 Dec 2026: "(ii-b), N = 5 min, on the condition that the relay asks fresh on every agent read of the
team (pb worker context, routing), so no agent acts on a stale team". A relay asks the board for the team at most every
five minutes (TEAM_REFRESH_SECONDS); an agent's read writes a request the relay answers on its next heartbeat, which the
wake below makes immediate, and waits a bounded time for it. Routing reads the mail directory, which every heartbeat
still carries, so it needs no wait.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from .local_wake import notify_relay_outbox

logger = logging.getLogger(__name__)

# How long an agent's read waits for its relay's fresh team before it reads the team the relay holds.
TEAM_REFRESH_WAIT_SECONDS = 8.0


def fresh_project_team(
    field: Any,
    project_id: str,
    *,
    wait_seconds: float = TEAM_REFRESH_WAIT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[dict[str, Any]], bool]:
    """(the team, whether the relay answered with a fresh one in time). Never raises for the refresh itself."""

    try:
        request_id = field.request_team_refresh(project_id)
    except Exception as exc:  # noqa: BLE001 - the read still answers, from the team the relay holds
        logger.warning("Problem Board team refresh outcome=failed code=team_refresh_request_failed step=request "
                       "project=%s error=%s", project_id, type(exc).__name__)
        return field.read_project_team(project_id), False
    if not notify_relay_outbox(field.control.parent):   # the relay polls every channel now: the heartbeat is immediate
        # No relay listening on this machine: nothing can answer, so read the team it last held, without waiting.
        logger.info("Problem Board team refresh outcome=skipped code=team_refresh_no_relay step=wake project=%s",
                    project_id)
        return field.read_project_team(project_id), False
    deadline = clock() + max(0.0, wait_seconds)
    while True:
        if field.team_refresh_answered(project_id, request_id):
            return field.read_project_team(project_id), True
        if clock() >= deadline:
            logger.warning("Problem Board team refresh outcome=timed_out code=team_refresh_not_answered step=wait "
                           "project=%s waited_seconds=%s", project_id, wait_seconds)
            return field.read_project_team(project_id), False
        sleep(0.2)


__all__ = ["TEAM_REFRESH_WAIT_SECONDS", "fresh_project_team"]
