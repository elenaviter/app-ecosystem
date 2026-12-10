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
RESIDENT_PUSH_EVENT = "project.resident.link.v1"
WORKER_EVENT_SCHEMA = "problem_board.worker.event.v1"
# The board stores its own notices with sender_kind "service" and sender_worker_name "control-plane" (no worker
# can hold that name); the kind is what a worker's mail can never carry.
BOARD_SENDER_NAMES = frozenset({"", "control-plane"})
REPORT_ACTION = "project.worker.card_link.report"
ACTIONS = ("authorize", "cancel")
# W1082: the board starts a machine's PM Center resident the same way; ``release`` ends serving on a host the board
# moved PM Center away from. ``stand_in`` (W1146) asks an approved stand-by machine to register now, because the chosen
# machine is off and the person allowed another to take over. A resident link names the host, never a worker.
KINDS = ("agent", "resident")
RESIDENT_ACTIONS = ("authorize", "cancel", "release", "stand_in")
_HOST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
EXPIRED_CODES = frozenset({"oauth_device_expired"})
_LINK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z")
_USER_CODE = re.compile(r"[A-Za-z0-9-]{1,32}\Z")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,95}\Z")
# A replacement refused because an earlier link's unscoped Card cleanup is still pending (the Hub is failing).
CLEANUP_PENDING = "work_relay_card_link_cleanup_pending"
# A lost Data Bus outcome (ProblemBoardMcpClient: DomainError status 504): resent once under the same identity.
UNKNOWN_STATUS = 504
# The board answers these to a report or card_ready for a link it no longer holds open (W1083): stop and forget.
STOP_CODES = frozenset({"work_card_link_not_hub_link", "work_card_link_prompt_invalid", "work_card_link_closed"})
_PROJECT = re.compile(r"work:project:[A-Za-z0-9][A-Za-z0-9_.-]{0,199}\Z")
MAX_USER_CODE = 32

Report = Callable[[Mapping[str, Any]], Awaitable[Any]]
Authorize = Callable[..., Awaitable[Any]]  # authorize(project_ref=..., device_presenter=...)
Discard = Callable[..., Awaitable[Any]]    # discard(project_ref, access_id="", since=""): end this link's project Card


@dataclass(frozen=True)
class CardLinkNotice:
    link_id: str
    project_ref: str
    action: str
    kind: str = "agent"
    host_id: str = ""


def resident_push_notice(event: Mapping[str, Any]) -> CardLinkNotice | None:
    """A board push to this project's resident Card, checked against its outer refs before it can act."""

    data = event.get("data") if isinstance(event.get("data"), Mapping) else event
    if not isinstance(data, Mapping) or data.get("kind") != RESIDENT_PUSH_EVENT:
        return None
    if (event.get("type") != WORKER_EVENT_SCHEMA or data.get("schema") != WORKER_EVENT_SCHEMA
            or not isinstance(data.get("refs"), Mapping) or not isinstance(data.get("payload"), Mapping)):
        raise DomainError("work_relay_card_link_invalid", "The resident link push is malformed.", status=422)
    raw = data["payload"].get(PAYLOAD_KEY)
    link = parse_link(raw)
    refs = data["refs"]
    if (link.kind != "resident" or refs.get("link_id") != link.link_id
            or refs.get("project_ref") != link.project_ref or refs.get("action") != link.action):
        raise DomainError("work_relay_card_link_invalid", "The resident link push does not match its refs.",
                          status=422)
    return link


