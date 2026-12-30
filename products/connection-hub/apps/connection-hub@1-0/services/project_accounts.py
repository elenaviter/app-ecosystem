"""Accounts a project may use: what the application's page, the person's own page and a service on this server ask for.

An owner or admin of a project can give agents rights on their own account. Personal rights reach their own agents.
The rules stand in ``project_account_loan`` and ``project_account_use``. This module
binds them to this app: its database, the lender's accounts, and the signed question to the application.

Off unless ``connections.project_accounts.enabled`` is true.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .account_lender_proof import (
    ACCOUNT_LENDER_OPERATION, ACCOUNT_LENDERS_OPERATION, ACCOUNT_USES_OPERATION, ACCOUNTS_ALLOWED_OPERATION,
    EXECUTION_RECEIPT_OPERATION, MAX_ASKED, MAX_USES, receipt_heard, sign_execution_receipt,
    SERVICES_CHANGED_OPERATION, WAITING_CALL_OPERATION, read_account_lender_answer, read_standing_answer, read_uses_answer,
    sign_account_lender_question, sign_accounts_allowed, sign_services_changed, sign_standing_question, sign_uses_question,
    sign_waiting_call_changed, told,
)
from connection_hub.bundle_operations import normalize_bundle_operation_result
from connection_hub.delegated_credentials.admission import MIN_SERVICE_SECRET_BYTES
from .other_mailbox import CLAIM as OTHER_MAIL_CLAIM, PROVIDER as OTHER_MAIL_PROVIDER
from .project_account_loan import (
    END_ADMIN, END_LENDER, PostgresProjectAccountLoans, ProjectAccountLoanError, call_name, normalized_rights,
)
from .project_account_question import MAX_ACCOUNTS, PostgresProjectAccountQuestions
from .project_account_switch import PostgresProjectAccountSwitch
from .project_account_use import (
    LOAN_NOT_FOUND, MAIL_CLAIMS, MAIL_OPERATIONS, MAIL_READ, NARROW, LenderRole, PostgresProjectAccountTrace,
    ProjectAccountDoor, ProjectAccountRefused, claim_held, hidden_rights, personal_rights, same_account,
)
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import call_bundle_operation, current_peer_caller_bundle_id

LOGGER = logging.getLogger("kdcube.connection_hub.project_accounts")
PAGE_PARAMETER = "project_accounts_question"

_NOT_FOUND = {"project_account_loan_not_found", "project_account_question_gone"}
_FORBIDDEN = {"project_account_owner_or_admin_required", "project_account_service_required", "project_accounts_off",
              "project_account_requires_person", "project_account_no_agent_here"}


def refused(code: str, **details: Any) -> dict[str, Any]:
    status = 404 if code in _NOT_FOUND else 403 if code in _FORBIDDEN else 409
    return {"ok": False, "error": code, "status": status, **details}


def unavailable(code: str) -> dict[str, Any]:
    return {"ok": False, "error": code, "status": 503, "retryable": True}


@dataclass(frozen=True)
class ProjectAccountsConfig:
    enabled: bool
    services: frozenset[str]
    rights: frozenset[str] = frozenset()   # what may be allowed and used so far
    read_documents: bool = False   # agents read a document through this app itself
    own_agents_rights: frozenset[str] = frozenset()
    mail_settings_incomplete: bool = False

    @property
    def mail_enabled(self) -> bool:
        return MAIL_READ in self.rights and MAIL_READ in self.own_agents_rights

    def counts_for(self, project_ref: str) -> bool:
        """Whether accounts are used here at all: for every project or, with the one switch off, for none. Its people decide
        the rest. Asked before a yes, for what is shown, and at each call; never before something is taken back.
        """
        return self.enabled and bool(project_ref)

    @classmethod
    def read(cls, connections: Mapping[str, Any]) -> ProjectAccountsConfig:
        raw = connections.get("project_accounts")
        raw = raw if isinstance(raw, Mapping) else {}

        def names(key: str) -> frozenset[str]:
            listed = raw.get(key)
            return frozenset(name for name in (listed if isinstance(listed, (list, tuple)) else ())
                             if isinstance(name, str) and name)
        rights, personal = names("rights"), names("own_agents_rights")
        incomplete = (MAIL_READ in rights) != (MAIL_READ in personal)
        if incomplete:
            rights = rights - {MAIL_READ}
        return cls(raw.get("enabled") is True, names("services"), rights,
                   raw.get("read_documents") is True, personal, incomplete)


def claims_by_right(connections: Mapping[str, Any]) -> Callable[[str, str], str]:
    """The provider's own right behind one of ours, from the catalog: ``mail:read`` at Google is ``gmail:read``.

    A right the catalog doesn't translate is the provider's own name, when that provider has it. Where the catalog has a
    narrower one that is enough (``NARROW``), that one is meant.
    """
    delegated = connections.get("delegated_to_kdcube")
    providers = delegated.get("providers") if isinstance(delegated, Mapping) else None
    providers = providers if isinstance(providers, Mapping) else {}
    named: dict[tuple[str, str], set[str]] = {}

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            rows = node.get("connected_accounts")
            if isinstance(node.get("grant"), str) and isinstance(rows, (list, tuple)):
                for row in rows:
                    if isinstance(row, Mapping):
                        named.setdefault((str(row.get("provider_id") or ""), node["grant"]), set()).update(
                            str(claim) for claim in row.get("claims") or ())
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(connections.get("delegated_credentials"))

    def claim_of(provider_id: str, right: str) -> str:
        if provider_id == OTHER_MAIL_PROVIDER:
            return OTHER_MAIL_CLAIM if right == MAIL_READ else ""
        provider = providers.get(provider_id)
        claims = provider.get("claims") if isinstance(provider, Mapping) else None
        claims = claims if isinstance(claims, (Mapping, list, tuple)) else ()
        if NARROW.get((provider_id, right)) in claims:
            return NARROW[provider_id, right]
        found = named.get((provider_id, right))
        if found:
            return next(iter(found)) if len(found) == 1 else ""   # two at once: which one is meant is never guessed
        return right if right in claims else ""

    return claim_of


HINT_SECONDS = 5.0


class LenderQuestion:
    """Asks the application, signed, on a connection of its own. Every kind of silence raises."""

    def __init__(self, *, application: str, secret: Callable[[], Awaitable[str]], tenant: str, project: str,
                 caller: Callable[..., Awaitable[Any]] = call_bundle_operation) -> None:
        self._application, self._secret, self._caller = application, secret, caller
        self._tenant, self._project = tenant, project

    async def __call__(self, project_ref: str, subject: str, *, caller: str = "", for_page: bool = False,
                       service: str = "", own_agents: bool = False, agent_card: str = "") -> dict[str, Any]:
        question = sign_account_lender_question(
            **await self._signer(), project_ref=project_ref, subject=subject, caller=caller, for_page=for_page,
            service=service, own_agents=own_agents, agent_card=agent_card)
        return read_account_lender_answer(question, await self._send(ACCOUNT_LENDER_OPERATION, question))

    async def standing(self, asked: list[dict[str, Any]]) -> list[str]:
        """The lenders' terms now, for many yeses with one question."""
        terms: list[str] = []
        for start in range(0, len(asked), MAX_ASKED):
            question = sign_standing_question(**await self._signer(), asked=asked[start:start + MAX_ASKED])
            terms += read_standing_answer(question, await self._send(ACCOUNT_LENDERS_OPERATION, question))
        return terms

    async def uses(self, project_ref: str, caller: str, asked: list[dict[str, Any]]) -> list[LenderRole]:
        """For many services of one project what a question about each alone would say."""
        found: list[LenderRole] = []
        for start in range(0, len(asked), MAX_USES):
            question = sign_uses_question(**await self._signer(), project_ref=project_ref, caller=caller, asked=asked[start:start + MAX_USES])
            found += map(_role, read_uses_answer(question, await self._send(ACCOUNT_USES_OPERATION, question)))
        return found

    async def tell(self, project_ref: str, subject: str, accounts: list[dict[str, Any]]) -> None:
        """The application tells the people whose agents are there; it raises when it didn't say that it did."""
        news = sign_accounts_allowed(**await self._signer(), project_ref=project_ref, subject=subject, accounts=accounts)
        if not told(news, await self._send(ACCOUNTS_ALLOWED_OPERATION, news)):
            raise RuntimeError("accounts_allowed_not_told")

    async def changed(self, project_ref: str, subject: str, own_agents: bool = False) -> None:
        """Running agents ask again what they may use. A hint after the change: without it they hear at their next start."""
        try:
            news = sign_services_changed(**await self._signer(), project_ref=project_ref, subject=subject, own_agents=own_agents)
            async with asyncio.timeout(HINT_SECONDS):   # the person's page waits for this
                heard = await self._send(SERVICES_CHANGED_OPERATION, news)
            if not told(news, heard):
                raise RuntimeError("services_changed_not_told")
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-accounts] running agents were not told: %s", type(exc).__name__)

    async def waiting_call(self, row: Mapping[str, Any]) -> None:
        """The owner's pages and the agent hear that a call waits, or what became of it. A hint after the change, like ``changed``."""
        try:
            news = sign_waiting_call_changed(**await self._signer(), project_ref=row["project_ref"], subject=row["lender_subject"],
                                             id=row["id"], machine_id=row["machine_id"], session_id=row["session_id"], state=row["state"])
            async with asyncio.timeout(HINT_SECONDS):
                heard = await self._send(WAITING_CALL_OPERATION, news)
            if not told(news, heard):
                raise RuntimeError("waiting_call_not_told")
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-accounts] a waiting call was not told: %s", type(exc).__name__)

    async def server_traffic(self, row: Mapping[str, Any]) -> bool:
        """The receipt of one call that ran through this server by its owner's choice; whether the application has it now."""
        receipt = sign_execution_receipt(
            **await self._signer(), project_ref=row["project_ref"], owner=row["owner"], id=row["id"],
            executed_at=int(row["executed_at"].timestamp()), bytes_sent=row["bytes_sent"], bytes_received=row["bytes_received"])
        async with asyncio.timeout(HINT_SECONDS):
            return receipt_heard(receipt, await self._send(EXECUTION_RECEIPT_OPERATION, receipt))

    async def _signer(self) -> dict[str, str]:
        secret = (await self._secret()).strip()
        if not self._application or len(secret.encode()) < MIN_SERVICE_SECRET_BYTES:
            raise RuntimeError("account_lender_question_not_configured")
        return {"secret": secret, "application": self._application, "tenant": self._tenant, "project": self._project}

    async def _send(self, operation: str, data: dict[str, Any]) -> Any:
        # Wrapped in ``data``: the platform puts its own ``request`` over a field of that name beside it.
        return normalize_bundle_operation_result(operation, await self._caller(
            bundle_id=self._application, operation=operation, data={"data": data}, route="public", http_method="POST"))


