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

import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from connection_hub.delegated_credentials.card_succession import asserted_session
from connection_hub.delegated_credentials.cards.model import CARD_KIND_AGENT, CARD_KIND_AUTOMATION
from connection_hub.delegated_credentials.controls.effective import control_has_union
from .project_account_loan import (
    END_OVER, END_ROLE, PostgresProjectAccountLoans, ProjectAccountLoanError, covers, loan_id_of,
)
from connection_hub.hub.authenticator_store import schema_for_scope

LOGGER = logging.getLogger("connection_hub.project_account_use")

KEEP_DAYS = 30
ALLOWED, UNKNOWN, NOT_SENT = "allowed", "unknown", "not_sent"   # of a call the person's own machine makes (``call_permit``)
SILENT_MINUTES, REPORT_HOURS = 5, 1
SYSTEM = "connection-hub"
MAIL_READ = "mail:read"
#: The rights from before the services that give an agent what others wrote.
OTHERS_TEXT = frozenset({MAIL_READ, "docs:read"})
#: Which of the two an agent was given: a letter, which anybody can send, or another text of others, such as a document.
LETTER, TEXT = "letter", "text"
OUR_SERVERS = "platform:"   # begins the id of a service of our own (``platform_loans.PREFIX``)
MAIL_CLAIMS = frozenset({"gmail:read", "email:read"})
MAIL_OPERATIONS = frozenset({"search_mail", "read_mail"})
LOAN_NOT_FOUND = "project_account_loan_not_found"


def personal_rights(configured: frozenset[str]) -> frozenset[str]:
    """Mail stays private when its offering is switched off and existing loans remain in storage."""
    return configured | {MAIL_READ}


def hidden_rights(loan: Mapping[str, Any], viewer: str, personal: frozenset[str]) -> frozenset[str]:
    return frozenset() if viewer and viewer == loan["lender_subject"] else personal


def visible_rights(loan: Mapping[str, Any], private: frozenset[str]) -> dict[str, Any]:
    return {**loan, **{key: tuple(right for right in loan[key] if right not in private)
                      for key in ("rights", "rights_allowed")}}


