"""W1147: a new machine joins a project through the board, with no code to copy and no second terminal.

The person opens "Add your first agent" on the board, which mints a join id (single-use, 30 minutes, bound to that
person and project, ask-only) and shows one copy line carrying it. On the machine, `pb connect` first reads what
the line is for (``project_join_info``: the kind and the project), then the device flow runs as for
`pb worker authorize --device`, but its public prompt goes to the board (``project_join_report``, a public call made
without a Card and keyed by the join id) instead of the terminal. The board shows "<machine> wants to join <project>." with
Approve, which opens Connection Hub's approval in place. Once the Hub confirms, the machine holds its own Card and
closes the join with it (`project.join.complete`, a governed call on that Card); enrollment and `listen` then
continue as today. A ``worker`` join makes the agent session's own Card; a ``resident`` join makes the machine's
resident Card for that project and completes naming the machine's host.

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
from typing import Any, Awaitable, Callable, Mapping

from ..contract.errors import DomainError

logger = logging.getLogger("project_board.relay.join")

# The two public calls a machine makes before it holds any Card (the board's public operations, POST, no Card).
JOIN_INFO_ROUTE = "project_join_info"
JOIN_REPORT_ROUTE = "project_join_report"
# The governed call the new Card makes (in the worker preset and the board's resident profile).
JOIN_COMPLETE_ACTION = "project.join.complete"
# W1174: a ``machine`` join is the person's machine joining the board itself, with no project.
JOIN_KINDS = ("worker", "resident", "machine")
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


def public_answer(body: Any, *, step: str, join: str = "-") -> dict[str, Any]:
    """The board's answer to a public join call. A refusal comes back with HTTP 200 and ``{ok: false, code, message,
    status}`` in the body, so it is read from the body, never from the HTTP status: raised as that DomainError and
    logged with its code. Anything that is neither is ``work_join_answer_invalid``."""

    if isinstance(body, dict) and body.get("ok") is True:
        return {key: value for key, value in body.items() if key != "ok"}
    if isinstance(body, dict) and body.get("ok") is False and str(body.get("code") or ""):
        code = str(body["code"])
        status = body.get("status")
        _log("refused", code, join, step=step)
        raise DomainError(code, str(body.get("message") or "The board refused this machine's request."),
                          status=int(status) if isinstance(status, int) and 400 <= status < 600 else 409)
    _log("refused", "work_join_answer_invalid", join, step=step)
    raise DomainError("work_join_answer_invalid", "The board's answer to this machine was not understood.", status=502)


@dataclass(frozen=True)
class JoinInfo:
    """What a copied line is for: ``worker`` adds an agent, ``resident`` connects a machine with no agent."""

    kind: str
    project_ref: str
    state: str = ""
    expires_at: str = ""


def join_info(body: Any, *, join: str = "-") -> JoinInfo:
    """The ``project_join_info`` answer, checked: a known kind and a project reference, else ``work_join_info_invalid``."""

    answer = public_answer(body, step="info", join=join)
    kind = str(answer.get("kind") or "")
    project = str(answer.get("project_ref") or "")
    # A machine joins the board, not a project: its line names no project.
    if kind not in JOIN_KINDS or (kind != "machine" and not project.startswith("work:project:")):
        _log("refused", "work_join_info_invalid", join, step="info")
        raise DomainError("work_join_info_invalid", "The board's answer about this line was not understood.", status=502)
    _log("read", "", join, step="info", kind=kind)
    return JoinInfo(kind=kind, project_ref=project, state=str(answer.get("state") or ""),
                    expires_at=str(answer.get("expires_at") or ""))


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


async def _removed_on_board(complete: Complete, join: str) -> bool:
    """Whether the board refuses this machine's held Card as removed: one registration with no join id, which closes
    nothing. Any other answer leaves the Card as it is."""

    try:
        await complete({"join_id": ""})
    except DomainError as exc:
        removed = _refusal_code(exc) == "work_machine_removed"
        _log("refused", _refusal_code(exc), join, step="card")
        return removed
    except Exception as exc:  # noqa: BLE001 - logged by code, the Card is kept
        _log("failed", _refusal_code(exc), join, step="card")
    return False


async def authorize_with_join(
    config_path: str | Path,
    *,
    profile_name: str = "",
    join_id: str,
    machine_label: str,
    report: Report,
    complete: Complete,
    wait_seconds: float = 600.0,
    authorize: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    out: Any = None,
    os_user: str | None = None,
    kind: str = "worker",
    project_ref: str = "",
    host_id: str = "",
    before_complete: Callable[[], Awaitable[Any]] | None = None,
    machine_slot: str = "",
    _replacing: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the device flow with its prompt on the board, then close the join with the new Card.

    ``report`` sends one payload to the public ``project_join_report`` without a Card (its answer through
    :func:`public_answer`); ``complete`` sends the completion to the governed ``project.join.complete`` with the Card
    this flow produced. Both are supplied by the caller (`pb connect`), so this module holds no transport and no
    credential. ``kind`` comes from ``project_join_info`` (:func:`join_info`): ``worker`` makes the agent session's
    Card in ``profile_name`` and completes with ``{join_id}``; ``resident`` makes this machine's resident Card for
    ``project_ref`` and completes with ``{join_id, host_id}``.

    ``before_complete`` runs after the approval and before the completion. A worker join needs it: the board answers
    a worker's completion only once the relay's first ``worker.publish`` with the new Card has made its worker row,
    so the caller waits there for that channel to attach. Its failure is logged (``step=attach``) and nothing completes.
    """

    join_value = checked_join_id(join_id)
    join = join_fingerprint(join_value)
    if kind not in JOIN_KINDS:
        _log("refused", "work_join_kind_invalid", join, step="line")
        raise DomainError("work_join_kind_invalid", "This line is for something this machine can't join.", status=400)
    resident = kind == "resident"
    machine = kind == "machine"
    if resident and (not str(project_ref).startswith("work:project:") or not str(host_id or "").strip()):
        _log("refused", "work_join_resident_incomplete", join, step="line")
        raise DomainError("work_join_resident_incomplete",
                          "A machine joins as a resident with its project and its host id.", status=400)
    if kind == "worker" and not str(profile_name or "").strip():
        _log("refused", "work_join_profile_missing", join, step="line")
        raise DomainError("work_join_profile_missing", "An agent joins with its own channel profile.", status=400)
    if authorize is None:
        from . import authorization
        if machine:
            from .machine import authorize_machine_profile as authorize
        else:
            authorize = (authorization.authorize_resident_profile if resident
                         else authorization.authorize_worker_profile)
    flow: asyncio.Task | None = None

    def stop_flow(_error: DomainError) -> None:
        if flow is not None and not flow.done():
            flow.cancel()

    presenter = JoinPresenter(join_id=join_value, machine_label=str(machine_label or "").strip(), report=report,
                              os_user=_os_user() if os_user is None else str(os_user), on_refused=stop_flow, out=out)
    _log("started", "", join, step="device", kind=kind)
    if resident:
        flow = asyncio.ensure_future(authorize(config_path, project_ref=str(project_ref), wait_seconds=wait_seconds,
                                               device=True, device_presenter=presenter))
    elif machine:
        # W1177: ``machine_slot`` is another person's own Card on a machine that already has one
        slot = {"slot_host": machine_slot} if machine_slot else {}
        flow = asyncio.ensure_future(authorize(config_path, wait_seconds=wait_seconds, device=True,
                                               device_presenter=presenter, **(_replacing or {}), **slot))
    else:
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
    if presenter.task is None and machine and not _replacing and not machine_slot and await _removed_on_board(complete, join):
        # W1174 walk: the board removed this machine, so the Card it still holds can't bring it back; it is
        # withdrawn and a new one is approved from the board, as the Remove dialog promises. Only after the board
        # itself refused that Card (claude-e-main): a working Card, someone else's on a shared account, is kept.
        _log("replacing", "work_machine_removed", join, step="device", kind=kind)
        return await authorize_with_join(
            config_path, join_id=join_value, machine_label=machine_label, report=report, complete=complete,
            kind=kind, project_ref=project_ref, host_id=host_id, profile_name=profile_name,
            wait_seconds=wait_seconds, authorize=authorize, before_complete=before_complete, os_user=os_user,
            out=out, _replacing={"replace_card": True})
    if presenter.task is None:
        # The Hub never asked for a code (an existing Card was reused): there was nothing to approve on the board.
        _log("refused", "work_join_not_prompted", join, step="device")
        raise DomainError("work_join_not_prompted",
                          "This machine already holds access, so nothing was asked on the board.", status=409)
    if before_complete is not None:
        try:
            await before_complete()
        except Exception as exc:  # noqa: BLE001
            _log("failed", str(getattr(exc, "code", "") or "work_join_attach_failed"), join, step="attach")
            raise
    try:
        await complete({"join_id": join_value, "host_id": str(host_id).strip()} if resident else {"join_id": join_value})
    except Exception as exc:  # noqa: BLE001
        code = _refusal_code(exc)
        _log("refused", code, join, step="complete")
        raise
    _log("joined", "", join, step="complete", machine=presenter.machine_label, kind=kind)
    return {**{k: v for k, v in result.items() if k != "join_id"}, "join": join, "joined": True, "kind": kind}
