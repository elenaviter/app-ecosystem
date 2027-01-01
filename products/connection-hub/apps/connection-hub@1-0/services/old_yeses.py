# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""How a yes from before the services of a project (``project_account_loan``) goes over to the new record.

A project never had to list Mail for it. So nothing here happens until its owner or admin adds the kind and chooses how it is used:

- not on the list, or nothing chosen yet: the old way goes on unchanged;
- Personal: each person's old yes becomes a record for their own agents alone, with the tools that do what the old right did.
  Only when that record and its Card stand does the old right end. Whatever goes wrong before leaves the old way as it was,
  and a no said meanwhile counts: the new record ends again;
- Shared or Off: the old right ends. The page has said so before, by the number of people.

The catalog says which old right a tool takes over (``takes_over: mail:read``), so each kind goes for itself: Mail takes the mail of
an account and leaves its documents where they are. An application that doesn't say how a kind is used changes nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .project_account_loan import END_LENDER, ProjectAccountLoanError
from .project_account_use import ProjectAccountRefused, same_account
from .project_accounts import still_given
from .project_server_loan import ServerMarks, incarnation_of
from .project_server_use import same_service
from .said_yeses import access_of, gone_over

LOGGER = logging.getLogger("kdcube.connection_hub.old_yeses")
SYSTEM = "connection-hub"
MOVE_SECONDS = 8.0   # a list waits no longer; what isn't done then is done at the next one
_RUNNING: set[asyncio.Task[Any]] = set()
PERSONAL, SHARED, OFF = "personal", "shared", "off"


@dataclass(frozen=True)
class Successor:
    """A kind that takes over an old right: its name in a project, and by provider the tools that do what the right did."""

    right: str
    service: str
    tools: Mapping[str, frozenset[str]]
    entry_id: Callable[[str, str], str]   # (provider, account) -> the entry's id