#: One of our rights that a provider can give more narrowly than the catalog's right of the same name, where the catalog
#: has the narrow one. ``docs:read`` at Google also opens every file of the person's Drive; for one document by its link
#: the documents are enough.
NARROW = {("google", "docs:read"): "docs:open"}
#: Who connected with the wide right before needn't connect again: it holds the narrow one.
_WIDE = {"docs:open": "docs:read"}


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
    chosen: bool = True      # asked about an outside server: the project uses it in this way now
    service_name: str = ""   # and what the project calls it; empty when the application doesn't say
    # the sending tools for which the project has ticked that "always" may be picked, each with the mark of that tick
    without_asking: Mapping[str, str] = field(default_factory=dict)
    agent: str = ""          # the calling agent's name there, where it was asked for; empty: not known
    an_hour: Mapping[str, int] = field(default_factory=dict)   # how much may be written in an hour (``an_hour``)
    machine_key: str = ""    # of the calling agent's machine, if that is its person's own (``call_permit``)
    an_hour_default: bool = False
    removed_ticks: frozenset[str] | None = None
    allowed_tools: frozenset[str] | str | None = None   # by the project's admins; None: nobody has filled that table; or ``AS_BEFORE``
    rights_changes_ready: bool = False   # the current application is publishing revocations
    machine_label: str = ""    # user-visible name supplied by the same authority as the machine key
    server_only: bool = False   # the lender chose that calls of their added services run through this server (``server_traffic``)
    server_traffic_left: bool | None = None   # asked with it: their month has traffic left for that; None: not said
    server_way_closed: bool = False   # it rests only because the application doesn't offer that way now
    agent_suspended: bool = False   # the calling agent's person put it on hold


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
        self._readers = f"{self._schema}.connection_hub_project_letter_reader"
        self._servers = f"{self._schema}.connection_hub_project_server_loan"   # ``PostgresProjectServerLoans``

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
            # A call the person's own machine makes (``call_permit``): what it said became of it, and which question it answered.
            # An earlier version writes none of it: there this server made the call.
            await connection.execute(f"""ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS became TEXT NOT NULL DEFAULT '',
                ADD COLUMN IF NOT EXISTS report TEXT NOT NULL DEFAULT '', ADD COLUMN IF NOT EXISTS waiting_id TEXT NOT NULL DEFAULT '',
                ADD COLUMN IF NOT EXISTS invocation TEXT,
                ADD COLUMN IF NOT EXISTS files TEXT NOT NULL DEFAULT ''""")
            await connection.execute(f"""CREATE UNIQUE INDEX IF NOT EXISTS connection_hub_project_account_use_invocation
                ON {self._table} (access_id, invocation) WHERE invocation IS NOT NULL""")
            await connection.execute(
                f"CREATE INDEX IF NOT EXISTS connection_hub_project_account_use_loan ON {self._table} (loan_id, at)")
            await connection.execute(
                f"CREATE INDEX IF NOT EXISTS connection_hub_project_account_use_at ON {self._table} (at)")
            await connection.execute(
                f"CREATE INDEX IF NOT EXISTS connection_hub_project_account_use_agent ON {self._table} (client_id)")
            await connection.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._readers} (
                    agent TEXT NOT NULL, at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            # Once only letters were kept, one row for an agent. A Hub from then writes on beside this one: its rows are letters.
            await connection.execute(f"""ALTER TABLE {self._readers} DROP CONSTRAINT IF EXISTS connection_hub_project_letter_reader_pkey,
                ADD COLUMN IF NOT EXISTS what TEXT NOT NULL DEFAULT '{LETTER}'""")
            await connection.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS connection_hub_project_letter_reader_what ON {self._readers} (agent, what)")

    async def write(self, *, loan: Mapping[str, Any], access_id: str, client_id: str, right: str, operation: str,
                    refused: str = "", letters: Iterable[str] = (), what: str = LETTER,
                    permit: Mapping[str, str] | None = None, invocation: str = "",
                    files: Sequence[Mapping[str, Any]] = ()) -> bool:
        """``letters``: this call gives what others wrote to the agent of these names (``names_of``), and ``what`` says whether
        that is a letter or another text. That it had some is kept for good, in the same step.

        ``permit``: the person's machine makes this call (``call_permit``). ``invocation``: the number its agent gave a call that this
        server makes; with a permit it stands there. False: a call of this agent with this number was let go before, and it gets no
        second, whoever made the first. That is told by the index, so also when both come at the same moment.

        ``files``: those the call is about, as the agent's program says it: name, size, checksum and the host they went to. Never what
        is in them, and never an address."""
        async with self._pool.acquire() as connection, connection.transaction():
            if letters and not refused:
                await self._note(connection, letters, what)
            values = (loan["loan_id"], loan["project_ref"], loan["lender_subject"], access_id, client_id, right, operation[:200], refused)
            permit = permit or {"use_id": uuid.uuid4().hex, "report": "", "waiting_id": "", "invocation": invocation}
            return await connection.fetchval(
                f"""INSERT INTO {self._table} (use_id, loan_id, project_ref, lender_subject, access_id, client_id, right_name, operation,
                           refused, became, report, waiting_id, invocation, files) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$13,$10,$11,$12,$14)
                    ON CONFLICT (access_id, invocation) WHERE invocation IS NOT NULL DO NOTHING RETURNING use_id""",
                permit["use_id"], *values, permit["report"], permit["waiting_id"], _number(permit["invocation"]),
                ALLOWED if permit["report"] else "", json.dumps([dict(one) for one in files]) if files else "") is not None

    async def went(self, *, access_id: str, invocation: str) -> bool:
        """Whether a call of this agent with this number was let go before."""
        if not invocation:
            return False
        async with self._pool.acquire() as connection:
            return await connection.fetchval(f"SELECT 1 FROM {self._table} WHERE access_id=$1 AND invocation=$2",
                                             access_id, _number(invocation)) is not None

    async def frees(self, *, access_id: str, invocation: str) -> None:
        """The call with this number didn't go out after all, so it may come again."""
        async with self._pool.acquire() as connection:
            await connection.execute(f"UPDATE {self._table} SET invocation=NULL WHERE access_id=$1 AND invocation=$2",
                                     access_id, _number(invocation))

    async def reported(self, *, name: str, report: str, became: str, access_id: str) -> tuple[dict[str, Any], bool] | None:
        """What the machine says became of a call, the first time only; whether this was the first. None: nobody had this permit.
        A call it never sent gives its number back, so it may come again."""
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                f"""UPDATE {self._table} SET became=$4, invocation=CASE WHEN $4='{NOT_SENT}' THEN NULL ELSE invocation END
                    WHERE use_id=$1 AND report=$2 AND access_id=$3 AND became='{ALLOWED}'
                    AND at > NOW() - INTERVAL '{REPORT_HOURS} hours' RETURNING loan_id, project_ref, lender_subject, waiting_id, became""",
                name, report, access_id, became)
            if row is not None:
                return dict(row), True
            row = await connection.fetchrow(
                f"""SELECT loan_id, project_ref, lender_subject, waiting_id, became FROM {self._table}
                    WHERE use_id=$1 AND report=$2 AND access_id=$3 AND became=$4""", name, report, access_id, became)
        return (dict(row), False) if row is not None else None

    async def read(self, *, project_ref: str, loan_id: str, limit: int = 100,
                   replaced: list[str] | None = None) -> list[dict[str, Any]]:
        """``became`` stands at a call the person's own machine made: "allowed" is ours, all else is that machine's word. One of which
        it said nothing for a few minutes is "unknown", never "not done"."""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT access_id, client_id, right_name, operation, refused, at, files,
                           CASE WHEN became='{ALLOWED}' AND at < NOW() - INTERVAL '{SILENT_MINUTES} minutes' THEN '{UNKNOWN}' ELSE became END AS became
                    FROM {self._table}
                    WHERE project_ref=$1 AND loan_id=$2 AND NOT use_id=ANY($4::text[])
                    ORDER BY at DESC, use_id LIMIT $3""",
                project_ref, loan_id, max(1, min(limit, 500)), replaced or [])
        return [{name: json.loads(value) if name == "files" else value for name, value in dict(row).items()
                 if name not in ("became", "files") or value} for row in rows]

    async def _note(self, connection: Any, names: Iterable[str], what: str) -> None:
        await connection.execute(
            f"""INSERT INTO {self._readers} (agent, what)
                SELECT DISTINCT one, $2 FROM unnest($1::text[]) one ORDER BY one ON CONFLICT DO NOTHING""", list(names), what)

    async def note(self, names: Iterable[str], what: str) -> None:
        """The same mark alone, for a call that belongs to no project's record."""
        async with self._pool.acquire() as connection:
            await self._note(connection, names, what)

    async def had_letters(self, *, names: Iterable[str], client_id: str, tools: Iterable[str] = (),
                          mail_tools: Iterable[str] = (), outside: Iterable[str] = ()) -> frozenset[str]:
        """What others wrote and the agent of these names was ever given, in whichever project: ``LETTER``, ``TEXT``, both or
        nothing. It takes along what it read. ``tools``: what reads them, for the calls from before that was kept, and
        ``mail_tools`` those of them that read letters. ``outside``: the rights under which calls of services stand there. Each
        call of one that isn't our own counts: it never said what its answers hold. One whose record is gone counts too."""
        outside = list(outside)
        ours = f"""OR (right_name = ANY($9::text[]) AND NOT EXISTS (
            SELECT 1 FROM {self._servers} one WHERE one.loan_id = used.loan_id AND starts_with(one.connector_id, $10)))""" if outside else ""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"""SELECT what FROM {self._readers} WHERE agent = ANY($1::text[])
                    UNION SELECT CASE WHEN right_name=$5 OR operation = ANY($6::text[]) THEN $7 ELSE $8 END FROM {self._table} used
                    WHERE client_id=$2 AND refused='' AND (right_name = ANY($3::text[]) OR operation = ANY($4::text[]) {ours})""",
                list(names), client_id, sorted(OTHERS_TEXT), list(tools), MAIL_READ, list(mail_tools), LETTER, TEXT,
                *((outside, OUR_SERVERS) if outside else ()))
        return frozenset(row["what"] for row in rows)

    async def prune(self) -> int:
        """Drop what is older than it is kept. Run it once a day."""
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                f"DELETE FROM {self._table} WHERE at < NOW() - make_interval(days => $1) RETURNING 1", KEEP_DAYS)
        return len(rows)