async def still_given(ask: Callable[[list[dict[str, Any]]], Awaitable[list[str]]], loans: list[Mapping[str, Any]],
                      service_of: Callable[[Mapping[str, Any]], str] = lambda loan: "") -> set[str] | None:
    """The ``loan_id`` of each yes that still counts, or None while the application can't be asked.

    A yes is over for good once the application's word for its lender there is another: they left or lost their role, or the
    project took the service off. No call opens it, so no page tells it.
    """
    if not loans:
        return set()
    try:
        terms = await ask([{"project_ref": loan["project_ref"], "subject": loan["lender_subject"], "service": service_of(loan),
                            "own_agents": bool(loan.get("own_agents"))} for loan in loans])
    except Exception as exc:  # noqa: BLE001 - its kind only
        LOGGER.warning("[connection-hub.project-accounts] no answer about the yeses: %s", type(exc).__name__)
        return None
    return {loan["loan_id"] for loan, term in zip(loans, terms, strict=True) if term and term == loan["lender_term"]}


class ProjectAccounts:
    """What people may do. ``owner`` is the signed-in person, from the session and never from the request."""

    def __init__(self, *, loans: PostgresProjectAccountLoans, questions: PostgresProjectAccountQuestions,
                 trace: PostgresProjectAccountTrace, lender: Callable[..., Awaitable[dict[str, Any]]],
                 tell: Callable[[str, str, list[dict[str, Any]]], Awaitable[None]],
                 accounts_of: Callable[[str], Any], claim_of: Callable[[str, str], str], offered: frozenset[str],
                 counts_for: Callable[[str], bool],
                 standing: Callable[[list[dict[str, Any]]], Awaitable[list[str]]],
                 changed: Callable[..., Awaitable[None]], own_agents_rights: frozenset[str] = frozenset()) -> None:
        self._loans, self._questions, self._trace, self._lender = loans, questions, trace, lender
        self._standing, self._changed = standing, changed
        self._accounts_of, self._claim_of, self._offered, self._tell = accounts_of, claim_of, offered, tell
        self._counts_for = counts_for
        self._personal = personal_rights(own_agents_rights)

    def _visible(self, loan: Mapping[str, Any], viewer: str) -> bool:
        private = hidden_rights(loan, viewer, self._personal)
        return (bool(viewer) and viewer == loan["lender_subject"]) or bool(set(loan["rights_allowed"]) - private)

    async def _role(self, project_ref: str, owner: str, *, for_page: bool = False) -> dict[str, Any]:
        """The person's role now; a refusal when they are no owner or admin."""
        try:
            role = await self._lender(project_ref, owner, for_page=for_page)
        except Exception as exc:  # noqa: BLE001 - no answer is a no
            LOGGER.warning("[connection-hub.project-accounts] no answer about a role: %s", type(exc).__name__)
            raise ProjectAccountRefused("lender_role_unavailable", retryable=True) from None
        if not role["admin"]:
            raise ProjectAccountRefused("project_account_owner_or_admin_required")
        return role

    async def _may_allow(self, project_ref: str, owner: str, *, for_page: bool = False) -> dict[str, Any]:
        """Their role, in a project that may use accounts here: nobody says yes for one that can't."""
        role = await self._role(project_ref, owner, for_page=for_page)
        if not self._counts_for(project_ref):
            raise ProjectAccountRefused("project_accounts_off")
        return role

    async def read(self, *, owner: str, project_ref: str) -> dict[str, Any]:
        """The project's accounts with their levels, for its owners and admins. They see and end them also where no
        account can be used now; no right is offered there."""
        await self._role(project_ref, owner)
        loans, checked = await self._given([loan for loan in await self._loans.open_in_project(project_ref)
                                           if self._visible(loan, owner)])
        offered = self._offered if self._counts_for(project_ref) else frozenset()
        return {"ok": True, "rights_offered": sorted(offered), "own_agents_rights": sorted(offered & self._personal),
                "checked": checked, "loans": [{**await self._shown(loan, owner), **({} if checked else {"state": "unknown"})}
                                              for loan in loans]}

    async def _given(self, loans: list[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], bool]:
        """Those that still count, and whether the application could be asked. If not, all of them, so that they can be ended."""
        given = await still_given(self._standing, loans)
        return (loans, False) if given is None else ([loan for loan in loans if loan["loan_id"] in given], True)

    async def mine(self, *, owner: str) -> dict[str, Any]:
        """In which projects the person's own accounts are used. While ``checked`` is false nobody knows which still count."""
        loans, checked = await self._given(await self._loans.open_of_lender(owner))
        return {"ok": True, "checked": checked, "loans": [
            {"loan_id": loan["loan_id"], "project_ref": loan["project_ref"], "provider_id": loan["provider_id"],
             "account_id": loan["account_id"], "rights": list(loan["rights"])} for loan in loans]}

    async def for_agents_owner(self, *, project_ref: str, owner: str = "") -> list[dict[str, Any]]:
        """What the project's agents may use, for a person who has one there: who allowed which account, how far."""
        if not self._counts_for(project_ref):
            return []
        loans, checked = await self._given([loan for loan in await self._loans.open_in_project(project_ref)
                                           if self._visible(loan, owner)])
        return [{name: shown[name] for name in ("loan_id", "provider_id", "name", "lender_subject", "rights", "state")}
                for shown in [await self._shown(loan, owner) for loan in (loans if checked else [])]
                if shown["rights"]]

    async def trace(self, *, owner: str, project_ref: str, loan_id: str) -> dict[str, Any]:
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is None or loan["lender_subject"] != owner:
            await self._role(project_ref, owner)
        if loan is None or not self._visible(loan, owner):
            raise ProjectAccountRefused(LOAN_NOT_FOUND)
        rows = await self._trace.read(project_ref=project_ref, loan_id=loan_id)
        if owner != loan["lender_subject"]:
            provider_claims = {claim for right in self._personal
                               if (claim := self._claim_of(loan["provider_id"], right))}
            private = self._personal | MAIL_CLAIMS | provider_claims
            rows = [row for row in rows if row.get("right_name") not in private
                    and row.get("operation") not in MAIL_OPERATIONS]
        return {"ok": True, "uses": [{**row, "at": row["at"].isoformat()} for row in rows]}

    async def open(self, *, owner: str, session: str, project_ref: str, wanted: Any) -> dict[str, Any]:
        """Keep the question for this person's browser. Nothing is allowed yet."""
        if not isinstance(wanted, list) or not 1 <= len(wanted) <= MAX_ACCOUNTS:
            raise ProjectAccountLoanError("project_account_question_invalid")
        await self._may_allow(project_ref, owner)
        held = {(loan["lender_subject"], loan["account_id"]): loan
                for loan in await self._loans.open_in_project(project_ref)}
        asked = []
        for row in wanted:
            if not isinstance(row, Mapping) or set(row) != {"account_id", "rights"}:
                raise ProjectAccountLoanError("project_account_question_invalid")
            rights = normalized_rights(row["rights"])
            if not rights:
                raise ProjectAccountLoanError("project_account_rights_required")
            account = await self._own(owner, row["account_id"], rights)
            before = held.get((owner, account.account_id))
            asked.append({"provider_id": account.provider_id, "account_id": account.account_id,
                          "incarnation": account.incarnation, "rights": list(rights),
                          "expected_revision": before["revision"] if before else 0})
        name = await self._questions.ask(project_ref=project_ref, owner_subject=owner, session=session, accounts=asked)
        return {"ok": True, "question": name}

    async def question(self, *, owner: str, session: str, name: str) -> dict[str, Any]:
        """What the page shows: the project's name from the application, the accounts from the person's own."""
        asked = await self._questions.read(name, owner_subject=owner, session=session)
        if asked is None:
            raise ProjectAccountRefused("project_account_question_gone")
        role = await self._may_allow(asked["project_ref"], owner, for_page=True)
        accounts = [(row, await self._own(owner, row["account_id"], row["rights"], row)) for row in asked["accounts"]]
        return {"ok": True, "project_title": role["project_title"], "accounts": [
            {"provider_id": row["provider_id"], "name": _name(account), "rights": row["rights"],
             **({"own_agents_rights": sorted(private)} if (private := self._personal.intersection(row["rights"])) else {})}
            for row, account in accounts]}

    async def answer(self, *, owner: str, session: str, name: str, allow: bool) -> dict[str, Any]:
        """The one answer. A yes checks everything again and saves all accounts or none."""
        asked = await self._questions.take(name, owner_subject=owner, session=session)
        if asked is None:
            raise ProjectAccountRefused("project_account_question_gone")
        if allow is not True:
            return {"ok": True, "allowed": False, "project_ref": asked["project_ref"]}
        named = [{"provider_id": row["provider_id"], "rights": list(row["rights"]),
                  "name": _name(await self._own(owner, row["account_id"], row["rights"], row))} for row in asked["accounts"]]
        role = await self._may_allow(asked["project_ref"], owner)
        project_ref = asked["project_ref"]
        shared = [{**row, "rights": visible} for row in named
                  if (visible := [right for right in row["rights"] if right not in self._personal])]
        removed_shared = False
        if not shared and any(row["expected_revision"] for row in asked["accounts"]):
            replacing = {(row["provider_id"], row["account_id"]) for row in asked["accounts"]}
            removed_shared = any(loan["lender_subject"] == owner
                                 and (loan["provider_id"], loan["account_id"]) in replacing
                                 and not self._personal.issuperset(loan["rights"])
                                 for loan in await self._loans.open_in_project(project_ref))
        try:   # before it is saved: no shared account is used that the agents' owners were not told of
            if shared:
                await self._tell(project_ref, owner, shared)
        except Exception as exc:  # noqa: BLE001 - not told is not allowed
            LOGGER.warning("[connection-hub.project-accounts] the project was not told: %s", type(exc).__name__)
            raise ProjectAccountRefused("project_not_told", retryable=True) from None
        saved = await self._loans.allow_all([
            {**row, "project_ref": project_ref, "lender_subject": owner, "lender_term": role["term"]}
            for row in asked["accounts"]])
        await self._changed(project_ref, owner, not (shared or removed_shared))
        return {"ok": True, "allowed": True, "project_ref": project_ref,
                "loans": [loan["loan_id"] for loan in saved]}

    async def lower(self, *, owner: str, project_ref: str, loan_id: str, rights: Any) -> dict[str, Any]:
        """Set the level within what the lender allowed. For any owner or admin. While accounts are off only less, never more."""
        await self._role(project_ref, owner)
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is None or not self._visible(loan, owner):
            raise ProjectAccountRefused(LOAN_NOT_FOUND)
        wanted = self._preserve_personal(loan, owner, rights)
        if not self._counts_for(project_ref) and not set(wanted) <= set(loan["rights"]):
            raise ProjectAccountRefused("project_accounts_off")
        saved = await self._loans.set_rights(project_ref=project_ref, loan_id=loan_id, rights=wanted, changed_by=owner,
                                             expected_revision=loan["revision"])
        await self._change_hint(project_ref, owner, loan)
        return {"ok": True, "loan": await self._shown(saved, owner)}

    async def end(self, *, owner: str, project_ref: str, loan_id: str) -> dict[str, Any]:
        """The lender ends it at any time, also when the application is away. Anybody else must be owner or admin."""
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        own = loan is not None and loan["lender_subject"] == owner
        if not own:
            await self._role(project_ref, owner)
        if loan is None or not self._visible(loan, owner):
            raise ProjectAccountRefused(LOAN_NOT_FOUND)
        private = hidden_rights(loan, owner, self._personal)
        if private.intersection(loan["rights_allowed"]):
            await self._loans.set_rights(project_ref=project_ref, loan_id=loan_id, changed_by=owner,
                                         rights=sorted(private.intersection(loan["rights"])), revoke_except=private,
                                         expected_revision=loan["revision"])
        else:
            await self._loans.end(project_ref=project_ref, loan_id=loan_id, ended_by=owner,
                                  reason=END_LENDER if own else END_ADMIN)
        await self._change_hint(project_ref, owner, loan)
        return {"ok": True, "ended": True}

    def _preserve_personal(self, loan: Mapping[str, Any], owner: str, rights: Any) -> list[str]:
        wanted = normalized_rights(rights)
        private = hidden_rights(loan, owner, self._personal)
        if private.intersection(wanted):
            raise ProjectAccountRefused(LOAN_NOT_FOUND)
        return sorted(set(wanted) | private.intersection(loan["rights"]))

    async def _change_hint(self, project_ref: str, owner: str, loan: Mapping[str, Any]) -> None:
        private_only = bool(loan["rights_allowed"]) and self._personal.issuperset(loan["rights_allowed"])
        await self._changed(project_ref, owner, private_only)

    async def _own(self, owner: str, account_id: Any, rights: Any, asked: Mapping[str, Any] | None = None) -> Any:
        """The person's own account, signed in, with every one of these rights at its provider."""
        account = (await self._accounts_of(owner).get_account(account_id)
                   if isinstance(account_id, str) and account_id else None)
        if account is None or (asked is not None and not same_account(asked, account)):
            raise ProjectAccountRefused("project_account_not_yours")
        if not account.connected or not account.incarnation:
            raise ProjectAccountRefused("lender_must_sign_in_again")
        for right in rights:
            if right not in self._offered:
                raise ProjectAccountRefused("project_account_right_not_offered")
            claim = self._claim_of(account.provider_id, right)
            if not claim:
                raise ProjectAccountRefused("project_account_right_unknown")
            if not claim_held(account, claim):
                raise ProjectAccountRefused("lender_must_allow_at_the_provider")
        return account

    async def _shown(self, loan: Mapping[str, Any], viewer: str) -> dict[str, Any]:
        mine, account = loan["lender_subject"] == viewer, None
        try:
            account = await self._accounts_of(loan["lender_subject"]).get_account(loan["account_id"])
        except Exception as exc:  # noqa: BLE001 - the row stays, so that it can still be ended
            LOGGER.warning("[connection-hub.project-accounts] an account can't be read: %s", type(exc).__name__)
        connected = account is not None and account.connected
        usable = connected and same_account(loan, account)
        private = hidden_rights(loan, viewer, self._personal)
        return {"loan_id": loan["loan_id"], "call_name": call_name(loan["loan_id"]), "provider_id": loan["provider_id"],
                "name": _name(account), "lender_subject": loan["lender_subject"], "mine": mine,
                "rights": [right for right in loan["rights"] if right not in private],
                "rights_allowed": [right for right in loan["rights_allowed"] if right not in private],
                "state": "active" if usable else "sign_in_needed",
                "allow_again": connected and not usable,   # connected anew: its person has to say yes to it once more
                **({"account_id": loan["account_id"]} if mine else {})}


