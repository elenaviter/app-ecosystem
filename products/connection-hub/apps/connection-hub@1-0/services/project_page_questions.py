# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A page of an application's project shows something from an account the project may use. Reading only.

A person opens the page; there is no agent and no Card. So the application is asked, signed, at each opening: is this
person in the project, and what did one of its admins allow this page to show? The browser names only the page. What is
read is one of the questions below, fixed here, with nothing of the page in it but how many rows.

Everything that holds for an agent's call and doesn't need its Card holds here too: the record is open and has the
right, the project's Control has it and asks nobody each time, the lender is still owner or admin in the same term,
nobody is paused, and the account is the one that was chosen. And the account is the allowing admin's own: a lender
said yes to the project's agents, not to a page that shows it to everybody.

A page left open or loaded again and again must not use an account up, so openings are counted before the provider is
called. The person's browser gets the answer to draw; the page never does. Nothing of it is kept.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from connection_hub.delegated_credentials.controls.effective import control_has_union
from connection_hub.invocation_policy.models import POLICY_ONCE
from .project_account_loan import covers
from .project_account_use import ProjectAccountDoor, ProjectAccountRefused, _answer

FILES = "https://www.googleapis.com/drive/v3/files"
DOCUMENT = "application/vnd.google-apps.document"
MAX_BYTES = 200_000
MOST_ROWS = 20
SECONDS = 25.0   # for all of one reading: the client's own limit counts anew with each piece that arrives
# How often: one person and one page in a minute and in an hour, one project in an hour.
A_MINUTE, AN_HOUR, PROJECT_HOUR = 5, 20, 300

_ID = re.compile(r"[A-Za-z0-9_-]{20,200}")
_BLANK = re.compile(r"[\x00-\x20\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]+")   # also what turns a line's direction


@dataclass(frozen=True)
class PageAllowed:
    """What the application answered: the page as it names it, what an admin allowed, and who."""

    artifact: str
    question: str
    count: int
    provider_id: str
    loan_id: str
    allowed_by: str
    control_id: str
    holder_subject: str


@dataclass(frozen=True)
class Question:
    provider_id: str
    right: str   # the project's own right; the admin's yes on the page is for more than it: everybody there sees the names
    claim: str   # what the account must allow at the provider for this question alone
    read: Callable[[httpx.AsyncClient, str, int], Awaitable[list[dict[str, str]] | None]]


async def _newest_documents(http: httpx.AsyncClient, key: str, count: int) -> list[dict[str, str]] | None:
    """Name, address and day of the documents changed last; None when Google doesn't take the key."""
    async with http.stream("GET", FILES, headers={"Authorization": f"Bearer {key}"}, params={
            "q": f"mimeType='{DOCUMENT}' and trashed=false", "orderBy": "modifiedTime desc", "pageSize": str(count),
            "fields": "files(id,name,modifiedTime)"}) as response:
        if response.status_code == 401:
            return None
        body = bytearray()
        async for piece in response.aiter_bytes(65_536):
            body += piece
            if len(body) > MAX_BYTES:
                break
        if response.status_code != 200 or len(body) > MAX_BYTES:   # its message isn't passed on
            raise ProjectAccountRefused("page_account_not_readable_now",
                                        retryable=_worth_another_try(response.status_code, bytes(body)))
    try:
        files = json.loads(bytes(body))["files"]
        return [row for row in map(_document, files[:count]) if row]
    except (ValueError, KeyError, TypeError):
        raise ProjectAccountRefused("page_account_not_readable_now", retryable=True) from None