def notice(item: Mapping[str, Any]) -> CardLinkNotice | None:
    """The card link a board control carries, or None when it is not one.

    The board sends it as its own quiet notice (W1051's path): a ``mail`` control whose ``sender_identity`` is the
    service itself (``kind`` "service", worker name "control-plane"), carrying ``mail.kind`` "update" and
    ``mail.payload["card_link"]``. The display ``sender`` is not trusted: the board fills it with "control-plane"
    for any sender without a worker name (review P1). A control that carries the key anywhere but does not come
    from the board this way is refused, never run; a malformed card link (null included) is refused too, rather
    than delivered to the inbox as mail.
    """

    payload = item.get("payload")
    mail = payload.get("mail") if isinstance(payload, Mapping) else None
    inner = mail.get("payload") if isinstance(mail, Mapping) else None
    carriers = [value for value in (payload, inner) if isinstance(value, Mapping)]
    if not any(PAYLOAD_KEY in value for value in carriers):
        return None
    identity = item.get("sender_identity")
    from_board = (
        str(item.get("kind") or "") == "mail"
        and isinstance(identity, Mapping)
        and str(identity.get("kind") or "") == "service"
        and str(identity.get("worker_name") or "") in BOARD_SENDER_NAMES
        and isinstance(mail, Mapping)
        and str(mail.get("kind") or "") == "update"
        and isinstance(inner, Mapping)
        and PAYLOAD_KEY in inner
    )
    if not from_board:
        raise DomainError("work_relay_card_link_not_from_board", "Only the board starts a card link.", status=403)
    return parse_link(inner[PAYLOAD_KEY])


def parse_link(raw: Any) -> CardLinkNotice:
    """The validated link shape shared by an agent control and a resident Card push."""

    if not isinstance(raw, Mapping):
        raise DomainError("work_relay_card_link_invalid", "The card link request is not an object.", status=422)
    link_id = str(raw.get("link_id") or "")
    project_ref = str(raw.get("project_ref") or "")
    action = str(raw.get("action") or "")
    if not _LINK_ID.match(link_id):
        raise DomainError("work_relay_card_link_invalid", "The card link names no valid link id.", status=422)
    if not _PROJECT.match(project_ref):
        raise DomainError("work_relay_card_link_invalid", "The card link names no valid project.", status=422)
    kind = str(raw.get("kind") or "agent")
    if kind not in KINDS:
        raise DomainError("work_relay_card_link_invalid", "The card link kind is agent or resident.",
                          status=422, details={"kind": kind[:40]})
    if kind == "resident":
        host_id = str(raw.get("host_id") or "")
        if action not in RESIDENT_ACTIONS:
            raise DomainError("work_relay_card_link_invalid", "A resident link's action is authorize, cancel, "
                              "release or stand_in.", status=422, details={"action": action[:40]})
        if not _HOST_ID.match(host_id):
            raise DomainError("work_relay_card_link_invalid", "A resident link names no valid host.", status=422)
        return CardLinkNotice(link_id=link_id, project_ref=project_ref, action=action, kind=kind, host_id=host_id)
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


ENDED_KEEP = 50                 # ended links kept, so a redelivered control never runs one again
ENDED_KEEP_SECONDS = 24 * 3600
CLEANUP_RETRY_SECONDS = (0.0, 5.0, 30.0)   # in-process attempts; a cleanup still pending resumes on restart