def _number(invocation: str) -> str | None:
    """As it is kept: an agent writes it as it likes, and an index takes no text of any length."""
    if not invocation:
        return None
    return invocation if len(invocation.encode()) <= 200 else f"sha256:{hashlib.sha256(invocation.encode()).hexdigest()}"


def names_of(card: Any, client_id: str) -> tuple[str, ...]:
    """What an agent is known by: its Card's client, and the machine and session the Card was given to. The client is another
    one in each project and after each approval; the session is the one conversation that read."""
    machine, session = asserted_session(card)
    return (f"client:{client_id}", *([f"session:{machine}:{session}"] if machine and session else ()))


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
        own_agents_rights: frozenset[str] = frozenset(),
        settled: Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]] | None = None,
    ) -> None:
        self._loans, self._trace = loans, trace
        self._composition, self._lender_role, self._account = composition, lender_role, account
        self._claim_of, self._asks_each_time, self._offered = claim_of, asks_each_time, offered
        self._chosen, self._counts_for = chosen, counts_for
        self._personal = personal_rights(own_agents_rights)
        self._settled = settled   # what of a record a service of the project has taken over (``old_yeses``)

    async def use(self, *, access_id: str, client_id: str, account_id: str, provider_id: str, claim: str,
                  operation: str) -> ProjectAccountUse:
        """Whose account this call opens, or ``ProjectAccountRefused``."""
        return await self._use(access_id=access_id, client_id=client_id, account_id=account_id,
                               providers=frozenset({provider_id}), claim=claim, operation=operation)

    async def use_right(self, *, access_id: str, client_id: str, account_id: str, providers: frozenset[str],
                        right: str, operation: str) -> ProjectAccountUse:
        """Resolve the tool's right for the provider on this project's named loan."""
        return await self._use(access_id=access_id, client_id=client_id, account_id=account_id,
                               providers=providers, required_right=right, operation=operation)

    async def _use(self, *, access_id: str, client_id: str, account_id: str, providers: frozenset[str],
                   operation: str, claim: str = "", required_right: str = "") -> ProjectAccountUse:
        try:
            loan_id = loan_id_of(account_id)
        except ProjectAccountLoanError as exc:
            raise ProjectAccountRefused(str(exc)) from None
        if not loan_id:
            raise ProjectAccountRefused("project_account_loan_invalid")
        found, project_ref = await self._agent(access_id, client_id)
        loan = await _answer(self._loans.read(project_ref=project_ref, loan_id=loan_id), "project_account_unavailable")
        if loan is None:   # also a record of another project: the caller learns nothing about it
            raise ProjectAccountRefused(LOAN_NOT_FOUND)
        provider_id = loan["provider_id"]
        private = hidden_rights(loan, str(found.caller_card.grantor_subject or ""), self._personal)
        if private:
            if (not set(loan["rights_allowed"]).difference(private) or required_right in private
                    or (claim and any(self._claim_of(provider, right) == claim
                                      for provider in providers | {provider_id} for right in private))):
                raise ProjectAccountRefused(LOAN_NOT_FOUND)
        loan = await self._now(loan)
        if private:
            loan = visible_rights(loan, private)
        if required_right and provider_id in providers:
            claim = self._claim_of(provider_id, required_right)
        right, refusal, held = await self._decide(found, loan, provider_allowed=provider_id in providers,
                                                  claim=claim, required_right=required_right)
        # Written first. A call nobody could look up later is not made.
        trace_right = right or required_right or self._right_for(loan, claim)
        if not trace_right:
            trace_right = MAIL_READ if claim in MAIL_CLAIMS else claim
        await _answer(self._trace.write(
            loan=loan, access_id=access_id, client_id=client_id, right=trace_right, operation=operation,
            refused=refusal.reason if refusal is not None else "", what=LETTER if trace_right == MAIL_READ else TEXT,
            letters=names_of(found.caller_card, client_id) if trace_right in OTHERS_TEXT else ()),
            "project_account_trace_unavailable")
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
        viewer = str(found.caller_card.grantor_subject or "")
        found = []
        for loan in loans:
            private = hidden_rights(loan, viewer, self._personal)
            if right not in private and covers(loan, [right]) and covers(loan := await self._now(loan), [right]):
                found.append(visible_rights(loan, private) if private else loan)
        return found

    async def _now(self, loan: Mapping[str, Any]) -> Mapping[str, Any]:
        return loan if self._settled is None else await _answer(self._settled(loan), "lender_role_unavailable")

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

    async def _decide(self, found: Any, loan: Mapping[str, Any], *, provider_allowed: bool, claim: str,
                      required_right: str = "",
                      ) -> tuple[str, ProjectAccountRefused | None, str]:
        right = held = ""
        try:
            if loan["ended_at"] is not None:
                raise ProjectAccountRefused("project_account_went_over" if loan.get("end_reason") == END_OVER
                                            else "project_account_loan_ended")
            await self._owner_left_it_on(found.caller_card)
            if not provider_allowed:
                raise ProjectAccountRefused("project_account_of_another_service")
            if required_right and not claim:
                raise ProjectAccountRefused("project_account_right_not_offered")
            right = required_right or self._right_for(loan, claim)
            if not covers(loan, [right]):
                raise ProjectAccountRefused("lender_must_allow" if right not in loan["rights_allowed"]
                                            else "project_account_right_not_given")
            await self._agent_may(found, right)
            await self._lender_still_may(loan, found.caller_card)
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

    async def _lender_still_may(self, loan: Mapping[str, Any], card: Any, **about: Any) -> LenderRole:
        """Asked before every call, and always with the Card that calls: a suspended agent's Card is as good as ever here."""
        caller = str(card.grantor_subject or "")
        if not caller:
            raise ProjectAccountRefused("agent_card_not_valid")
        role = await _answer(self._lender_role(loan["project_ref"], loan["lender_subject"], caller,
                                               agent_card=card.access_id, **about),
                             "lender_role_unavailable")
        if role.admin and not role.term:
            raise ProjectAccountRefused("lender_role_unavailable", retryable=True)
        if not role.admin or role.term != loan["lender_term"]:
            await self._end(loan, END_ROLE)
            if role.admin and about:   # still in their role: the project chose anew how it uses this server
                raise ProjectAccountRefused("lender_must_allow_again" if role.chosen else "project_does_not_allow_this")
            raise ProjectAccountRefused("lender_no_longer_member" if about.get("own_agents") else "lender_no_longer_admin")
        if not role.chosen:   # the project may choose it again: the lender's yes stays
            raise ProjectAccountRefused("project_does_not_allow_this")
        if role.agent_suspended:   # until its person restores it; every yes stays
            raise ProjectAccountRefused("agent_suspended")
        if role.paused_until and role.server_way_closed:   # nobody's month is used up, so no day is named; what waits stays
            raise ProjectAccountRefused("project_server_way_closed", retryable=True)
        if role.paused_until:   # it rests and works again by itself
            raise ProjectAccountRefused("project_account_paused", paused_until=role.paused_until)
        return role

    async def _account_still_there(self, loan: Mapping[str, Any], claim: str) -> str:
        account = await _answer(self._account(loan["lender_subject"], loan["provider_id"], loan["account_id"]),
                                "project_account_unavailable")
        if account is None:   # also what a store that is away for a moment answers; a disconnect ends the use itself
            raise ProjectAccountRefused("project_account_unavailable", retryable=True)
        if not same_account(loan, account):
            raise ProjectAccountRefused("lender_must_allow_again")   # the record stays for its owner's new yes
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
