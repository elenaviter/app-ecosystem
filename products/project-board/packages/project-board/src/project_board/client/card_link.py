"""A card link the owner starts from the board, carried out by the agent's relay (W1083).

The owner presses Add to project on the board and picks project B and a role. The board sends the agent a
``request`` control whose payload carries ``{"card_link": {link_id, project_ref, action}}``. The relay takes it, as it
takes a transcription notice (W1051): nothing reaches the agent's inbox and no session is needed.

- ``authorize``: the relay starts ``authorize_worker_profile(project_ref=B, device=True)`` with a device presenter
  that reports the RFC 8628 prompt to the board with ``project.worker.card_link.report`` (state ``prompted``). Only
  the public fields travel: the verification URI(s), the user code and the expiry. The device code never leaves
  this process. The owner approves on their own device; pb then runs ``card_ready`` and ``card_confirm`` as for a
  typed authorize (W1070), and the board moves the link to ``confirmed``. The owner's page makes the link itself
  (``attach_scoped_agent`` needs the owner's session, W1069).
- An expired code is reported ``expired``, any other refusal ``refused`` with its code.
- ``cancel``: the owner cancelled; the relay stops the authorization and forgets the project's profile if it had
  recorded one, so the Card is never linked.
- A relay that restarts while a link waits cannot resume the device poll: on start it reports each link it had taken
  as ``expired``, so the owner can ask again.

Each ``link_id`` runs at most once at a time (a repeated control is acknowledged without a second run).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from ..contract.errors import DomainError
from .io import atomic_write_json, read_json

LOG = logging.getLogger(__name__)

PAYLOAD_KEY = "card_link"
BOARD_SENDER = "control-plane"
REPORT_ACTION = "project.worker.card_link.report"
ACTIONS = ("authorize", "cancel")
EXPIRED_CODES = frozenset({"oauth_device_expired"})
_LINK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z")
_USER_CODE = re.compile(r"[A-Za-z0-9-]{1,32}\Z")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,95}\Z")
# The board answers these to a report or card_ready for a link it no longer holds open (W1083): stop and forget.
STOP_CODES = frozenset({"work_card_link_not_hub_link", "work_card_link_prompt_invalid", "work_card_link_closed"})
_PROJECT = re.compile(r"work:project:[A-Za-z0-9][A-Za-z0-9_.-]{0,199}\Z")
MAX_USER_CODE = 32

Report = Callable[[Mapping[str, Any]], Awaitable[Any]]
Authorize = Callable[..., Awaitable[Any]]  # authorize(project_ref=..., device_presenter=...)
Forget = Callable[[str], Any]              # forget(project_ref): remove a recorded project profile


@dataclass(frozen=True)
class CardLinkNotice:
    link_id: str
    project_ref: str
    action: str


def notice(item: Mapping[str, Any]) -> CardLinkNotice | None:
    """The card link a board control carries, or None when it is not one.

    A control that names a card link but is malformed raises, so the relay refuses it rather than delivering it
    to the agent's inbox as ordinary mail.
    """

    payload = item.get("payload")
    mail = payload.get("mail") if isinstance(payload, Mapping) else None
    inner = mail.get("payload") if isinstance(mail, Mapping) else None
    candidates = [value for value in (payload, inner) if isinstance(value, Mapping)]
    raw = next((value[PAYLOAD_KEY] for value in candidates if PAYLOAD_KEY in value), None)
    if raw is None:
        return None
    # Only the board starts a card link: a peer's mail carrying the key is refused, never run.
    senders = {str(item.get("sender") or "")} | (
        {str(mail.get("sender") or "")} if isinstance(mail, Mapping) and mail.get("sender") else set())
    if senders - {BOARD_SENDER} or BOARD_SENDER not in senders:
        raise DomainError("work_relay_card_link_not_from_board", "Only the board starts a card link.", status=403)
    if not isinstance(raw, Mapping):
        raise DomainError("work_relay_card_link_invalid", "The card link request is not an object.", status=422)
    link_id = str(raw.get("link_id") or "")
    project_ref = str(raw.get("project_ref") or "")
    action = str(raw.get("action") or "")
    if not _LINK_ID.match(link_id):
        raise DomainError("work_relay_card_link_invalid", "The card link names no valid link id.", status=422)
    if not _PROJECT.match(project_ref):
        raise DomainError("work_relay_card_link_invalid", "The card link names no valid project.", status=422)
    if action not in ACTIONS:
        raise DomainError("work_relay_card_link_invalid", "The card link action is authorize or cancel.",
                          status=422, details={"action": action[:40]})
    return CardLinkNotice(link_id=link_id, project_ref=project_ref, action=action)


def _safe_code(code: str) -> str:
    """A refusal code the board accepts (``[a-z][a-z0-9_]{0,95}``); anything else is the generic failure."""

    return code if _CODE.match(code or "") else "work_relay_card_link_failed"


def prompt_report(link_id: str, prompt: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """The public part of an RFC 8628 prompt, as the report payload; never the device code."""

    uri = str(getattr(prompt, "verification_uri", "") or "")
    complete = str(getattr(prompt, "verification_uri_complete", "") or "")
    user_code = str(getattr(prompt, "user_code", "") or "")
    expires_in = int(getattr(prompt, "expires_in", 0) or 0)
    if not uri.startswith("https://") or (complete and not complete.startswith("https://")):
        raise DomainError("work_relay_card_link_prompt_invalid", "The verification link is not https.", status=502)
    if not _USER_CODE.match(user_code):
        raise DomainError("work_relay_card_link_prompt_invalid", "The user code is missing or too long.", status=502)
    expires_at = (now or datetime.now(timezone.utc)) + timedelta(seconds=max(0, expires_in))
    report = {"link_id": link_id, "state": "prompted", "verification_uri": uri, "user_code": user_code,
              "expires_at": expires_at.isoformat(timespec="seconds").replace("+00:00", "Z")}
    if complete:
        report["verification_uri_complete"] = complete
    return report


class CardLinks:
    """One host channel's running card links: one task per ``link_id``, and the record a restart reads."""

    def __init__(self, state_path: Path | str) -> None:
        self.state_path = Path(state_path)
        self.tasks: dict[str, asyncio.Task] = {}

    # The links this relay has taken and not finished, kept on disk for the restart sweep.
    def _taken(self) -> dict[str, str]:
        value = read_json(self.state_path, required=False) or {}
        links = value.get("links") if isinstance(value, Mapping) else None
        return {str(k): str(v) for k, v in (links or {}).items()} if isinstance(links, Mapping) else {}

    def _write(self, links: Mapping[str, str]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.state_path, {"schema": "problem-board.card-links.v1", "links": dict(links)})

    def _take(self, link: CardLinkNotice) -> None:
        self._write({**self._taken(), link.link_id: link.project_ref})

    def _release(self, link_id: str) -> None:
        taken = self._taken()
        if taken.pop(link_id, None) is not None:
            self._write(taken)

    def start(self, link: CardLinkNotice, *, authorize: Authorize, report: Report, forget: Forget) -> str:
        """Start (or keep) the link's authorization; returns "started", "running" or "cancelled"."""

        if link.action == "cancel":
            task = self.tasks.pop(link.link_id, None)
            if task is not None and not task.done():
                task.cancel()
            self._release(link.link_id)
            try:
                forget(link.project_ref)
            except Exception:  # noqa: BLE001 - nothing to forget is fine
                LOG.debug("card link cancel: no project profile to forget", exc_info=True)
            return "cancelled"
        running = self.tasks.get(link.link_id)
        if running is not None and not running.done():
            return "running"
        # A new request for the same project replaces an older one still waiting (single-use): the old prompt
        # stops polling and is never confirmed.
        taken = self._taken()
        for other_id, other_project in list(taken.items()):
            if other_id != link.link_id and other_project == link.project_ref:
                task = self.tasks.pop(other_id, None)
                if task is not None and not task.done():
                    task.cancel()
                self._release(other_id)
        self._take(link)
        self.tasks[link.link_id] = asyncio.get_running_loop().create_task(
            self._run(link, authorize=authorize, report=report, forget=forget))
        return "started"

    async def _run(self, link: CardLinkNotice, *, authorize: Authorize, report: Report, forget: Forget) -> None:
        loop = asyncio.get_running_loop()
        me = asyncio.current_task()
        pending: list[asyncio.Task] = []
        stopped: list[str] = []

        def stop(code: str) -> None:
            # The board no longer holds this link open: stop the device poll; nothing more is reported.
            if not stopped:
                stopped.append(code)
                if me is not None:
                    me.cancel()

        async def guarded(payload: Mapping[str, Any]) -> Any:
            try:
                return await report(payload)
            except DomainError as refused:
                if refused.code in STOP_CODES:
                    stop(refused.code)
                    return None
                raise

        def present(prompt: Any) -> None:
            # Called inside the authorization, before it polls; the report goes out at once.
            try:
                pending.append(loop.create_task(guarded(prompt_report(link.link_id, prompt))))
            except DomainError as refused:
                pending.append(loop.create_task(guarded({"link_id": link.link_id, "state": "refused",
                                                         "code": refused.code})))
                raise

        async def drain() -> None:
            # The prompt goes out before any end state, so the board never sees "expired" before "prompted".
            while pending:
                task = pending.pop(0)
                try:
                    await task
                except Exception:  # noqa: BLE001 - a lost report leaves the link for its expiry
                    LOG.warning("card link report not delivered link=%s", link.link_id)

        end: dict[str, Any] | None = None
        try:
            await authorize(project_ref=link.project_ref, device_presenter=present, card_link_id=link.link_id)
        except asyncio.CancelledError:
            for task in pending:
                task.cancel()
            if not stopped:
                if self.tasks.get(link.link_id) is me:
                    self.tasks.pop(link.link_id, None)
                raise
        except DomainError as exc:
            if exc.code in STOP_CODES:
                stop(exc.code)  # card_ready for a link the board closed
            else:
                state = "expired" if exc.code in EXPIRED_CODES else "refused"
                end = {"link_id": link.link_id, "state": state,
                       **({"code": _safe_code(exc.code)} if state == "refused" else {})}
        except Exception as exc:  # noqa: BLE001 - the board must hear the end, never the text
            end = {"link_id": link.link_id, "state": "refused",
                   "code": _safe_code(str(getattr(exc, "code", "") or ""))}
        try:
            if not stopped:
                await drain()
                if end is not None and not stopped:
                    await guarded(end)
        except Exception:  # noqa: BLE001 - a lost end report leaves the link for its expiry
            LOG.warning("card link end not reported link=%s", link.link_id)
        finally:
            if stopped:
                try:
                    forget(link.project_ref)
                except Exception:  # noqa: BLE001 - nothing recorded yet is fine
                    LOG.debug("card link stop: no project profile to forget", exc_info=True)
                LOG.info("card link stopped by the board link=%s code=%s", link.link_id, stopped[0])
            if self.tasks.get(link.link_id) is me:
                self.tasks.pop(link.link_id, None)
            self._release(link.link_id)

    async def sweep_after_restart(self, report: Report) -> list[str]:
        """Report every link this relay had taken before it stopped as expired; the device poll cannot resume."""

        taken = self._taken()
        reported: list[str] = []
        for link_id in sorted(taken):
            if link_id in self.tasks:
                continue
            try:
                await report({"link_id": link_id, "state": "expired"})
                reported.append(link_id)
            except Exception:  # noqa: BLE001 - try again on the next start
                LOG.warning("card link expiry not reported link=%s", link_id)
                continue
            self._release(link_id)
        return reported


__all__ = ["ACTIONS", "PAYLOAD_KEY", "REPORT_ACTION", "CardLinkNotice", "CardLinks", "notice", "prompt_report"]