class CardLinks:
    """One host channel's card links: one task per ``link_id``, and a record that survives a restart.

    The record holds every running link and, bounded, the links that ended, so a control redelivered after a lost
    acknowledgement is answered from the record instead of starting the same link again (review P1). Every action
    is scoped to its own link: a cancel of an ended or unknown link changes nothing, and a link's cleanup ends only
    the pending project Card that link took (``discard``), never a newer link's or a confirmed one's.
    """

    def __init__(self, state_path: Path | str, *, clock: Callable[[], datetime] | None = None) -> None:
        self.state_path = Path(state_path)
        self.tasks: dict[str, asyncio.Task] = {}
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # --- the record --------------------------------------------------------------------------------------------
    def _records(self) -> dict[str, dict[str, Any]]:
        value = read_json(self.state_path, required=False) or {}
        links = value.get("links") if isinstance(value, Mapping) else None
        records: dict[str, dict[str, Any]] = {}
        for link_id, row in (links or {}).items() if isinstance(links, Mapping) else ():
            if isinstance(row, Mapping):
                records[str(link_id)] = dict(row)
            elif isinstance(row, str):   # the first record shape: {link_id: project_ref}, all running
                records[str(link_id)] = {"project_ref": row, "state": "running"}
        return records

    def _write(self, records: Mapping[str, Mapping[str, Any]]) -> None:
        now = self._clock()
        ended = sorted(((k, v) for k, v in records.items() if v.get("state") == "ended"),
                       key=lambda kv: str(kv[1].get("ended_at") or ""), reverse=True)
        keep = {k for k, v in ended[:ENDED_KEEP]
                if (now - (_parse(v.get("ended_at")) or now)).total_seconds() <= ENDED_KEEP_SECONDS}
        kept = {k: dict(v) for k, v in records.items() if v.get("state") != "ended" or k in keep}
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.state_path, {"schema": "problem-board.card-links.v2", "links": kept})

    def _set(self, link_id: str, **fields: Any) -> None:
        records = self._records()
        records[link_id] = {**records.get(link_id, {}), **fields}
        self._write(records)

    def _end(self, link_id: str, outcome: str) -> None:
        self._set(link_id, state="ended", outcome=outcome,
                  ended_at=self._clock().isoformat(timespec="seconds").replace("+00:00", "Z"))

    def _taken(self) -> dict[str, str]:
        """Running links and their project (the restart sweep's input)."""
        return {k: str(v.get("project_ref") or "") for k, v in self._records().items() if v.get("state") == "running"}

    def _pending_cleanups(self) -> dict[str, dict[str, Any]]:
        """Links whose Card cleanup has not been confirmed yet, with the exact access id it is fenced on."""
        return {k: v for k, v in self._records().items() if v.get("state") == "cleanup"}

    def _begin_cleanup(self, link_id: str, project_ref: str, *, access_id: str, outcome: str) -> None:
        # Durable first: a stop after this line leaves the cleanup to the restart sweep, never forgotten.
        self._set(link_id, project_ref=project_ref, state="cleanup", outcome=outcome, access_id=access_id)

    async def _cleanup(self, link_id: str, project_ref: str, *, access_id: str, outcome: str,
                       discard: Discard) -> bool:
        """End this link's Card, fenced on ``access_id`` inside discard itself; True once that is settled (removed,
        or a different or absent Card found). A failure is retried; still failing leaves it pending for restart."""

        for delay in CLEANUP_RETRY_SECONDS:
            if delay:
                await asyncio.sleep(delay)
            # W1140: a cleanup without an access id is fenced on when this link began; a record from before that
            # field existed has none, and its cleanup then ends nothing (a Card it cannot prove is its own is kept).
            since = str(self._records().get(link_id, {}).get("started_at") or "")
            try:
                await discard(project_ref, access_id=access_id, since=since)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a temporary Hub or store error: try again
                LOG.warning("card link cleanup failed link=%s; will retry", link_id, exc_info=True)
                continue
            self._end(link_id, outcome)
            return True
        LOG.warning("card link cleanup still pending link=%s; it resumes on the next start", link_id)
        return False

    # --- actions -----------------------------------------------------------------------------------------------
    def start(self, link: CardLinkNotice, *, authorize: Authorize, report: Report, discard: Discard) -> str:
        """Start, keep or cancel a link: "started", "running", "done" (it ended already), "cancelled" or "ignored"."""

        records = self._records()
        record = records.get(link.link_id)
        running = self.tasks.get(link.link_id)
        if link.action == "cancel":
            if record is not None and record.get("state") == "cleanup":
                # Its cleanup is pending: never cancel it; resume it when nothing runs it now.
                if running is None or running.done():
                    self._track_cleanup(link.link_id, str(record.get("project_ref") or link.project_ref),
                                        access_id=str(record.get("access_id") or ""),
                                        outcome=str(record.get("outcome") or "cancelled"), discard=discard,
                                        begin=False)
                return "cancelled"
            if running is not None and not running.done():
                running.cancel()   # its own cleanup runs in _run
                return "cancelled"
            if record is not None and record.get("state") == "running":
                # Taken before a restart and not resumed: its cleanup, durable and tracked.
                self._track_cleanup(link.link_id, link.project_ref, access_id="", outcome="cancelled",
                                    discard=discard)
                return "cancelled"
            if record is not None and record.get("outcome") == "confirmed" and record.get("access_id"):
                # Confirmed, then cancelled (or lapsed) before the owner attached it: end exactly that Card, fenced
                # on its access id so a replacement's newer Card is kept (review P1); durable until settled.
                self._track_cleanup(link.link_id, link.project_ref, access_id=str(record["access_id"]),
                                    outcome="cancelled_after_confirm", discard=discard)
                return "cancelled"
            return "ignored"   # an ended or unknown link: nothing of this link is left to stop
        if record is not None and record.get("state") in {"ended", "cleanup"}:
            return "done"
        if running is not None:
            # Live, or done with its done callback still queued (it owns the slot until that callback releases it):
            # a redelivered authorize never starts a second task for the link (review P1).
            return "running"
        # A new request for the same project replaces a waiting one; it starts only after that link's cleanup.
        # A cleanup already under way, or left pending, is never cancelled: the replacement waits for it, and the
        # cleanup's own access-id fence keeps the replacement's newer Card (review P1).
        for other_id, other in sorted(records.items()):
            if (other_id != link.link_id and other.get("state") == "cleanup"
                    and other.get("project_ref") == link.project_ref
                    and (other_id not in self.tasks or self.tasks[other_id].done())):
                self._track_cleanup(other_id, link.project_ref, access_id=str(other.get("access_id") or ""),
                                    outcome=str(other.get("outcome") or "ended"), discard=discard,
                                    begin=False)
        records = self._records()
        # Every task of the project still in its slot, done ones included: a done task whose callback is queued has
        # not handed over its cleanup yet (review P1), so the new link waits through it.
        previous = [task for other_id, task in self.tasks.items()
                    if other_id != link.link_id
                    and records.get(other_id, {}).get("project_ref") == link.project_ref]
        for other_id, task in list(self.tasks.items()):
            if task in previous and not task.done() and records.get(other_id, {}).get("state") == "running":
                task.cancel()
        # W1140: when the link began, so a cleanup without an access id ends only a Card written since then.
        self._set(link.link_id, project_ref=link.project_ref, state="running", confirmed=False,
                  started_at=self._clock().isoformat(timespec="seconds").replace("+00:00", "Z"))
        self._register(link.link_id, link.project_ref, asyncio.get_running_loop().create_task(
            self._run(link, authorize=authorize, report=report, discard=discard, after=previous)), discard)
        return "started"

    def _register(self, link_id: str, project_ref: str, task: asyncio.Task, discard: Discard | None) -> None:
        """Track a link's task. Its done callback runs even when the task is cancelled before its first step, when
        none of its own handlers do (review P1): a link whose record is still ``running`` then gets its cleanup,
        durably and tracked, so a replacement waits for it."""

        self.tasks[link_id] = task
        task.add_done_callback(lambda done: self._after_task(link_id, project_ref, done, discard))

    def _after_task(self, link_id: str, project_ref: str, task: asyncio.Task, discard: Discard | None) -> None:
        # Fenced on the slot (review P1): only a task that still owns its link's slot hands over; one that released
        # it (its own handlers ran) or was superseded never touches the record.
        if self.tasks.get(link_id) is not task:
            return
        self.tasks.pop(link_id, None)
        if not task.cancelled():
            return
        record = self._records().get(link_id)
        if record is None or record.get("state") != "running":
            return   # its own handlers ran (ended, or a durable cleanup)
        LOG.info("card link cancelled before it started link=%s", link_id)
        if discard is None:
            self._end(link_id, "cancelled")
        else:
            self._track_cleanup(link_id, project_ref, access_id=str(record.get("access_id") or ""),
                                outcome="cancelled", discard=discard)

    async def _run(self, link: CardLinkNotice, *, authorize: Authorize, report: Report, discard: Discard,
                   after: list[asyncio.Task]) -> None:
        loop = asyncio.get_running_loop()
        me = asyncio.current_task()
        pending: list[tuple[asyncio.Task, Mapping[str, Any]]] = []
        stopped: list[str] = []
        outcome = "ended"

        if True:   # always: a pending cleanup may have no predecessor task at all
            # The replaced link's cleanup first. asyncio.wait never cancels what it waits on, so cancelling this
            # waiting link (its own cancel, or a further replacement) leaves the predecessor's cleanup running
            # (review P1). Cancelled while waiting, this link took no consent: it ends with nothing to clean up.
            try:
                # Waits again while any task of the project is live: a predecessor cancelled before its first step
                # hands over to a cleanup task registered by its done callback (review P1).
                # (start() has already resumed any cleanup of the project left pending with no task.)
                while True:
                    records = self._records()
                    live, handover = [], False
                    for other_id, task in list(self.tasks.items()):
                        other = records.get(other_id, {})
                        if other_id == link.link_id or other.get("project_ref") != link.project_ref:
                            continue
                        if not task.done():
                            live.append(task)
                        else:
                            handover = True   # still in its slot: its done callback is queued and runs next
                    if live:
                        await asyncio.wait(live)
                    elif handover:
                        await asyncio.sleep(0)
                    else:
                        break
            except asyncio.CancelledError:
                if self.tasks.get(link.link_id) is me:
                    self.tasks.pop(link.link_id, None)
                self._end(link.link_id, "cancelled")
                LOG.info("card link ended link=%s outcome=cancelled (before authorizing)", link.link_id)
                raise

        # Still unresolved after that attempt (the Hub is failing): this link must not take a consent that the old
        # link's unscoped discard could later remove. It is refused before authorizing, with nothing to clean up.
        unresolved = sorted(
            other_id for other_id, other in self._records().items()
            if other_id != link.link_id and other.get("project_ref") == link.project_ref
            and other.get("state") == "cleanup" and not other.get("access_id"))
        if unresolved:
            LOG.warning("card link refused link=%s: an earlier link's cleanup is pending (%s)",
                        link.link_id, ",".join(unresolved))
            try:
                await report({"link_id": link.link_id, "state": "refused", "code": CLEANUP_PENDING})
            except Exception:  # noqa: BLE001 - a lost end report leaves the link for its expiry
                LOG.warning("card link end not reported link=%s", link.link_id)
            self._end(link.link_id, "refused")
            if self.tasks.get(link.link_id) is me:
                self.tasks.pop(link.link_id, None)
            return

        def stop(code: str) -> None:
            if not stopped:
                stopped.append(code)

        async def guarded(payload: Mapping[str, Any]) -> Any:
            state = str(payload.get("state") or "")
            try:
                answer = await report(payload)
            except DomainError as refused:
                if refused.code in STOP_CODES:
                    LOG.info("card link report closed link=%s state=%s code=%s", link.link_id, state, refused.code)
                    stop(refused.code)
                    if me is not None:
                        me.cancel()
                    return None
                if getattr(refused, "status", None) == UNKNOWN_STATUS:
                    LOG.warning("card link report outcome unknown link=%s state=%s code=%s",
                                link.link_id, state, refused.code)
                    raise
                # Refused (W1083 live, 2 Dec: a Control Card withheld card_link.report): the board never shows
                # this prompt, so the owner could only wait. Say why in the log and stop the link now.
                if state != "prompted":
                    # An end report: the link is ending anyway; its cleanup runs next and must not be interrupted.
                    LOG.warning("card link end report refused link=%s state=%s code=%s",
                                link.link_id, state, refused.code)
                    return None
                LOG.warning("card link report refused link=%s state=%s code=%s; the link stops",
                            link.link_id, state, refused.code)
                stop(_safe_code(refused.code) or "work_relay_card_link_report_refused")
                if me is not None:
                    me.cancel()
                return None
            except Exception as lost:  # noqa: BLE001 - unknown outcome: the caller resends under the same identity
                LOG.warning("card link report outcome unknown link=%s state=%s error=%s",
                            link.link_id, state, type(lost).__name__, exc_info=True)
                raise
            LOG.info("card link reported link=%s state=%s", link.link_id, state)
            return answer

        def present(prompt: Any) -> None:
            # Called inside the authorization before it polls; the report goes out at once.
            payload = prompt_report(link.link_id, prompt)
            pending.append((loop.create_task(guarded(payload)), payload))

        async def _resend(payload: Mapping[str, Any]) -> None:
            try:
                await guarded(payload)
            except Exception as again:  # noqa: BLE001 - still unknown: the link stops before card_ready
                raise DomainError("work_relay_card_link_report_uncertain",
                                  "The board did not confirm the prompt; the link stops.") from again

        async def before_card_ready() -> None:
            # The board accepts card_ready only once it holds this link's prompt (review P1): every prompt report
            # must have landed. A report whose outcome is unknown is sent once more; still unknown stops the link.
            for task, payload in list(pending):
                try:
                    await task
                except DomainError as lost:
                    if getattr(lost, "status", None) != UNKNOWN_STATUS:
                        raise
                    # The outcome is unknown: the board may have stored the prompt and only its answer was lost.
                    # The resend carries the same transport identity, so it replays the stored answer.
                    await _resend(payload)
                except Exception:  # noqa: BLE001 - unknown outcome: one resend under the same identity
                    await _resend(payload)
            pending.clear()
            if stopped:
                raise DomainError(stopped[0], "The board closed this link.", status=409)

        end: dict[str, Any] | None = None
        try:
            result = await authorize(project_ref=link.project_ref, device_presenter=present,
                                     card_link_id=link.link_id, before_card_ready=before_card_ready)
            outcome = "confirmed"
            card = result.get("project_card") if isinstance(result, Mapping) else None
            access_id = str((card or {}).get("access_id") or "") if isinstance(card, Mapping) else ""
            self._set(link.link_id, confirmed=True, access_id=access_id)
            LOG.info("card link confirmed link=%s card_returned=%s", link.link_id, bool(access_id))
        except asyncio.CancelledError:
            outcome = "closed" if stopped else "cancelled"
            # The board closed the link (a stop code), or the owner cancelled it, or the relay is stopping.
            LOG.info("card link %s link=%s code=%s", outcome, link.link_id, stopped[0] if stopped else "")
            for task, _payload in pending:
                task.cancel()
            if not stopped:
                await self._finish(link, outcome, discard)
                raise
        except DomainError as exc:
            if exc.code in STOP_CODES:
                stop(exc.code)
                outcome = "closed"
                LOG.warning("card link closed link=%s code=%s step=%s status=%s", link.link_id, exc.code,
                            str((getattr(exc, "details", None) or {}).get("step") or ""),
                            getattr(exc, "status", ""))
            else:
                state = "expired" if exc.code in EXPIRED_CODES else "refused"
                outcome = state
                end = {"link_id": link.link_id, "state": state,
                       **({"code": _safe_code(exc.code)} if state == "refused" else {})}
                # W1083 live (2 Dec, try 4): the owner saw "Refused" and no one could tell why. The code and the step
                # it came from are logged here (never the message text, which may quote a URL).
                LOG.warning("card link %s link=%s code=%s step=%s status=%s", state, link.link_id, exc.code,
                            str((getattr(exc, "details", None) or {}).get("step") or ""),
                            getattr(exc, "status", ""))
        except Exception as exc:  # noqa: BLE001 - the board must hear the end, never the text
            outcome = "refused"
            end = {"link_id": link.link_id, "state": "refused", "code": _safe_code(str(getattr(exc, "code", "") or ""))}
            LOG.warning("card link refused link=%s code=%s error=%s", link.link_id, end["code"], type(exc).__name__,
                        exc_info=True)
        if end is not None and not stopped:
            for task, _payload in pending:   # the prompt before any end state
                try:
                    await task
                except Exception:  # noqa: BLE001 - a lost report leaves the link for its expiry
                    LOG.warning("card link report not delivered link=%s", link.link_id)
            if not stopped:
                try:
                    await guarded(end)
                except Exception:  # noqa: BLE001 - a lost end report leaves the link for its expiry
                    LOG.warning("card link end not reported link=%s", link.link_id)
        await self._finish(link, outcome, discard)

    async def _expire_after_restart(self, link_id: str, project_ref: str, *, report: Report,
                                    discard: Discard | None, reported: list[str]) -> None:
        """One link a previous relay left running: report it expired, then end its pending Card, as its own task.

        Cancelled during the report (the board's cancel, or a replacement for the project), the link still gets its
        cleanup here, once; the canceller waits on this task. A cleanup in progress is never cancelled: a cancel
        that finds the record in ``cleanup`` leaves it alone."""

        me = asyncio.current_task()
        outcome = "expired"
        try:
            try:
                await report({"link_id": link_id, "state": "expired"})
            except DomainError as exc:
                if exc.code not in STOP_CODES:
                    LOG.warning("card link expiry not reported link=%s", link_id)
                    return   # left running: the next start tries again
            except asyncio.CancelledError:
                outcome = "cancelled"
            except Exception:  # noqa: BLE001 - try again on the next start
                LOG.warning("card link expiry not reported link=%s", link_id)
                return
            record = self._records().get(link_id)
            if record is None or record.get("state") != "running":
                return   # another path already ended it
            if discard is None:
                self._end(link_id, outcome)
            else:
                self._begin_cleanup(link_id, project_ref, access_id="", outcome=outcome)
                await self._cleanup(link_id, project_ref, access_id="", outcome=outcome, discard=discard)
            if outcome == "expired":
                reported.append(link_id)
        finally:
            if self.tasks.get(link_id) is me:
                self.tasks.pop(link_id, None)

    def _track_cleanup(self, link_id: str, project_ref: str, *, access_id: str, outcome: str,
                       discard: Discard, begin: bool = True) -> None:
        """Begin a durable cleanup and run it as this link's task, so a replacement for the project waits for it."""

        if begin:
            self._begin_cleanup(link_id, project_ref, access_id=access_id, outcome=outcome)

        async def run() -> None:
            try:
                await self._cleanup(link_id, project_ref, access_id=access_id, outcome=outcome, discard=discard)
            finally:
                if self.tasks.get(link_id) is asyncio.current_task():
                    self.tasks.pop(link_id, None)

        self._register(link_id, project_ref, asyncio.get_running_loop().create_task(run()), discard)

    async def _finish(self, link: CardLinkNotice, outcome: str, discard: Discard) -> None:
        if outcome != "confirmed":
            # Only this link's pending Card: the project is not linked, so nothing else holds it. Durable first.
            self._begin_cleanup(link.link_id, link.project_ref, access_id="", outcome=outcome)
            await self._cleanup(link.link_id, link.project_ref, access_id="", outcome=outcome, discard=discard)
        else:
            self._end(link.link_id, outcome)
        if self.tasks.get(link.link_id) is asyncio.current_task():
            self.tasks.pop(link.link_id, None)
        LOG.info("card link ended link=%s outcome=%s", link.link_id, outcome)

    async def sweep_after_restart(self, report: Report, discard: Discard | None = None) -> list[str]:
        """Report every link a previous relay left running as expired and end its pending Card; the device poll
        cannot resume. Runs before any new control for those links is taken."""

        reported: list[str] = []
        expiring: list[asyncio.Task] = []
        for link_id, project_ref in sorted(self._taken().items()):
            if link_id in self.tasks:
                continue   # live, or its done callback is about to hand it over
            # Tracked as the link's own task (review P1): a cancel or a replacement arriving during the report or
            # the discard sees it, cancels or waits for it, and never starts a second discard.
            task = asyncio.get_running_loop().create_task(
                self._expire_after_restart(link_id, project_ref, report=report, discard=discard, reported=reported))
            self._register(link_id, project_ref, task, discard)
            expiring.append(task)
        if expiring:
            await asyncio.wait(expiring)
            # A pre-start cancel hands over to a cleanup task (the done callback): wait for those too.
            records = self._records()
            handed = [t for k, t in list(self.tasks.items())
                      if not t.done() and records.get(k, {}).get("state") == "cleanup"]
            if handed:
                await asyncio.wait(handed)
        # Cleanups a previous relay left pending (interrupted, or the Hub failed): resume each, fenced as before.
        if discard is not None:
            resumed = []
            for link_id, record in sorted(self._pending_cleanups().items()):
                live = self.tasks.get(link_id)
                if live is not None and not live.done():
                    continue
                # Tracked like a cancel's cleanup: a notice for this link or a replacement for its project sees it.
                self._track_cleanup(link_id, str(record.get("project_ref") or ""),
                                    access_id=str(record.get("access_id") or ""),
                                    outcome=str(record.get("outcome") or "ended"), discard=discard, begin=False)
                resumed.append(self.tasks[link_id])
            if resumed:
                await asyncio.wait(resumed)
        return reported


def _parse(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


async def _quiet(awaitable: Awaitable[Any]) -> None:
    try:
        await awaitable
    except Exception:  # noqa: BLE001 - nothing to end is fine; a failure is logged, never raised into the relay
        LOG.warning("card link cleanup failed", exc_info=True)


__all__ = ["ACTIONS", "PAYLOAD_KEY", "REPORT_ACTION", "STOP_CODES", "CardLinkNotice", "CardLinks", "notice", "prompt_report"]
