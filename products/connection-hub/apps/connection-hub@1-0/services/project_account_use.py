# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One call through an account a project may use: decided anew each time, and written down before the account is opened.

The call names a record (``project_account_loan``) and presents the agent's Card. All of this must hold now: the Card
is valid and belongs to a project of this application, its owner has not switched the project's accounts off, the
record is open for exactly that project and has the right, the project's Control has it too, the application says the
lender is an owner or admin in the same term as at their yes and pauses neither them nor the person whose agent calls,
and the account is the one that was chosen. A Control that widens a Card ("either one") opens no account. No
answer from any of them is a no. A refusal never leads to another account.

The answer tells the service on this server whose account to open. It holds no key.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from connection_hub.delegated_credentials.cards.model import CARD_KIND_AGENT, CARD_KIND_AUTOMATION
from connection_hub.delegated_credentials.controls.effective import control_has_union
from .project_account_loan import (
    END_ACCOUNT, END_ROLE, PostgresProjectAccountLoans, ProjectAccountLoanError, covers, loan_id_of,
)
from connection_hub.hub.authenticator_store import schema_for_scope

LOGGER = logging.getLogger("connection_hub.project_account_use")

KEEP_DAYS = 30
SYSTEM = "connection-hub"
PAGE = "page"   # stands in a row in place of a Card: a person opened a page, and ``client_id`` is that person


#: One of our rights that a provider can give more narrowly than the catalog's right of the same name, where the catalog
#: has the narrow one. ``docs:read`` at Google also opens every file of the person's Drive; for one document by its link
#: the documents are enough.
NARROW = {("google", "docs:read"): "docs:open"}
#: Who connected with the wide right before needn't connect again: it holds the narrow one.
_WIDE = {"docs:open": "docs:read", "docs:list": "docs:read"}


def claim_held(account: Any, claim: str) -> str:
    """The right this account opens for ``claim``: itself, or the wide one that holds it; "" when it has neither."""
    return next((held for held in (claim, _WIDE.get(claim)) if held and account.allows(held)), "")


