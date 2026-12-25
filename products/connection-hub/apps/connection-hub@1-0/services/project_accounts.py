"""Accounts a project may use: what the application's page, the person's own page and a service on this server ask for.

An owner or admin of a project lets it use an account of their own; every agent of the project can then use it. The
rules stand in ``project_account_loan`` and ``project_account_use``. This module
binds them to this app: its database, the lender's accounts, and the signed question to the application.

Off unless ``connections.project_accounts.enabled`` is true.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .account_lender_proof import (
    ACCOUNT_LENDER_OPERATION, ACCOUNTS_ALLOWED_OPERATION, PAGE_QUESTION_OPERATION, read_account_lender_answer,
    read_page_answer, sign_account_lender_question, sign_accounts_allowed, sign_page_question, told,
)
from connection_hub.bundle_operations import normalize_bundle_operation_result
from connection_hub.delegated_credentials.admission import MIN_SERVICE_SECRET_BYTES
from .project_account_loan import (
    END_ADMIN, END_LENDER, PostgresProjectAccountLoans, ProjectAccountLoanError, call_name, normalized_rights,
)
from .project_account_question import MAX_ACCOUNTS, PostgresProjectAccountQuestions
from .project_account_switch import PostgresProjectAccountSwitch
from .project_account_use import (
    NARROW, LenderRole, PostgresProjectAccountTrace, ProjectAccountDoor, ProjectAccountRefused, claim_held, same_account,
)
from .project_page_questions import PageAllowed, ProjectPageDoor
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
    projects: frozenset[str] = frozenset()   # the only projects this counts for, by their exact names; none without a list
    pages: bool = False   # a page of a project may show something from an account

    @property
    def anywhere(self) -> bool:
        """Whether any project may use accounts here."""
        return self.enabled and bool(self.projects)

    def counts_for(self, project_ref: str) -> bool:
        """Whether a project may use accounts here. Asked before a yes, for what is shown, and at each call.

        Never before something is taken back: that works for every project.
        """
        return self.enabled and project_ref in self.projects

    @classmethod
    def read(cls, connections: Mapping[str, Any]) -> ProjectAccountsConfig:
        raw = connections.get("project_accounts")
        raw = raw if isinstance(raw, Mapping) else {}

        def names(key: str) -> frozenset[str]:
            listed = raw.get(key)
            return frozenset(name for name in (listed if isinstance(listed, (list, tuple)) else ())
                             if isinstance(name, str) and name)
        return cls(raw.get("enabled") is True, names("services"), names("rights"),
                   raw.get("read_documents") is True, names("projects"), raw.get("pages") is True)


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


class LenderQuestion:
    """Asks the application, signed, on a connection of its own. Every kind of silence raises."""

    def __init__(self, *, application: str, secret: Callable[[], Awaitable[str]], tenant: str, project: str,
                 caller: Callable[..., Awaitable[Any]] = call_bundle_operation) -> None:
        self._application, self._secret, self._caller = application, secret, caller
        self._tenant, self._project = tenant, project

    async def __call__(self, project_ref: str, subject: str, *, caller: str = "", for_page: bool = False) -> dict[str, Any]:
        question = sign_account_lender_question(
            **await self._signer(), project_ref=project_ref, subject=subject, caller=caller, for_page=for_page)
        return read_account_lender_answer(question, await self._send(ACCOUNT_LENDER_OPERATION, question))

    async def tell(self, project_ref: str, subject: str, accounts: list[dict[str, Any]]) -> None:
        """The application tells the people whose agents are there; it raises when it didn't say that it did."""
        news = sign_accounts_allowed(**await self._signer(), project_ref=project_ref, subject=subject, accounts=accounts)
        if not told(news, await self._send(ACCOUNTS_ALLOWED_OPERATION, news)):
            raise RuntimeError("accounts_allowed_not_told")

    async def page(self, project_ref: str, artifact: str, person: str) -> PageAllowed:
        """What an admin allowed this page to show, for a person of the project; a refusal when it is nothing."""
        question = sign_page_question(**await self._signer(), project_ref=project_ref, artifact=artifact, subject=person)
        said = read_page_answer(question, await self._send(PAGE_QUESTION_OPERATION, question))
        if said is None:
            raise ProjectAccountRefused("page_not_allowed")
        return PageAllowed(**said)

    async def _signer(self) -> dict[str, str]:
        secret = (await self._secret()).strip()
        if not self._application or len(secret.encode()) < MIN_SERVICE_SECRET_BYTES:
            raise RuntimeError("account_lender_question_not_configured")
        return {"secret": secret, "application": self._application, "tenant": self._tenant, "project": self._project}

    async def _send(self, operation: str, data: dict[str, Any]) -> Any:
        # Wrapped in ``data``: the platform puts its own ``request`` over a field of that name beside it.
        return normalize_bundle_operation_result(operation, await self._caller(
            bundle_id=self._application, operation=operation, data={"data": data}, route="public", http_method="POST"))


