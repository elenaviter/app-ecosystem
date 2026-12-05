"""W1147: a new machine joins a project through the board, with no code to copy and no second terminal.

The person opens "Add your first agent" on the board, which mints a join id (single-use, 30 minutes, bound to that
person and project, ask-only) and shows one copy line carrying it. On the machine, the device flow runs as for
`pb worker authorize --device`, but its public prompt goes to the board (`project.join.report`, reached without a
Card and keyed by the join id) instead of the terminal. The board shows "<machine> wants to join <project>." with
Approve, which opens Connection Hub's approval in place. Once the Hub confirms, the machine holds its own Card and
closes the join with it (`project.join.complete`); enrollment and `listen` then continue as today.

The join id grants nothing by itself, and is never printed or logged here: log lines carry a short hash of it.
The device code never leaves this process; only the public user code, the Hub's device page and the expiry go to
the board, and the board builds the direct link itself. The report also names the machine and its local login name,
so the approver recognises their own machine before pressing Approve.
"""

from __future__ import annotations

import asyncio
import getpass
import hashlib
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..contract.errors import DomainError

logger = logging.getLogger("project_board.relay.join")

JOIN_REPORT_ACTION = "project.join.report"
JOIN_COMPLETE_ACTION = "project.join.complete"
JOIN_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{24,64}$")  # the board mints secrets.token_urlsafe(24): 32 characters
WAITING_LINE = "Waiting for approval on the board…"

Report = Callable[[dict[str, Any]], Awaitable[Any]]
Complete = Callable[[dict[str, Any]], Awaitable[Any]]


def join_fingerprint(join_id: str) -> str:
    """The short hash that stands for a join id in logs and results; the id itself is never written."""

    return hashlib.sha256(str(join_id).encode("utf-8")).hexdigest()[:10]


def checked_join_id(join_id: str) -> str:
    value = str(join_id or "").strip()
    if not JOIN_ID_PATTERN.fullmatch(value):
        logger.warning("Problem Board join outcome=refused code=work_join_id_invalid step=line")
        raise DomainError("work_join_id_invalid",
                          "This line is not complete. Copy the whole line from the board again.", status=400)
    return value


def _log(outcome: str, code: str, join: str, **fields: Any) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items())
    (logger.info if not code else logger.warning)(
        "Problem Board join outcome=%s code=%s join=%s%s", outcome, code or "-", join, extra)


def _os_user() -> str:
    """The local login name, shown to the approver next to the machine name so they recognise their own machine."""

    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name is shown as empty, never invented
        return ""


def _expires_at(expires_in: int) -> str:
    moment = datetime.now(timezone.utc) + timedelta(seconds=max(expires_in, 0))
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _refusal_code(exc: BaseException) -> str:
    return str(getattr(exc, "code", "") or "work_join_report_failed")


@dataclass
class JoinPresenter:
    """The device flow's presenter: sends the public prompt to the board and shows only a waiting line here.

    A device presenter is called synchronously from inside the flow, so the report runs as a task. When the board
    refuses it, the person never sees an Approve, so the flow is ended at once (``on_refused``) instead of waiting
    out the Hub's expiry.
    """

    join_id: str
    machine_label: str
    report: Report
    os_user: str = ""
    on_refused: Callable[[DomainError], None] = lambda _error: None
    out: Any = None
    task: asyncio.Task | None = field(default=None, init=False)
    refusal: DomainError | None = field(default=None, init=False)

    def __call__(self, prompt: Any) -> None:
        if self.task is not None:
            # One prompt per join id: a second code would be refused by the board (work_join_already_prompted).
            _log("ignored", "work_join_already_prompted", join_fingerprint(self.join_id), step="prompt")
            return
        payload = {
            "join_id": self.join_id,
            "machine_label": self.machine_label,
            "os_user": self.os_user,
            "user_code": str(getattr(prompt, "user_code", "") or ""),
            "verification_uri": str(getattr(prompt, "verification_uri", "") or ""),
            "expires_at": _expires_at(int(getattr(prompt, "expires_in", 0) or 0)),
        }
        self.task = asyncio.get_running_loop().create_task(self._send(payload))
        out = self.out or sys.stderr
        out.write(WAITING_LINE + "\n")
        out.flush()

    async def _send(self, payload: dict[str, Any]) -> None:
        join = join_fingerprint(self.join_id)
        try:
            await self.report(payload)
        except Exception as exc:  # noqa: BLE001 - every refusal ends the flow with its code
            code = _refusal_code(exc)
            message = (str(exc) if isinstance(exc, DomainError) else "") or \
                "The board did not take this machine's request. Copy the line from the board again."
            self.refusal = DomainError(code, message, status=int(getattr(exc, "status", 0) or 409))
            _log("refused", code, join, step="report")
            self.on_refused(self.refusal)
            return
        _log("prompted", "", join, step="report", machine=self.machine_label)

    async def reported(self) -> None:
        if self.task is not None:
            await self.task
        if self.refusal is not None:
            raise self.refusal


async def authorize_with_join(
    config_path: str | Path,
    *,
    profile_name: str,
    join_id: str,
    machine_label: str,
    report: Report,
    complete: Complete,
    wait_seconds: float = 600.0,
    authorize: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    out: Any = None,
    os_user: str | None = None,
) -> dict[str, Any]:
    """Run the device flow with its prompt on the board, then close the join with the new Card.

    ``report`` sends one payload to ``project.join.report`` without a Card; ``complete`` sends ``{"join_id"}`` to
    ``project.join.complete`` with the Card this flow produced. Both are supplied by the caller (`pb connect`), so
    this module holds no transport and no credential.
    """

    join_value = checked_join_id(join_id)
    join = join_fingerprint(join_value)
    if authorize is None:
        from . import authorization
        authorize = authorization.authorize_worker_profile
    flow: asyncio.Task | None = None

    def stop_flow(_error: DomainError) -> None:
        if flow is not None and not flow.done():
            flow.cancel()

    presenter = JoinPresenter(join_id=join_value, machine_label=str(machine_label or "").strip(), report=report,
                              os_user=_os_user() if os_user is None else str(os_user), on_refused=stop_flow, out=out)
    _log("started", "", join, step="device")
    flow = asyncio.ensure_future(authorize(config_path, profile_name=profile_name, wait_seconds=wait_seconds,
                                           device=True, device_presenter=presenter))
    try:
        result = await flow
    except asyncio.CancelledError:
        if presenter.refusal is None:
            raise
        await presenter.reported()   # raises the board's refusal, already logged
        raise
    except DomainError as exc:
        _log("failed", exc.code, join, step="device")
        raise
    await presenter.reported()
    if presenter.task is None:
        # The Hub never asked for a code (an existing Card was reused): there was nothing to approve on the board.
        _log("refused", "work_join_not_prompted", join, step="device")
        raise DomainError("work_join_not_prompted",
                          "This machine already holds access, so nothing was asked on the board.", status=409)
    try:
        await complete({"join_id": join_value})
    except Exception as exc:  # noqa: BLE001
        code = _refusal_code(exc)
        _log("refused", code, join, step="complete")
        raise
    _log("joined", "", join, step="complete", machine=presenter.machine_label)
    return {**{k: v for k, v in result.items() if k != "join_id"}, "join": join, "joined": True}