class ProjectAccountRefused(Exception):
    """The call is refused. ``retryable`` when an answer was missing, not when it was no."""

    def __init__(self, reason: str, *, retryable: bool = False, paused_until: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.paused_until = paused_until


@dataclass(frozen=True)
class LenderRole:
    """What the application says of the lender: owner or admin now, and its mark, a new one after each change of role."""

    admin: bool
    term: str = ""
    paused_until: str = ""   # the application lets the lender or the caller rest until then


@dataclass(frozen=True)
class ProjectAccountUse:
    loan_id: str
    project_ref: str
    lender_subject: str
    provider_id: str
    account_id: str
    claim: str


def project_of(card: Any) -> str:
    """The project an agent's Card belongs to, from its Control: only an application's Control names a project."""
    binding = getattr(card, "control_card", None)
    if binding is None or binding.issuer_kind != "application":
        return ""
    return binding.issuer_ref


def switched_on(*, card_kind: str, source: str, chosen: bool | None) -> bool:
    """On for an agent's Card unless its owner chose off; any other Card needs the owner's explicit on.

    An agent on a person's machine signs in as a general client: its Card is of the kind "automation"
    (``automation_access.oauth_card_kind``), "agent" is a hosted agent's. The same rule as ``card_succession`` has. The
    door, the gateway's list and the page ask here, so that none says "on" where another refuses.
    """
    agents = card_kind in {CARD_KIND_AGENT, CARD_KIND_AUTOMATION} and source in {"oauth", "agent"}
    return chosen if chosen is not None else agents


def same_account(loan: Mapping[str, Any], account: Any) -> bool:
    """Whether this is still the account that was chosen.

    A new sign-in is a new connection. It carries the record on only where the provider names its accounts by a fixed
    id (the account id is made from it). Where the address itself is the id, somebody else may own it by now.
    """
    if account.account_id != loan["account_id"] or account.provider_id != loan["provider_id"]:
        return False
    if account.incarnation and account.incarnation == loan["incarnation"]:
        return True
    fixed = str(account.external_subject or "").strip()
    return bool(fixed) and fixed.casefold() != str(account.email or "").strip().casefold() and "@" not in fixed


class PostgresProjectAccountTrace:
    """One row for each call, allowed or refused: who, through which record, what, when. Never what was read."""

    def __init__(self, *, pool: Any, tenant: str, project: str) -> None:
        self._pool = pool
        self._schema = schema_for_scope(tenant=tenant, project=project)
        self._table = f"{self._schema}.connection_hub_project_account_use"

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", self._table)
            await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema}")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    use_id TEXT PRIMARY KEY, loan_id TEXT NOT NULL, project_ref TEXT NOT NULL,
                    lender_subject TEXT NOT NULL, access_id TEXT NOT NULL, client_id TEXT NOT NULL,
                    right_name TEXT NOT NULL, operation TEXT NOT NULL, refused TEXT NOT NULL DEFAULT '',
                    at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            await connection.execute(
                f"CREATE INDEX IF NOT EXISTS connection_hub_project_account_use_loan ON {self._table} (loan_id, at)")
            await connection.execute(
                f"CREATE INDEX IF NOT EXISTS connection_hub_project_account_use_at ON {self._table} (at)")

    async def write(self, *, loan: Mapping[str, Any], access_id: str, client_id: str, right: str, operation: str,
                    refused: str = "") -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"""INSERT INTO {self._table} (use_id, loan_id, project_ref, lender_subject, access_id, client_id,
                           right_name, operation, refused) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                uuid.uuid4().hex, loan["loan_id"], loan["project_ref"], loan["lender_subject"], access_id, client_id,
                right, operation[:200], refused)

    async def write_opening(self, *, loan: Mapping[str, Any], person: str, artifact: str, right: str, refused: str,
                            most: Mapping[str, int]) -> bool:
        """A person opened a page (``project_page_questions``). False, and nothing written, when it was too often."""
        operation = f"page:{artifact}"[:200]
        async with self._pool.acquire() as connection, connection.transaction():
            # One project's openings are counted one after the other: many at the same moment would all count zero.
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                                     f"{self._table}:page:{loan['project_ref']}")
            row = await connection.fetchrow(
                f"""SELECT COUNT(*) AS project,
                           COUNT(*) FILTER (WHERE client_id=$2 AND operation=$3) AS hour,
                           COUNT(*) FILTER (WHERE client_id=$2 AND operation=$3 AND at > NOW() - INTERVAL '1 minute') AS minute
                    FROM {self._table} WHERE at > NOW() - INTERVAL '1 hour' AND project_ref=$1 AND access_id=$4""",
                loan["project_ref"], person, operation, PAGE)
            if any(row[name] >= limit for name, limit in most.items()):
                return False
            await connection.execute(
                f"""INSERT INTO {self._table} (use_id, loan_id, project_ref, lender_subject, access_id, client_id,
                           right_name, operation, refused) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                uuid.uuid4().hex, loan["loan_id"], loan["project_ref"], loan["lender_subject"], PAGE, person, right,
                operation, refused)
        return True

    async def read(self, *, project_ref: str, loan_id: str, limit: int = 100) -> list[dict[str, Any]]:
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT access_id, client_id, right_name, operation, refused, at FROM {self._table}
                    WHERE project_ref=$1 AND loan_id=$2 ORDER BY at DESC, use_id LIMIT $3""",
                project_ref, loan_id, max(1, min(limit, 500)))
        return [dict(row) for row in rows]

    async def prune(self) -> int:
        """Drop what is older than it is kept. Run it once a day."""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"DELETE FROM {self._table} WHERE at < NOW() - make_interval(days => $1) RETURNING 1", KEEP_DAYS)
        return len(rows)


class ProjectAccountDoor:
    """Decides one call. What it needs to know it asks through the functions it was given.

    ``composition(access_id, client_id)`` answers the Card with its Control as they are now, or None.
    ``lender_role(project_ref, subject, caller)`` asks the application; ``caller`` is the person whose Card it is.
    ``account(subject, provider_id, account_id)`` reads the lender's connected account. ``claim_of(provider_id, right)`` is the provider's own right for one of ours, or "".
    ``chosen(card)`` is what the Card's owner chose for this agent, or None (``project_account_switch``).
    ``asks_each_time(composition, right)`` says whether the Card or the Control wants a person asked for each call.
    ``counts_for(project_ref)`` says whether that project may use accounts at all.
    ``offered`` names the rights that may be used at all; None for every one.
    """

    def __init__(
        self, *, loans: PostgresProjectAccountLoans, trace: PostgresProjectAccountTrace,
        composition: Callable[[str, str], Awaitable[Any]], lender_role: Callable[[str, str, str], Awaitable[LenderRole]],
        account: Callable[[str, str, str], Awaitable[Any]], claim_of: Callable[[str, str], str],
        chosen: Callable[[Any], Awaitable[bool | None]], asks_each_time: Callable[[Any, str], Awaitable[bool]],
        counts_for: Callable[[str], bool], offered: frozenset[str] | None = None,
    ) -> None:
        self._loans, self._trace = loans, trace
        self._composition, self._lender_role, self._account = composition, lender_role, account
        self._claim_of, self._asks_each_time, self._offered = claim_of, asks_each_time, offered
        self._chosen, self._counts_for = chosen, counts_for

    async def use(self, *, access_id: str, client_id: str, account_id: str, provider_id: str, claim: str,
                  operation: str) -> ProjectAccountUse:
        """Whose account this call opens, or ``ProjectAccountRefused``."""
        try:
            loan_id = loan_id_of(account_id)
        except ProjectAccountLoanError as exc:
            raise ProjectAccountRefused(str(exc)) from None
        if not loan_id:
            raise ProjectAccountRefused("project_account_loan_invalid")
        found, project_ref = await self._agent(access_id, client_id)
        loan = await _answer(self._loans.read(project_ref=project_ref, loan_id=loan_id), "project_account_unavailable")
        if loan is None:   # also a record of another project: the caller learns nothing about it
            raise ProjectAccountRefused("project_account_loan_not_found")
        right, refusal, held = await self._decide(found, loan, provider_id=provider_id, claim=claim)
        # Written first. A call nobody could look up later is not made.
        await _answer(self._trace.write(
            loan=loan, access_id=access_id, client_id=client_id, right=right or claim, operation=operation,
            refused=refusal.reason if refusal is not None else ""), "project_account_trace_unavailable")
        if refusal is not None:
            raise refusal
        return ProjectAccountUse(loan_id=loan_id, project_ref=project_ref, lender_subject=loan["lender_subject"],
                                 provider_id=loan["provider_id"], account_id=loan["account_id"], claim=held)

    async def choices(self, *, access_id: str, client_id: str, right: str) -> list[dict[str, Any]]:
        """The project's records this agent could name for this right now. It opens none of them: ``use`` decides."""
        found, project_ref = await self._agent(access_id, client_id)
        await self._owner_left_it_on(found.caller_card)
        await self._agent_may(found, right)
        loans = await _answer(self._loans.open_in_project(project_ref), "project_account_unavailable")
        return [loan for loan in loans if covers(loan, [right])]

    async def loses_a_service(self, *, access_id: str, client_id: str, grants: Mapping[str, Any]) -> bool:
        """Whether a Card saved with ``grants`` would no longer name a service it names now, one the project offers here.

        A Card that never named it isn't limited, so without a "no" kept beside it, taking the last right away would
        give the agent more than taking one of two. It counts for every project: one that can't use accounts now may later.
        """
        try:
            found, _project_ref = await self._card(access_id, client_id)
        except ProjectAccountRefused as refusal:
            if refusal.retryable:
                raise
            return False   # no agent of a project: nothing to keep
        return any(found.caller_card.resource_grants.get(place) and not grants.get(place)
                   for place, held in found.control_card.resource_grants.items()
                   if self._offered is None or self._offered.intersection(held))

    async def _agent(self, access_id: str, client_id: str) -> tuple[Any, str]:
        """``_card``, for a project that may use accounts now."""
        found, project_ref = await self._card(access_id, client_id)
        if not self._counts_for(project_ref):
            raise ProjectAccountRefused("project_accounts_off")
        return found, project_ref

    async def _card(self, access_id: str, client_id: str) -> tuple[Any, str]:
        """The caller's Card with its Control as they are now, and the project they belong to."""
        if not access_id or not client_id:
            raise ProjectAccountRefused("project_account_needs_an_agent")
        found = await _answer(self._composition(access_id, client_id), "agent_card_unavailable")
        if found is None:
            raise ProjectAccountRefused("agent_card_not_valid")
        project_ref = project_of(found.caller_card)
        if not project_ref or found.control_card is None:
            raise ProjectAccountRefused("agent_card_has_no_project")
        return found, project_ref

    async def _owner_left_it_on(self, card: Any) -> None:
        chosen = await _answer(self._chosen(card), "agent_card_unavailable")
        if not switched_on(card_kind=card.card_kind, source=card.source, chosen=chosen):
            raise ProjectAccountRefused("project_accounts_off_for_this_agent")

    async def _agent_may(self, found: Any, right: str) -> None:
        """What holds for every account: the right is offered, the Control has it, the Card isn't limited, nobody is asked."""
        if self._offered is not None and right not in self._offered:
            raise ProjectAccountRefused("project_account_right_not_offered")
        if control_has_union(found.control_card):
            raise ProjectAccountRefused("project_account_not_with_either_one")
        places = [place for place, grants in found.control_card.resource_grants.items() if right in grants]
        if not places:
            raise ProjectAccountRefused("project_does_not_allow_this")
        # A Card needn't name the service at all. One that names it without this right was limited by its owner.
        held = found.caller_card.resource_grants
        if any(place in held and right not in held[place] for place in places):
            raise ProjectAccountRefused("agent_card_is_limited")
        if await _answer(self._asks_each_time(found, right), "agent_card_unavailable"):
            raise ProjectAccountRefused("project_account_asks_each_time")

    async def _decide(self, found: Any, loan: Mapping[str, Any], *, provider_id: str, claim: str,
                      ) -> tuple[str, ProjectAccountRefused | None, str]:
        right = held = ""
        try:
            if loan["ended_at"] is not None:
                raise ProjectAccountRefused("project_account_loan_ended")
            await self._owner_left_it_on(found.caller_card)
            if provider_id != loan["provider_id"]:
                raise ProjectAccountRefused("project_account_of_another_service")
            right = self._right_for(loan, claim)
            if not covers(loan, [right]):
                raise ProjectAccountRefused("lender_must_allow" if right not in loan["rights_allowed"]
                                            else "project_account_right_not_given")
            await self._agent_may(found, right)
            await self._lender_still_may(loan, str(found.caller_card.grantor_subject or ""))
            held = await self._account_still_there(loan, claim)
        except ProjectAccountRefused as refusal:
            return right, refusal, ""
        return right, None, held

    def _right_for(self, loan: Mapping[str, Any], claim: str) -> str:
        """Our right behind the provider's: one the record has now, else one its lender allowed, else none."""
        for held in (loan["rights"], loan["rights_allowed"]):
            for right in held:
                if claim and self._claim_of(loan["provider_id"], right) == claim:
                    return right
        return ""

    async def _lender_still_may(self, loan: Mapping[str, Any], caller: str) -> None:
        if not caller:
            raise ProjectAccountRefused("agent_card_not_valid")
        role = await _answer(self._lender_role(loan["project_ref"], loan["lender_subject"], caller),
                             "lender_role_unavailable")
        if role.admin and not role.term:
            raise ProjectAccountRefused("lender_role_unavailable", retryable=True)
        if not role.admin or role.term != loan["lender_term"]:
            await self._end(loan, END_ROLE)
            raise ProjectAccountRefused("lender_no_longer_admin")
        if role.paused_until:   # it rests and works again by itself
            raise ProjectAccountRefused("project_account_paused", paused_until=role.paused_until)

    async def _account_still_there(self, loan: Mapping[str, Any], claim: str) -> str:
        account = await _answer(self._account(loan["lender_subject"], loan["provider_id"], loan["account_id"]),
                                "project_account_unavailable")
        if account is None:   # also what a store that is away for a moment answers; a disconnect ends the use itself
            raise ProjectAccountRefused("project_account_unavailable", retryable=True)
        if not same_account(loan, account):
            await self._end(loan, END_ACCOUNT)
            raise ProjectAccountRefused("project_account_loan_ended")
        if not account.connected:
            raise ProjectAccountRefused("lender_must_sign_in_again")
        held = claim_held(account, claim)
        if not held:
            raise ProjectAccountRefused("lender_must_allow_at_the_provider")
        return held

    async def _end(self, loan: Mapping[str, Any], reason: str) -> None:
        await _answer(self._loans.end(project_ref=loan["project_ref"], loan_id=loan["loan_id"], ended_by=SYSTEM,
                                      reason=reason), "project_account_unavailable")


async def _answer(asked: Awaitable[Any], reason: str) -> Any:
    """What was asked, or a refusal under one name. The cause is logged by its kind only: it may hold an address."""
    try:
        return await asked
    except ProjectAccountRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - no answer is a no
        LOGGER.warning("[connection-hub.project-account] %s: %s", reason, type(exc).__name__)
        raise ProjectAccountRefused(reason, retryable=True) from None


__all__ = [
    "KEEP_DAYS", "LenderRole", "NARROW", "PostgresProjectAccountTrace", "ProjectAccountDoor",
    "ProjectAccountRefused", "ProjectAccountUse", "claim_held", "project_of", "same_account", "switched_on",
]