class ProjectAccounts:
    """What people may do. ``owner`` is the signed-in person, from the session and never from the request."""

    def __init__(self, *, loans: PostgresProjectAccountLoans, questions: PostgresProjectAccountQuestions,
                 trace: PostgresProjectAccountTrace, lender: Callable[..., Awaitable[dict[str, Any]]],
                 tell: Callable[[str, str, list[dict[str, Any]]], Awaitable[None]],
                 accounts_of: Callable[[str], Any], claim_of: Callable[[str, str], str], offered: frozenset[str],
                 counts_for: Callable[[str], bool]) -> None:
        self._loans, self._questions, self._trace, self._lender = loans, questions, trace, lender
        self._accounts_of, self._claim_of, self._offered, self._tell = accounts_of, claim_of, offered, tell
        self._counts_for = counts_for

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
        return {"ok": True, "rights_offered": sorted(self._offered) if self._counts_for(project_ref) else [], "loans": [
            await self._shown(loan, owner) for loan in await self._loans.open_in_project(project_ref)]}

    async def mine(self, *, owner: str) -> dict[str, Any]:
        """In which projects the person's own accounts are used."""
        return {"ok": True, "loans": [
            {"loan_id": loan["loan_id"], "project_ref": loan["project_ref"], "provider_id": loan["provider_id"],
             "account_id": loan["account_id"], "rights": list(loan["rights"])}
            for loan in await self._loans.open_of_lender(owner)]}

    async def for_agents_owner(self, *, project_ref: str) -> list[dict[str, Any]]:
        """What the project's agents may use, for a person who has one there: who allowed which account, how far."""
        if not self._counts_for(project_ref):
            return []
        return [{name: shown[name] for name in ("loan_id", "provider_id", "name", "lender_subject", "rights", "state")}
                for shown in [await self._shown(loan, "") for loan in await self._loans.open_in_project(project_ref)]
                if shown["rights"]]

    async def trace(self, *, owner: str, project_ref: str, loan_id: str) -> dict[str, Any]:
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is None or loan["lender_subject"] != owner:
            await self._role(project_ref, owner)
        rows = await self._trace.read(project_ref=project_ref, loan_id=loan_id)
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
            {"provider_id": row["provider_id"], "name": _name(account), "rights": row["rights"]}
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
        try:   # before it is saved: no account is used that the agents' owners were not told of
            await self._tell(asked["project_ref"], owner, named)
        except Exception as exc:  # noqa: BLE001 - not told is not allowed
            LOGGER.warning("[connection-hub.project-accounts] the project was not told: %s", type(exc).__name__)
            raise ProjectAccountRefused("project_not_told", retryable=True) from None
        saved = await self._loans.allow_all([
            {**row, "project_ref": asked["project_ref"], "lender_subject": owner, "lender_term": role["term"]}
            for row in asked["accounts"]])
        return {"ok": True, "allowed": True, "project_ref": asked["project_ref"],
                "loans": [loan["loan_id"] for loan in saved]}

    async def lower(self, *, owner: str, project_ref: str, loan_id: str, rights: Any) -> dict[str, Any]:
        """Set the level within what the lender allowed. For any owner or admin."""
        await self._role(project_ref, owner)
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is None:
            raise ProjectAccountRefused("project_account_loan_not_found")
        saved = await self._loans.set_rights(project_ref=project_ref, loan_id=loan_id, rights=rights, changed_by=owner,
                                             expected_revision=loan["revision"])
        return {"ok": True, "loan": await self._shown(saved, owner)}

    async def end(self, *, owner: str, project_ref: str, loan_id: str) -> dict[str, Any]:
        """The lender ends it at any time, also when the application is away. Anybody else must be owner or admin."""
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        own = loan is not None and loan["lender_subject"] == owner
        if not own:
            await self._role(project_ref, owner)
        await self._loans.end(project_ref=project_ref, loan_id=loan_id, ended_by=owner,
                              reason=END_LENDER if own else END_ADMIN)
        return {"ok": True, "ended": True}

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
        usable = account is not None and account.connected and same_account(loan, account)
        return {"loan_id": loan["loan_id"], "call_name": call_name(loan["loan_id"]), "provider_id": loan["provider_id"],
                "name": _name(account), "lender_subject": loan["lender_subject"], "mine": mine,
                "rights": list(loan["rights"]), "rights_allowed": list(loan["rights_allowed"]),
                "state": "active" if usable else "sign_in_needed",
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


def lender_role(ask: Callable[..., Awaitable[dict[str, Any]]]) -> Callable[[str, str, str], Awaitable[LenderRole]]:
    async def role(project_ref: str, subject: str, caller: str) -> LenderRole:
        answer = await ask(project_ref, subject, caller=caller)
        return LenderRole(answer["admin"], answer["term"], answer["paused_until"])
    return role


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
    "LenderQuestion", "PAGE_PARAMETER", "ProjectAccounts", "ProjectPageDoor", "ProjectAccountsConfig", "answered", "claims_by_right",
    "lender_role", "refused", "unavailable", "use_account",
]