def _worth_another_try(status: int, body: bytes) -> bool:
    """Google says 403 both for "too often" and for a permission that is missing; the second one stays."""
    if status != 403:
        return status == 429 or status >= 500 or status == 200
    try:
        return any("limit" in str(row.get("reason") or "").lower() for row in json.loads(body)["error"]["errors"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _document(file: Any) -> dict[str, str] | None:
    """The title is a stranger's text: one line of it. The address is made here from the document's id, never taken over."""
    if not isinstance(file, Mapping) or not isinstance(file.get("id"), str) or not _ID.fullmatch(file["id"]):
        return None
    try:
        at = datetime.fromisoformat(str(file.get("modifiedTime") or "")).isoformat()
    except ValueError:
        at = ""
    title = _BLANK.sub(" ", str(file.get("name") or "")).strip()[:300]
    return {"title": title or "Untitled", "url": f"https://docs.google.com/document/d/{file['id']}/edit", "at": at}


#: The application has the same names with the same rights (its ``artifact_accounts.QUESTIONS``).
QUESTIONS: Mapping[str, Question] = {"google.docs.newest": Question("google", "docs:read", "docs:list", _newest_documents)}


class ProjectPageDoor(ProjectAccountDoor):
    """Decides one opening and reads.

    ``allowed(project_ref, artifact, person)`` asks the application and answers ``PageAllowed`` or raises.
    ``held(control_id, holder_subject)`` reads the project's Control now, with what it asks for each call.
    ``client_of(subject)`` opens that person's own accounts; it is asked only for the lender.
    """

    def __init__(self, *, loans: Any, trace: Any, lender_role: Any, account: Any, claim_of: Callable[[str, str], str],
                 offered: frozenset[str], counts_for: Callable[[str], bool], allowed: Callable[[str, str, str], Awaitable[PageAllowed]],
                 held: Callable[[str, str], Awaitable[Any]], client_of: Callable[[str], Any],
                 transport: httpx.AsyncBaseTransport | None = None, seconds: float = SECONDS) -> None:
        super().__init__(loans=loans, trace=trace, lender_role=lender_role, account=account, claim_of=claim_of,
                         offered=offered, counts_for=counts_for, composition=_no_card, chosen=_no_card, asks_each_time=_no_card)
        self._allowed, self._held, self._client_of, self._transport = allowed, held, client_of, transport
        self._seconds = seconds

    async def open(self, *, person: str, project_ref: str, artifact: str) -> dict[str, Any]:
        if not self._counts_for(project_ref):
            raise ProjectAccountRefused("project_accounts_off")
        page = await _answer(self._allowed(project_ref, artifact, person), "page_answer_unavailable")
        question = QUESTIONS.get(page.question)
        if question is None or page.provider_id != question.provider_id or not 1 <= page.count <= MOST_ROWS:
            raise ProjectAccountRefused("page_question_unknown")
        loan = await _answer(self._loans.read(project_ref=project_ref, loan_id=page.loan_id), "project_account_unavailable")
        if loan is None:
            raise ProjectAccountRefused("project_account_loan_not_found")
        claim, refusal = question.claim if self._claim_of(question.provider_id, question.right) else "", None
        try:
            claim = await self._page_may(page, question, loan, claim, project_ref=project_ref, person=person)
        except ProjectAccountRefused as exc:
            refusal = exc
        # Counted and written in one step, before the provider is called. Nobody can look up a call that isn't written.
        room = await _answer(self._trace.write_opening(
            loan=loan, person=person, artifact=page.artifact, right=question.right,
            refused=refusal.reason if refusal is not None else "",
            most={"minute": A_MINUTE, "hour": AN_HOUR, "project": PROJECT_HOUR}), "project_account_trace_unavailable")
        if refusal is not None:
            raise refusal
        if not room:
            raise ProjectAccountRefused("page_opened_too_often")
        try:
            async with asyncio.timeout(self._seconds):
                account = await _answer(self._account(loan["lender_subject"], loan["provider_id"], loan["account_id"]),
                                        "project_account_unavailable")
                rows = await self._read(loan, claim, lambda http, key: question.read(http, key, page.count))
        except TimeoutError:
            raise ProjectAccountRefused("page_account_not_readable_now", retryable=True) from None
        return {"ok": True, "kind": "list", "question": page.question, "rows": rows,
                "account": _BLANK.sub(" ", str(account.email or account.display_name or "") if account else "").strip()[:200]}

    async def _page_may(self, page: PageAllowed, question: Question, loan: Mapping[str, Any], claim: str, *,
                        project_ref: str, person: str) -> str:
        """The provider's right the account opens for it."""
        if loan["ended_at"] is not None:
            raise ProjectAccountRefused("project_account_loan_ended")
        if loan["provider_id"] != question.provider_id:
            raise ProjectAccountRefused("project_account_of_another_service")
        if loan["lender_subject"] != page.allowed_by:
            raise ProjectAccountRefused("page_account_of_somebody_else")
        if not claim or self._offered is None or question.right not in self._offered:
            raise ProjectAccountRefused("project_account_right_not_offered")
        if not covers(loan, [question.right]):
            raise ProjectAccountRefused("project_account_right_not_given")
        await self._project_may(page, question.right, project_ref)
        await self._lender_still_may(loan, person)
        return await self._account_still_there(loan, claim)

    async def _project_may(self, page: PageAllowed, right: str, project_ref: str) -> None:
        """The project's Control, read now. The application only said where it lies, not what it holds."""
        held = await _answer(self._held(page.control_id, page.holder_subject), "project_control_unavailable")
        if held is None or held.card.issuer_kind != "application" or held.card.issuer_ref != project_ref:
            raise ProjectAccountRefused("project_does_not_allow_this")
        if control_has_union(held.card):
            raise ProjectAccountRefused("project_account_not_with_either_one")
        places = {place for place, grants in held.effective.resource_grants.items() if right in grants}
        if not places:
            raise ProjectAccountRefused("project_does_not_allow_this")
        if any(policy.mode == POLICY_ONCE and policy.authority.resource in places for policy in held.policies):
            raise ProjectAccountRefused("project_account_asks_each_time")

    async def _read(self, loan: Mapping[str, Any], claim: str, read: Any) -> list[dict[str, str]]:
        client = self._client_of(loan["lender_subject"])
        async with httpx.AsyncClient(timeout=15.0, transport=self._transport, follow_redirects=False) as http:
            for again in (False, True):
                opened = await _answer(client.ensure_claim(
                    provider_id=loan["provider_id"], claim=claim, account_id=loan["account_id"], force_refresh=again),
                    "project_account_unavailable")
                key = str((opened.credential.credential if opened.ok and opened.credential else {}).get("access_token") or "")
                if not key:
                    raise ProjectAccountRefused("lender_must_sign_in_again")
                rows = await _answer(read(http, key), "page_account_not_readable_now")
                if rows is not None:
                    return rows
        await _answer(client.mark_account_auth_failure(loan["account_id"]), "project_account_unavailable")
        raise ProjectAccountRefused("lender_must_sign_in_again")


async def _no_card(*_: Any) -> Any:
    raise ProjectAccountRefused("project_account_needs_an_agent")   # a page has no Card: the ways for one stay closed


async def shown(opening: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    """For the browser: the rows, or one of three words. Why stands only in the list of the account's person."""
    try:
        return await opening
    except ProjectAccountRefused as exc:
        if exc.reason == "page_opened_too_often":
            return {"ok": False, "error": "page_try_later", "status": 429, "retryable": True}
        if exc.retryable:
            return {"ok": False, "error": "page_try_again", "status": 503, "retryable": True}
        return {"ok": False, "error": "page_not_available", "status": 409}


__all__ = ["PageAllowed", "ProjectPageDoor", "QUESTIONS", "shown"]