class OldYeses:
    """``successors()`` reads the catalog. ``lender`` asks the application, ``standing`` for many at once. ``entry(owner, id)``
    answers the person's entry with its tools of now; ``account(owner, id)`` the connected account."""

    def __init__(self, *, old: Any, new: Any, cards: Any, successors: Callable[[], Awaitable[Iterable[Successor]]],
                 lender: Callable[..., Awaitable[Mapping[str, Any]]], standing: Callable[..., Awaitable[list[str]]],
                 entry: Callable[[str, str], Awaitable[Any]], account: Callable[[str, str], Awaitable[Any]],
                 secret: Callable[[], Awaitable[str]], changed: Callable[..., Awaitable[None]],
                 personal: frozenset[str], claim_of: Callable[[str, str], str] = lambda _provider, right: right) -> None:
        self._old, self._new, self._cards, self._successors = old, new, cards, successors
        self._lender, self._standing, self._entry, self._account = lender, standing, entry, account
        self._secret, self._changed, self._personal = secret, changed, personal
        self._claim_of = claim_of   # the provider's own right behind an old one

    async def waiting(self, project_ref: str) -> bool:
        """Whether anything here could still go over: without it nothing more is read for a project's list."""
        try:
            loans = await self._old.open_in_project(project_ref)
            return bool(loans) and any(one.right in loan["rights_allowed"] and loan["provider_id"] in one.tools
                                       for one in await self._successors() for loan in loans)
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.old-yeses] not known: %s", type(exc).__name__)
            return False

    async def of_person(self, *, project_ref: str, person: str) -> None:
        """Before a list is made for this person or their agent. It never fails the list: the old way is then as it was."""
        try:
            async with asyncio.timeout(MOVE_SECONDS):
                for loan in await self._old.open_in_project(project_ref):
                    if loan["lender_subject"] == person:
                        await self.settled(loan)
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.old-yeses] not looked at: %s", type(exc).__name__)

    async def settled(self, loan: Mapping[str, Any]) -> Mapping[str, Any]:
        """The old record as it counts now. Raises when the application can't be asked: then nobody knows what counts."""
        if loan["ended_at"] is not None:
            return loan
        for one in await self._successors():
            if one.right not in loan["rights_allowed"] or loan["provider_id"] not in one.tools:
                continue
            role = await self._lender(loan["project_ref"], loan["lender_subject"], caller=loan["lender_subject"],
                                      service=one.service, own_agents=True)
            if role["way"] not in (PERSONAL, SHARED, OFF):
                continue
            if role["way"] == PERSONAL and one.right in loan["rights"]:
                try:
                    moved = await self._goes_over(loan, one, role["term"])
                except Exception as exc:  # noqa: BLE001 - its kind only; the old way stays until this has worked
                    LOGGER.warning("[connection-hub.old-yeses] not gone over yet: %s",
                                   str(exc) if isinstance(exc, (ProjectAccountRefused, ProjectAccountLoanError)) else type(exc).__name__)
                    continue
                if moved is None:
                    continue
                loan = moved
            else:
                loan = await self._old.taken_over(project_ref=loan["project_ref"], loan_id=loan["loan_id"], right=one.right,
                                                  changed_by=SYSTEM)
            await self._changed(loan["project_ref"], loan["lender_subject"], one.right in self._personal)
            if loan["ended_at"] is not None:
                break
        return loan

    async def _goes_over(self, loan: Mapping[str, Any], one: Successor, term: str) -> Mapping[str, Any] | None:
        """The old record without the right, once the new one stands. None when the old yes itself no longer counts."""
        project_ref, owner = loan["project_ref"], loan["lender_subject"]
        role = await self._lender(project_ref, owner)
        account = await self._account(owner, loan["account_id"])
        if not role["admin"] or role["term"] != loan["lender_term"] or account is None or not same_account(loan, account):
            return None   # the old way says why, and what its person can do
        connector = await self._entry(owner, one.entry_id(loan["provider_id"], loan["account_id"]))
        before = next((row for row in await self._new.open_in_project(project_ref)
                       if row["lender_subject"] == owner and row["connector_id"] == connector.connector_id), None)
        if before is not None:
            before = await gone_over(before, connector.entry, cards=self._cards, records=self._new)
        yes = None
        if before is None or not before["own_agents"] or before["lender_term"] != term:
            tools = {tool.name: tool.descriptor_digest for tool in connector.entry.tools
                     if tool.name in one.tools[loan["provider_id"]]}
            if not connector.entry.connected or set(tools) != one.tools[loan["provider_id"]]:
                raise ProjectAccountRefused("project_server_unavailable", retryable=True)
            # what a server says itself may ask for more than the old right was: then the old way stays
            claim, entry = self._claim_of(loan["provider_id"], one.right), connector.entry
            if any(set(entry.needs[tool].claims) != {claim} or entry.needs[tool].sends or entry.needs[tool].publishes or entry.needs[tool].recipients
                   or entry.needs[tool].not_given for tool in tools if tool in entry.said):
                raise ProjectAccountRefused("lender_must_allow_again")
            yes = {"project_ref": project_ref, "lender_subject": owner, "connector_id": connector.connector_id,
                   "incarnation": incarnation_of(connector), "lender_term": term, "tools": tools,
                   "access": access_of(entry, tools),
                   "marks": ServerMarks(secret=await self._secret(), project_ref=project_ref),
                   "endpoint": same_service(connector.endpoint), "own_agents": True, "several": connector.entry.several,
                   "expected_revision": before["revision"] if before is not None else 0}
        # From here to its end, whatever happens to the list that waits: a record halfway would outlive a no.
        work = asyncio.create_task(self._takes_over(loan, one.right, connector, yes, before))
        _RUNNING.add(work)   # the loop itself holds a task only weakly
        work.add_done_callback(_RUNNING.discard)
        return await asyncio.shield(work)

    async def _takes_over(self, loan: Mapping[str, Any], right: str, connector: Any, yes: Mapping[str, Any] | None,
                          saved: Mapping[str, Any] | None) -> Mapping[str, Any]:
        """The new record, its Card, and then the old right, only as it was read. Did its person take it back or somebody
        lower it meanwhile, or is there no Card, then the record made here ends again; one that stood before stays."""
        if yes is not None:
            saved = await self._new.allow(**yes)
        try:
            await self._cards.access(saved, connector.entry)
            if yes is None and not any(row["loan_id"] == saved["loan_id"]
                                       for row in await self._new.open_in_project(loan["project_ref"])):
                # whoever made it got no Card and has ended it: without this look the person would have neither
                raise ProjectAccountRefused("project_server_unavailable", retryable=True)
            return await self._old.taken_over(project_ref=loan["project_ref"], loan_id=loan["loan_id"], right=right,
                                              changed_by=SYSTEM, expected_revision=loan["revision"])
        except Exception:
            now = await self._read_again(loan)
            if now is not None and right not in now["rights_allowed"] and now["changed_by"] == SYSTEM:
                return now   # another agent of this person did it at the same moment, with this same record
            if yes is not None:
                await self._new.end(project_ref=loan["project_ref"], loan_id=saved["loan_id"], ended_by=SYSTEM, reason=END_LENDER)
                await self._cards.end(saved)
            raise

    async def _read_again(self, loan: Mapping[str, Any]) -> Mapping[str, Any] | None:
        try:
            return await self._old.read(project_ref=loan["project_ref"], loan_id=loan["loan_id"])
        except Exception as exc:  # noqa: BLE001 - not known is no yes
            LOGGER.warning("[connection-hub.old-yeses] not read again: %s", type(exc).__name__)
            return None

    async def people(self, project_ref: str) -> dict[str, set[str]] | None:
        """By service: who uses an account of theirs in the old way. None: the application couldn't be asked."""
        loans = [loan for loan in await self._old.open_in_project(project_ref) if loan["rights"]]
        given = await still_given(self._standing, loans)
        if given is None:
            return None
        return {one.service: {loan["lender_subject"] for loan in loans if loan["loan_id"] in given and one.right in loan["rights"]
                              and loan["provider_id"] in one.tools} for one in await self._successors()}


__all__ = ["OldYeses", "Successor"]