def _name(account: Any) -> str:
    return (account.email or account.workspace or account.display_name) if account is not None else ""


async def answered(work: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    """One operation's answer: its result, its refusal by name, or "not available now"."""
    try:
        return await work
    except ProjectAccountRefused as exc:
        if exc.retryable:
            return unavailable(exc.reason)
        return refused(exc.reason, **({"paused_until": exc.paused_until} if exc.paused_until else {}))
    except ProjectAccountLoanError as exc:
        return refused(str(exc))
    except Exception as exc:  # noqa: BLE001 - the cause may hold an address, so only its kind is logged
        LOGGER.warning("[connection-hub.project-accounts] not available: %s", type(exc).__name__)
        return unavailable("project_accounts_unavailable")


def lender_role(ask: Callable[..., Awaitable[dict[str, Any]]]) -> Callable[..., Awaitable[LenderRole]]:
    async def role(project_ref: str, subject: str, caller: str, **about: Any) -> LenderRole:
        return _role(await ask(project_ref, subject, caller=caller, **about))
    return role


def _role(answer: Mapping[str, Any]) -> LenderRole:
    removed = answer.get("without_asking_removed")
    return LenderRole(answer["admin"], answer["term"], answer["paused_until"], answer["chosen"], answer["service_name"],
                      answer.get("without_asking") or {}, answer.get("agent", ""), answer.get("an_hour") or {}, answer.get("machine_key", ""),
                      an_hour_default=answer.get("an_hour_default") is True,
                      removed_ticks=frozenset(removed) if isinstance(removed, list) else None,
                      allowed_tools=frozenset(allowed) if isinstance(allowed := answer.get("allowed_tools"), list) else allowed,
                      rights_changes_ready=answer.get("rights_changes_ready") is True,
                      machine_label=answer.get("machine_label", ""), server_only=answer.get("server_only") is True,
                      server_traffic_left=answer.get("server_traffic_left"), server_way_closed=answer.get("server_way_closed") is True,
                      agent_suspended=answer.get("agent_suspended") is True)


async def use_account(door: ProjectAccountDoor, config: ProjectAccountsConfig, data: Mapping[str, Any]) -> dict[str, Any]:
    """For a service on this server only: whose account this call opens. The answer holds no key."""
    if current_peer_caller_bundle_id() not in config.services:
        return refused("project_account_service_required")
    asked = {name: data.get(name) for name in ("access_id", "client_id", "account_id", "provider_id", "claim", "operation")}
    if any(not isinstance(value, str) or not value or len(value) > 512 for value in asked.values()):
        return refused("project_account_call_invalid")

    async def use() -> dict[str, Any]:
        used = await door.use(**asked)
        return {"ok": True, "lender_subject": used.lender_subject, "provider_id": used.provider_id,
                "account_id": used.account_id, "claim": used.claim}
    return await answered(use())


__all__ = [
    "LenderQuestion", "PAGE_PARAMETER", "ProjectAccounts", "ProjectAccountsConfig", "answered", "claims_by_right",
    "lender_role", "refused", "unavailable", "use_account",
]
