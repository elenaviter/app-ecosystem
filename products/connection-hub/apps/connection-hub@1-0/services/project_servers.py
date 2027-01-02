# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Outside MCP servers a project may use: what the application's page and the person's own page ask for.

An owner or admin of a project lets it use a server they added for themselves, tool by tool; every agent of the project
can then call these tools. It goes the way of the accounts a project may use (``project_accounts``): a question kept for
the person's browser, their yes on a page of this app, the project told before it counts.

Any member can say the same yes for their own agents there and for nobody else's (``own_agents``). Nobody is told of that
one, and no owner or admin sees it. For both the application says whether the project uses this server in this way.

Off unless ``connections.project_servers.enabled`` is true, and it lends nothing while ``own_hosts`` is empty. What a person takes back never asks for these settings.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any

from connection_hub.delegated_gateway.models import canonical_digest
from connection_hub.remote_mcp import AUTH_NONE, DESCRIPTOR_DRIFTED, RemoteMCPConnectorNotFound
from connection_hub.remote_mcp.models import CONNECTOR_ACTIVE, RemoteMCPTool

from . import application_rights, call_permit
from .files_beside import COPIES_A_DAY
from .each_time import (
    DELETES, always_of, checked_always, effect_of_call, has_tick_choices,
    most_of, needs_a_list, recipient_choices, ticks_of, ways_of, with_tick,
)
from .platform_loans import PlatformConnector, PlatformLoans, ServerSilent, counted_account, is_platform
from .platform_servers import account_of, effect_of
from .post_question import checked_channels, is_post
from .project_account_loan import END_ACCOUNT, END_ADMIN, END_LENDER, ProjectAccountLoanError, checked_purpose
from .project_account_use import LenderRole, ProjectAccountRefused
from .project_accounts import ProjectAccountsConfig, still_given
from .project_mail_recipients import MayWriteTo, checked_list, shown_before
from .project_server_loan import HIGHEST_TOOLS, MAX_SERVERS, MOST_TOOLS, PostgresProjectServerLoans, ServerMarks, checked_tools, incarnation_of, kept_purpose
from .project_server_use import ServerRule, ServiceNames, _may_be_a_machines, _may_be_called_elsewhere, _secret_address, address_for_others, same_service, sign_in_in
from .said_yeses import access_of, agreed, agreed_to_files, yes_digest

LOGGER = logging.getLogger("kdcube.connection_hub.project_servers")
PAGE_PARAMETER = "project_servers_question"
PROVIDER = "mcp_server"   # how a server is named where an account's provider stands
_TOOL = "tool:"
_ACCESS = "access:"   # beside a tool the server says itself: what it is and which access it asks for, in one
_OWN_AGENTS = "for:own_agents"   # stands beside the tools of a question that is about the person's own agents
_PICKED = "picked:each_time"   # the page that asked knows "each time" and "always"
_ALWAYS = "always:"   # beside a tool, with what its server says that it does: it goes without asking
_LISTED = "listed:"   # beside a pick that lets a mail go without asking: the addresses its mailbox could write to then
_REPLACES = "replaces:"   # and before the record that ends in the step of the yes



def _built_in(connector_id: str) -> dict[str, str]:
    """Which of the person's connected accounts a built-in service's entry stands for. Nothing for a server of their own."""
    provider, account = account_of(connector_id)
    return {"provider_id": provider, "account_id": account} if provider else {}


_NOT_UNDERSTOOD: set[str] = set()   # said once in each process, since the settings are read for every request


def _switched_on(said: Any) -> bool:
    """``true`` or ``on``, also written as a word. What isn't understood is off, and the log says so."""
    word = said.strip().lower() if isinstance(said, str) else said
    if word is True or word in ("true", "on"):
        return True
    if word not in (None, "", "false", "off") and word is not False and repr(said)[:40] not in _NOT_UNDERSTOOD:
        _NOT_UNDERSTOOD.add(repr(said)[:40])
        LOGGER.warning("[connection-hub.project-servers] all_calls_from_here isn't understood and counts as off; write true or false")
    return False


@dataclass(frozen=True)
class ProjectServersConfig:
    enabled: bool
    own_hosts: frozenset[str]
    #: Every call is made by this server, none by the agent's own machine.
    all_calls_from_here: bool = False
    #: How many services, and how many of their tools, one project uses at most; a person's own there are counted apart.
    services: int = MAX_SERVERS
    tools: int = MOST_TOOLS
    #: How many copies of files one agent puts up in a day, for those who are asked to see them.
    file_copies_a_day: int = COPIES_A_DAY
    shared_connectors_on_machines: bool = False
    #: A call no machine can make is refused, unless the account's owner chose this server for it.
    refuse_without_machine: bool = False
    #: The application's word: agents of its projects use only the connectors their project allows, none on their own Card.
    agents_use_only_these: bool = False
    reusable_access: application_rights.IssuanceSettings | None = None
    empty_rights_outcome_wait: int = application_rights.EMPTY_OUTCOME_WAIT_SECONDS

    def counts_for(self, project_ref: str) -> bool:
        """Whether outside servers are used here at all: for every project or for none. Its people decide the rest."""
        return self.enabled and bool(project_ref)

    @classmethod
    def read(cls, connections: Mapping[str, Any]) -> ProjectServersConfig:
        raw = connections.get("project_servers")
        raw = raw if isinstance(raw, Mapping) else {}
        listed = raw.get("own_hosts")
        hosts = [host.strip().lower().strip(".") for host in (listed if isinstance(listed, (list, tuple)) else ())
                 if isinstance(host, str)]
        # An agent's owner takes it out of accounts and servers with one switch, shown only where accounts are on: so both are.
        enabled = raw.get("enabled") is True and ProjectAccountsConfig.read(connections).enabled
        said = raw.get("limits")
        said = said if isinstance(said, Mapping) else {}
        # what isn't a number from 1 on counts as if it weren't there: a slip in the settings opens nothing
        limits = {name: said[name] for name in ("services", "tools", "file_copies_a_day") if type(said.get(name)) is int and said[name] >= 1}
        if "tools" in limits:
            limits["tools"] = min(limits["tools"], HIGHEST_TOOLS)
        wait = raw.get("empty_rights_outcome_wait_seconds")
        minimum_wait = application_rights.EMPTY_OUTCOME_WAIT_SECONDS
        return cls(enabled, frozenset(filter(None, hosts)), _switched_on(raw.get("all_calls_from_here")),
                   shared_connectors_on_machines=raw.get("shared_connectors_on_machines") is True,
                   refuse_without_machine=raw.get("refuse_without_machine") is True,
                   agents_use_only_these=raw.get("agents_use_only_these") is True,
                   reusable_access=application_rights.IssuanceSettings.read(raw.get("reusable_access")),
                   empty_rights_outcome_wait=max(wait, minimum_wait) if type(wait) is int else minimum_wait, **limits)


LOOK_SECONDS = 5.0
_ANY = "https://any.invalid/"   # the application says who is a member only beside a service; it is the same beside each


def questions_of(application: str) -> str:
    """The name the questions about servers are kept under: the page for accounts never finds one, nor this the other's."""
    return f"{application}#servers"


def strict_connections(connections: Mapping[str, Any]) -> dict[str, Any]:
    """The same settings with the outbound rule at its default: public addresses over ``https`` only, whatever they say."""
    remote = connections.get("remote_mcp")
    return {**connections, "remote_mcp": {**(remote if isinstance(remote, Mapping) else {}), "outbound": {}}}


MOST_READ = 100   # accounts looked at for the tools of a project's outside services


class ProjectServers:
    """What people may do. ``owner`` is the signed-in person, from the session and never from the request."""

    def __init__(self, *, loans: PostgresProjectServerLoans, questions: Any, trace: Any, servers: Any, rule: ServerRule,
                 counts_for: Callable[[str], bool],
                 lender: Callable[..., Awaitable[dict[str, Any]]],
                 tell: Callable[[str, str, list[dict[str, Any]]], Awaitable[None]],
                 standing: Callable[[list[dict[str, Any]]], Awaitable[list[str]]],
                 changed: Callable[..., Awaitable[None]], secret: Callable[[], Awaitable[str]],
                 platform: PlatformLoans | None = None,
                 seen_by: Callable[[str, str], Awaitable[Any]] | None = None, old: Any = None,
                 uses: Callable[[str, str, list[dict[str, Any]]], Awaitable[list[LenderRole]]] | None = None,
                 shared_connectors_on_machines: bool = False,
                 rights: application_rights.PostgresApplicationRights | None = None, application: str = "",
                 reached: Callable[[list[tuple[str, str, str]]], Awaitable[list[list[dict[str, Any]]]]] | None = None) -> None:
        self._reached = reached   # ``HourReached.read``: which accounts have reached their hour, and until when
        self._old = old   # ``OldYeses``: what people allowed before the services
        self._seen_by = seen_by   # a server's tools in this platform's own words, for the person who looks
        self._platform = platform   # None: this platform's own servers aren't lent here
        self._loans, self._questions, self._trace, self._servers = loans, questions, trace, servers
        self._rule, self._lender, self._tell, self._counts_for = rule, lender, tell, counts_for
        self._ask_standing, self._changed, self._secret = standing, changed, secret
        self._uses = uses
        self._shared_connectors_on_machines = shared_connectors_on_machines
        self._rights, self._application = rights, application

    async def _ending(self, owner: str, project_ref: str) -> list[dict[str, Any]]:
        if self._rights is None:
            return []
        return await self._rights.ending_accounts(application=self._application, owner=owner, project_ref=project_ref)

    async def teammates_hours(self, owner: str, connector: Any) -> dict[str, int | bool]:
        """What whoever shares this account should know, while teammates' machines may call it: how many hours one access lives, or
        that it has no end (``teammates_no_end``) and works until they change it at the service."""
        if not self._shared_connectors_on_machines or not _may_be_a_machines(connector):
            return {}
        if not _may_be_called_elsewhere(connector):   # a key, typed in or in the address; or no sign-in, and then there is nothing to tell
            return {"teammates_no_end": True} if connector.credential_mode != AUTH_NONE or _secret_address(connector) else {}
        try:
            credential = await self._servers.resolve_credential(owner_subject=owner, connector_id=connector.connector_id)
            if call_permit.names_no_end(credential):
                return {"teammates_no_end": True}
            hours = call_permit.lifetime_hours(credential, most=math.inf)   # also one of 30 days: they should know
        except Exception as exc:  # noqa: BLE001 - an unknown lifetime is left out
            LOGGER.warning("[connection-hub.project-servers] sign-in lifetime unavailable: %s", type(exc).__name__)
            return {}
        return {"teammates_hours": hours} if hours else {}

    async def _get(self, owner: str, connector_id: Any, *, asked: bool = False) -> Any:
        """The person's server, outside or one of this platform's own with one of their accounts. The latter is asked for its
        tools only with ``asked``, while its person is signed in."""
        if not is_platform(connector_id):
            return await self._servers.get(owner_subject=owner, connector_id=connector_id)
        if self._platform is None:
            raise RemoteMCPConnectorNotFound("connector_not_found")
        read = self._platform.get if asked else self._platform.named
        return await read(owner_subject=owner, connector_id=connector_id)

    async def _end_cards(self, loans: Any) -> None:
        """After their records ended: their Cards too."""
        for loan in loans:
            if self._platform is not None and is_platform(loan["connector_id"]):
                await self._platform.cards.end(loan)

    async def _forget_lists(self, loans: Any) -> None:
        """Whom a mailbox could write to goes with its record."""
        for loan in loans:
            if self._platform is not None and self._platform.recipients is not None and is_platform(loan["connector_id"]):
                await self._platform.recipients.forget(loan)

    async def _name(self, connector: Any) -> str:
        return ServiceNames(await self._secret()).of(connector)

    async def _role(self, project_ref: str, owner: str, *, for_page: bool = False, **about: Any) -> dict[str, Any]:
        """The person's role now; a refusal when they are no owner or admin, or no member for their own agents."""
        try:
            role = await self._lender(project_ref, owner, for_page=for_page, **about)
        except Exception as exc:  # noqa: BLE001 - no answer is a no
            LOGGER.warning("[connection-hub.project-servers] no answer about a role: %s", type(exc).__name__)
            raise ProjectAccountRefused("lender_role_unavailable", retryable=True) from None
        if not role["admin"]:
            raise ProjectAccountRefused("project_account_member_required" if about.get("own_agents")
                                        else "project_account_owner_or_admin_required")
        return role

    async def _may_allow(self, project_ref: str, owner: str, connector: Any, own_agents: bool, *,
                         for_page: bool = False) -> dict[str, Any]:
        """Their role, in a project that uses this server in this way: nobody says yes for one that can't."""
        role = await self._role(project_ref, owner, for_page=for_page, service=await self._name(connector), own_agents=own_agents)
        if not self._counts_for(project_ref):
            raise ProjectAccountRefused("project_servers_off")
        if not role["chosen"]:
            raise ProjectAccountRefused("project_does_not_allow_this")
        return role

    async def _loan_for(self, owner: str, project_ref: str, loan_id: str) -> Mapping[str, Any]:
        """The record for whoever may change it: its lender, and for the project's also its owners and admins.

        One for its lender's own agents isn't there for anybody else.
        """
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is not None and loan["own_agents"]:
            if loan["lender_subject"] == owner:
                return loan
            loan = None
        await self._role(project_ref, owner)
        if loan is None:
            raise ProjectAccountRefused("project_account_loan_not_found")
        return loan

    async def read(self, *, owner: str, project_ref: str) -> dict[str, Any]:
        """The project's servers with their tools, for its owners and admins; ``offered`` says whether one can be added."""
        await self._role(project_ref, owner)
        every, read = await self._loans.open_in_project(project_ref), {}
        loans, checked = await self._standing([loan for loan in every if not loan["own_agents"] or loan["lender_subject"] == owner], owner, read)
        return {"ok": True, "offered": self._counts_for(project_ref) and bool(self._rule.own_hosts),
                "purpose_offered": True, "table_counts": True, "checked": checked, "loans": loans, "added_services": await self._added(owner, every, read),
                "room": await self._loans.room(project_ref)}

    async def _added(self, owner: str, loans: Any, read: dict[tuple[str, str], Any]) -> list[dict[str, Any]]:
        """Of each outside service that is used here, or that this person has connected: which of its tools need the project's tick before
        their owner can pick "always", and which of them delete. By the service alone: never who uses it, nor how many."""
        found: dict[str, dict[str, set[str]]] = {}
        try:
            names, mine = ServiceNames(await self._secret()), list(await self._servers.list(owner_subject=owner))
        except Exception as exc:  # noqa: BLE001 - its kind only; the page then offers no tick for them
            LOGGER.warning("[connection-hub.project-servers] added services can't be read: %s", type(exc).__name__)
            return []
        for loan in [one for one in loans if not is_platform(one["connector_id"])][:MOST_READ]:
            key = (loan["lender_subject"], loan["connector_id"])
            if key not in read:
                read[key] = None
                try:
                    read[key] = await self._get(*key)
                except Exception as exc:  # noqa: BLE001 - its kind only
                    LOGGER.warning("[connection-hub.project-servers] a server can't be read: %s", type(exc).__name__)
            mine.append(read[key])
        for connector in mine:
            if connector is None or not (service := names.of(connector)):
                continue
            kept = found.setdefault(service, {"always_with_tick": set(), "deletes": set()})
            for tool in _offered(connector):
                if with_tick(connector, tool.name):
                    kept["always_with_tick"].add(tool.name)
                    if effect_of_call(connector, tool.name) == DELETES:
                        kept["deletes"].add(tool.name)
        return [{"service": service, **{word: sorted(tools) for word, tools in kept.items()}} for service, kept in sorted(found.items())
                if kept["always_with_tick"]]

    async def mine(self, *, owner: str, project_ref: str = "") -> dict[str, Any]:
        """In which projects the person's own servers are used. Of one project also what else is known of each there.

        ``own_agents`` beside them says that this version can lend to the person's own agents alone: an earlier one passes
        over that word in a question, so a page asks for it only where this stands.
        """
        if project_ref and self._old is not None and self._counts_for(project_ref):
            await self._old.of_person(project_ref=project_ref, person=owner)
        loans, checked = await self._standing([loan for loan in await self._loans.open_of_lender(owner)
                                               if project_ref in ("", loan["project_ref"])], owner)
        ending = await self._ending(owner, project_ref)
        ending_connectors = {(row["project_ref"], row["connector_id"]) for row in ending}
        for loan in loans:
            if (loan["project_ref"], loan.get("connector_id")) in ending_connectors:
                loan["ending_on_machines"] = True
        pending = {"ending_accounts": ending} if ending else {}
        if project_ref:
            return {"ok": True, "own_agents": True, "purpose_offered": True, "table_counts": True, "checked": checked, "loans": loans,
                    "room": await self._loans.room(project_ref, own_of=owner), **pending}
        # ``remove_in_one``: this version knows ``look`` and ``uses`` at the removal of an account; an earlier one would remove.
        return {"ok": True, "checked": checked, "remove_in_one": True, **pending, "loans": [
            {**{name: loan[name] for name in ("loan_id", "project_ref", "connector_id", "own_agents", "state")},
             **_built_in(loan["connector_id"]), "tools": sorted(loan["tools"]),
             **({"ending_on_machines": True} if loan.get("ending_on_machines") else {})} for loan in loans]}

    async def used_before(self, *, owner: str, project_ref: str) -> dict[str, Any]:
        """For the window in which an owner or admin sets a service to Shared or Off: how many people's own accounts of it end
        there. ``people``: those of the older way; ``own``: everybody with one, in whichever way. By number only, never whose."""
        await self._role(project_ref, owner)
        before = await self._old.people(project_ref) if self._old is not None else {}
        loans = [loan for loan in await self._loans.open_in_project(project_ref) if loan["own_agents"]]
        services = await self._services_of(loans)
        given = await still_given(self._ask_standing, [loan for loan in loans if loan["loan_id"] in services],
                                  lambda loan: services[loan["loan_id"]])
        if before is None or given is None:
            return {"ok": True, "checked": False, "services": []}
        own = {service: set(people) for service, people in before.items()}
        for loan in loans:
            if loan["loan_id"] in given:
                own.setdefault(services[loan["loan_id"]], set()).add(loan["lender_subject"])
        return {"ok": True, "checked": True, "services": [
            {"service": service, "people": len(before.get(service, ())), "own": len(people)} for service, people in own.items() if people]}

    async def _services_of(self, loans: list[Mapping[str, Any]]) -> dict[str, str]:
        """By record, what the project calls its service. One that can't be read isn't in it."""
        names, found = ServiceNames(await self._secret()), {}
        for loan in loans:
            try:
                if name := names.of(await self._get(loan["lender_subject"], loan["connector_id"])):
                    found[loan["loan_id"]] = name
            except Exception as exc:  # noqa: BLE001 - its kind only
                LOGGER.warning("[connection-hub.project-servers] a server can't be read: %s", type(exc).__name__)
        return found

    async def _capacity_exclusions(self, project_ref: str, owner: str, connector: Any,
                                   own_agents: bool, term: str) -> dict[str, int]:
        """Check marked rows before counting, including the proposed share in the same project snapshot."""
        marked = [loan for loan in await self._loans.open_in_project(project_ref) if loan.get("over_at")]
        if not marked:
            return {}
        services = await self._services_of(marked)
        known = [loan for loan in marked if loan["loan_id"] in services]
        if not known:
            return {}
        proposed = {"loan_id": "", "project_ref": project_ref, "lender_subject": owner,
                    "own_agents": own_agents, "lender_term": term}
        services[""] = await self._name(connector)
        given = await still_given(self._ask_standing, [*known, proposed], lambda loan: services[loan["loan_id"]])
        if given is None or "" not in given:
            return {}
        for loan in known:
            if loan["loan_id"] in given:
                await self._say_over(loan, False)
        return {loan["loan_id"]: loan["revision"] for loan in known if loan["loan_id"] not in given}

    async def for_agents_owner(self, *, project_ref: str) -> list[dict[str, Any]]:
        """What the project's agents may use, for a person who has one there: who allowed which server, which tools."""
        if not self._counts_for(project_ref):
            return []
        loans, checked = await self._standing(
            [loan for loan in await self._loans.open_in_project(project_ref) if not loan["own_agents"]], "")
        return [{"loan_id": shown["loan_id"], "name": shown["name"], "lender_subject": shown["lender_subject"],
                 "tools": sorted(shown["tools"]), "state": shown["state"]} for shown in (loans if checked else []) if shown["tools"]]

    async def shared(self, *, member: str, project_ref: str) -> dict[str, Any]:
        """What the project shares with all its agents, for every member to read: which service, who shared it, its state, and
        the tools that count now. Never whose account it is by name, id or address, and nothing of a person's own.

        No server is asked with the sharing person's sign-in because somebody looks: an outside one's words are those from
        when it was last asked, and this platform's own are asked in the name of the one who looks. A tool whose words
        aren't known in the version that was allowed has none here.
        """
        await self._role(project_ref, member, service=_ANY, own_agents=True)
        if not self._counts_for(project_ref):
            return {"ok": True, "checked": True, "loans": []}
        loans = [loan for loan in await self._loans.open_in_project(project_ref) if not loan["own_agents"]]
        read: dict[tuple[str, str], Any] = {}
        shown, checked = await self._standing(loans, "", read, policy_caller=member)
        if not checked:
            return {"ok": True, "checked": False, "loans": []}
        servers = {loan["loan_id"]: read.get((loan["lender_subject"], loan["connector_id"])) for loan in loans}
        doors = sorted({one.entry.resource for one in servers.values() if isinstance(one, PlatformConnector)})
        words = dict(zip(doors, await asyncio.gather(*(self._words(member, door) for door in doors)), strict=True))
        rows = []
        for view in shown:
            server, own = servers[view["loan_id"]], isinstance(servers[view["loan_id"]], PlatformConnector)
            said = words[server.entry.resource] if own else {
                (tool.name, tool.descriptor_digest): tool for tool in (_offered(server) if server is not None else ())}
            rows.append({"loan_id": view["loan_id"], "service": view["service"], "service_label": server.entry.service_label if own else "",
                         "lender_subject": view["lender_subject"], "state": view["state"], "always": view["always"],
                         **({"always_ticks": view["always_ticks"]} if view["always_ticks"] else {}),
                         **({"hour_reached": view["hour_reached"]} if "hour_reached" in view else {}),
                         "tools": [{"name": name, **_told(said.get((name, digest)))} for name, digest in sorted(view["tools"].items())]})
        return {"ok": True, "checked": True, "loans": rows}

    async def _words(self, person: str, resource: str) -> dict[tuple[str, str], RemoteMCPTool]:
        try:
            async with asyncio.timeout(LOOK_SECONDS):
                found = await self._seen_by(person, resource) if self._seen_by is not None else ()
        except Exception as exc:  # noqa: BLE001 - its kind only; the names are shown without them
            LOGGER.warning("[connection-hub.project-servers] what tools do can't be read: %s", type(exc).__name__)
            return {}
        return {(tool.name, tool.descriptor_digest): tool for tool in found}

    async def _standing(self, loans: list[Mapping[str, Any]], viewer: str,
                        read: dict[tuple[str, str], Any] | None = None, *, policy_caller: str = "") -> tuple[list[dict[str, Any]], bool]:
        """Those that still count, as they are shown, and whether the application could be asked: once, for all of them.

        If it couldn't, none is called valid (``state`` is ``unknown``), and all stay in the list so that they can be ended, but
        those it had said are over.
        """
        read = {} if read is None else read
        views = {loan["loan_id"]: await self._shown(loan, viewer, read, check_ticks=False) for loan in loans}
        # the application knows the service by this name, also where people are shown only its host
        names = ServiceNames(await self._secret())
        whole = {loan["loan_id"]: names.of(one) for loan in loans
                 if (one := read.get((loan["lender_subject"], loan["connector_id"]))) is not None and not one.address_missing}
        given = await still_given(self._ask_standing, [loan for loan in loans if loan["loan_id"] in whole],
                                  lambda loan: whole[loan["loan_id"]])
        if given is None:   # what was heard to be over before is still over
            over = {loan["loan_id"] for loan in loans if loan.get("over_at")}
            return [{**view, "state": "unknown"} for name, view in views.items() if name not in over], False
        for loan in loans:
            if loan["loan_id"] in whole:
                await self._say_over(loan, loan["loan_id"] not in given)
        caller = policy_caller or viewer
        if caller and self._uses is not None:
            await self._show_current_choices(loans, given, whole, read, caller, views)
        if caller:
            await self._show_hour_reached([loan for loan in loans if loan["loan_id"] in given], viewer, read, views)
        # a server that can't be read has no address to ask about: it stays, as one that needs its person
        return [view for name, view in views.items() if name in given or name not in whole], True

    async def _show_hour_reached(self, loans: list[Mapping[str, Any]], viewer: str, read: Mapping[tuple[str, str], Any],
                                 views: dict[str, dict[str, Any]]) -> None:
        """``hour_reached``: until when nothing more leaves this account, or an agent's calls that need no question. Asked once for
        the whole list. Which agent it is stands only in the account owner's own list."""
        known = [(loan, one) for loan in loans if (one := read.get((loan["lender_subject"], loan["connector_id"]))) is not None]
        if self._reached is None or not known:
            return
        try:
            async with asyncio.timeout(LOOK_SECONDS):
                found = await self._reached([(loan["lender_subject"], counted_account(one), loan["project_ref"]) for loan, one in known])
        except Exception as exc:  # noqa: BLE001 - its kind only; the rows stay, without this line
            LOGGER.warning("[connection-hub.project-servers] reached limits can't be read: %s", type(exc).__name__)
            return
        for (loan, _), notes in zip(known, found, strict=True):
            if notes:
                mine = loan["lender_subject"] == viewer
                views[loan["loan_id"]]["hour_reached"] = [
                    {name: value for name, value in note.items() if mine or name != "agent"} for note in notes]

    async def _show_current_choices(self, loans, given, addresses, connectors, caller, views) -> None:
        """Only choices that can use a tick need the project's current marks and withdrawal history."""
        projects = {}
        for loan in loans:
            name = loan["loan_id"]
            connector = connectors.get((loan["lender_subject"], loan["connector_id"]))
            if (name in given and connector is not None and not connector.address_missing
                    and incarnation_of(connector) == loan["incarnation"] and has_tick_choices(loan, connector)):
                projects.setdefault(loan["project_ref"], []).append(loan)
        for project_ref, group in projects.items():
            asked = [{"subject": loan["lender_subject"], "service": addresses[loan["loan_id"]], "own_agents": loan["own_agents"]}
                     for loan in group]
            try:
                async with asyncio.timeout(LOOK_SECONDS):
                    roles = await self._uses(project_ref, caller, asked)
            except Exception as exc:  # noqa: BLE001 - a missing mark keeps the choice out
                LOGGER.warning("[connection-hub.project-servers] current approval ticks are unavailable: %s", type(exc).__name__)
                continue
            if len(roles) != len(group):
                continue
            for loan, role in zip(group, roles, strict=True):
                if role.admin and role.chosen and role.term == loan["lender_term"]:
                    connector = connectors[loan["lender_subject"], loan["connector_id"]]
                    views[loan["loan_id"]]["always"] = always_of(loan, connector, role.without_asking, role.removed_ticks,
                                                                 most_of(connector, role.allowed_tools, role.without_asking))

    async def _say_over(self, loan: Mapping[str, Any], over: bool) -> None:
        try:
            await self._loans.say_over(loan, over)
        except Exception as exc:  # noqa: BLE001 - its kind only; the page shows what it has just heard
            LOGGER.warning("[connection-hub.project-servers] that a yes is over isn't kept: %s", type(exc).__name__)

    async def trace(self, *, owner: str, project_ref: str, loan_id: str) -> dict[str, Any]:
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is None or loan["lender_subject"] != owner:
            loan = await self._loan_for(owner, project_ref, loan_id)
        rows = []
        if self._rights is not None:
            rows = await self._rights.read_uses(
                application=self._application, owner=loan["lender_subject"], project_ref=project_ref, loan_id=loan_id,
            )
        replaced = [permit for row in rows if (permit := row.pop("replaces", None))]
        for row in rows:
            since = row.pop("since")
            if since is not None:
                row["since"] = since.isoformat()
                row["message"] = "Calls of this time may be missing"
            row["called_from"] = "this machine"
        rows.extend(await self._trace.read(
            project_ref=project_ref, loan_id=loan_id, **({"replaced": replaced} if replaced else {}),
        ))
        rows = sorted(rows, key=lambda row: row["at"], reverse=True)[:100]
        return {"ok": True, "uses": [{**row, "at": row["at"].isoformat()} for row in rows]}

    async def open(self, *, owner: str, session: str, project_ref: str, connector_id: Any, tools: Any,
                   own_agents: bool = False, replaces: str = "", purpose: str | None = None, always: Any = None,
                   may_write_to: Any = None) -> dict[str, Any]:
        """Keep the question for this person's browser. Nothing is allowed yet.

        ``replaces`` is the record of another account that a yes ends in the same step; a no leaves it. ``always`` names the
        tools picked for "always", all others were picked for "each time"; None: the page knows no such pick.
        ``may_write_to``, ``{everyone, recipients}``: the list the page saves after the yes. It is only looked at here: without an
        address on it, or on the record's own, nothing that sends can be picked for "always". Nor may the record's own allow what
        this one doesn't: whoever picks it sees every address a mail then goes to unasked.
        """
        wanted = checked_tools(tools)
        description = {"purpose": checked_purpose(purpose)} if purpose is not None else {}
        if not wanted:
            raise ProjectAccountLoanError("project_server_tools_required")
        connector = await self._own(owner, connector_id, set(wanted.values()))
        role = await self._may_allow(project_ref, owner, connector, own_agents)
        if any(_tools_of(connector).get(name) != digest for name, digest in wanted.items()):
            raise ProjectAccountRefused("project_server_tool_changed")
        picked = checked_always(always, wanted, connector, role.get("without_asking") or {}, _within(connector, role, wanted))
        if replaces:
            await self._loan_for(owner, project_ref, replaces)
        before = await self._lent_now(project_ref, owner, connector.connector_id, own_agents)
        kept_list: list[str] = []
        if any(needs_a_list(connector, tool) for tool in picked or ()):
            now = await self._list_now(before, connector, own_agents)
            listed = now if may_write_to is None else may_write_to
            listed = _checked_list(connector, listed.get("everyone"), listed.get("recipients")) if isinstance(listed, Mapping) else MayWriteTo()
            if listed.everyone or not listed.recipients:
                raise ProjectAccountRefused("project_server_always_needs_addresses")
            if now["everyone"] or not _lowered(now) <= {one.lower() for one in listed.recipients}:
                raise ProjectAccountRefused("project_server_list_changed")
            kept_list = [_listed_right(now)]
        name = await self._questions.ask(project_ref=project_ref, owner_subject=owner, session=session, accounts=[{
            "provider_id": PROVIDER, "account_id": connector.connector_id, "incarnation": incarnation_of(connector),
            "rights": [*(f"{_TOOL}{digest}" for digest in wanted.values()), *_access_rights(connector, wanted),
                       *([] if picked is None else [_PICKED, *(_always_right(connector, tool, wanted[tool]) for tool in picked)]),
                       *kept_list, *([_OWN_AGENTS] if own_agents else []),
                       *([f"{_REPLACES}{replaces}"] if replaces else [])],
            "expected_revision": before["revision"] if before else 0, **description}])
        return {"ok": True, "question": name}

    async def _lent_now(self, project_ref: str, owner: str, connector_id: str, own_agents: bool) -> Mapping[str, Any] | None:
        """The record a yes for these agents would change: theirs, else the one it takes the place of, as ``allow`` picks it."""
        lent = [loan for loan in await self._loans.open_in_project(project_ref)
                if (loan["lender_subject"], loan["connector_id"]) == (owner, connector_id)]
        return next((loan for loan in lent if loan["own_agents"] == own_agents), lent[0] if lent else None)

    async def _marks(self, project_ref: str) -> tuple[ServerMarks, list[str]]:
        """What tells one server from another in this project, and the records whose account was removed.

        A record from before there were marks gets its own here. One whose server can't be read just now stays without:
        there is no yes beside it, or two would count once it is back. A removed account never comes back: connected anew
        it is another one.
        """
        marks, gone = ServerMarks(secret=str(await self._secret() or "").strip(), project_ref=project_ref), []
        for loan in await self._loans.unmarked(project_ref, marks):
            try:
                connector = await self._get(loan["lender_subject"], loan["connector_id"])
            except RemoteMCPConnectorNotFound:
                gone.append(loan["loan_id"])
                continue
            except Exception as exc:  # noqa: BLE001 - its kind only
                LOGGER.warning("[connection-hub.project-servers] a server can't be read: %s", type(exc).__name__)
                continue
            if connector.address_missing:   # its host alone would make the mark of another service
                continue
            await self._loans.mark(
                loan_id=loan["loan_id"], incarnation=loan["incarnation"], marks=marks, endpoint=same_service(connector.endpoint))
        return marks, gone

    async def _asked(self, owner: str, asked: Mapping[str, Any]) -> tuple[Any, dict[str, str], Mapping[str, Any]]:
        """The question's server as it is now, with the tools by name. A tool changed since then is a refusal."""
        if len(asked["accounts"]) != 1 or asked["accounts"][0]["provider_id"] != PROVIDER:
            raise ProjectAccountRefused("project_account_question_gone")
        row = asked["accounts"][0]
        digests = {right.removeprefix(_TOOL) for right in row["rights"] if right.startswith(_TOOL)}
        connector = await self._own(owner, row["account_id"], digests)
        if incarnation_of(connector) != row["incarnation"]:
            raise ProjectAccountRefused("project_account_not_yours")
        tools = {name: digest for name, digest in _tools_of(connector).items() if digest in digests}
        if not set(_access_rights(connector, tools)) <= set(row["rights"]):   # it asks for another access than when they looked
            raise ProjectAccountRefused("project_server_tool_changed")
        now = {_always_right(connector, name, digest) for name, digest in tools.items()}
        if not {right for right in row["rights"] if right.startswith(_ALWAYS)} <= now:   # it does something else than when they picked
            raise ProjectAccountRefused("project_server_tool_changed")
        return connector, tools, row

    async def question(self, *, owner: str, session: str, name: str,
                       project_yes: Callable[[str, bool], Awaitable[Any]] | None = None) -> dict[str, Any]:
        """What the page shows: the project's name from the application, the server and its tools from the person's own.
        ``project_yes(project_ref, own_agents)``: where the project's own yes is old (``project_yes.ProjectYes.read``). Shown to whoever may
        renew it, because their Allow then does both."""
        asked = await self._questions.read(name, owner_subject=owner, session=session)
        if asked is None:
            raise ProjectAccountRefused("project_account_question_gone")
        connector, tools, row = await self._asked(owner, asked)
        own_agents = _OWN_AGENTS in row["rights"]
        role = await self._may_allow(asked["project_ref"], owner, connector, own_agents, for_page=True)
        before = await self._lent_now(asked["project_ref"], owner, connector.connector_id, own_agents)
        if before and isinstance(connector, PlatformConnector) and before["incarnation"] == incarnation_of(connector):
            before = await self._platform.gone_over(before, connector, self._loans)   # else it would call an earlier yes changed
        allowed = before["tools_allowed"] if before else {}
        changed = {tool.name: _shown(tool.description) for tool in _offered(connector)
                   if tool.name in tools and (allowed.get(tool.name, tools[tool.name]) != tools[tool.name] or (
                       tool.name in allowed and isinstance(connector, PlatformConnector) and not agreed(before, connector.entry, tool.name)))}
        # all that the yes ends: the one the person chose to replace, and every other account of this server
        marks, gone = await self._marks(asked["project_ref"])
        ends = await self._loans.would_end(
            project_ref=asked["project_ref"], lender_subject=owner, connector_id=connector.connector_id, own_agents=own_agents,
            marks=marks, endpoint=same_service(connector.endpoint), besides=gone, several=_several(connector))
        old = [loan for name in sorted({_replaced(row), *ends} - {""})
               if (loan := await self._loans.read(project_ref=asked["project_ref"], loan_id=name)) and loan["ended_at"] is None]
        names = [{"loan_id": loan["loan_id"], "name": (await self._shown(loan, owner))["name"]} for loan in old]
        service = await self._name(connector) if project_yes is not None else ""
        old_yes = next((one for one in await project_yes(asked["project_ref"], own_agents) or ()
                        if one["service"] == service and one["may_renew"]), None) if service else None
        return {"ok": True, "project_title": role["project_title"], "own_agents": own_agents,
                **(await self.teammates_hours(owner, connector) if not own_agents else {}),
                **({"project_yes": {"tools": old_yes["tools"], "files": old_yes["files"]}} if old_yes else {}),
                "ends": names, "replaces": names[0]["name"] if names else "",   # one name: for a page from before
                "others_lose_it": own_agents and any(not loan["own_agents"] for loan in old),
                "purpose": row["purpose"] if "purpose" in row else kept_purpose(before, own_agents),   # as the yes saves it
                **(await self._writes_after(before, connector, own_agents) if _sends(connector) else {}),
                "server": {"name": connector.label, "endpoint": address_for_others(connector.endpoint),
                           "known_as": same_service(connector.endpoint), "tools": sorted(tools), "changed": changed,
                           **({"files_need_yes": new} if (new := _files_since(before, connector)) else {}),
                           **({} if (picked := _picked_in(row, tools)) is None else {"always": picked})}}

    async def answer(self, *, owner: str, session: str, name: str, allow: bool, ends: Any = (),
                     renew: Callable[[str, str, bool], Awaitable[None]] | None = None) -> dict[str, Any]:
        """The one answer. A yes checks everything again. ``ends`` are the records the page named: no other one ends.

        ``renew(project_ref, service, own_agents)`` says the project's own yes again, for what the page showed. It comes first: if it is
        refused nothing is saved, and if the person's own yes then fails, no agent has got more than both yeses allow."""
        asked = await self._questions.take(name, owner_subject=owner, session=session)
        if asked is None:
            raise ProjectAccountRefused("project_account_question_gone")
        project_ref = asked["project_ref"]
        if allow is not True:
            return {"ok": True, "allowed": False, "project_ref": project_ref}
        connector, tools, row = await self._asked(owner, asked)
        own_agents = _OWN_AGENTS in row["rights"]
        role = await self._may_allow(project_ref, owner, connector, own_agents)
        ticks = role.get("without_asking") or {}
        ways = ways_of(connector, tools, checked_always(_picked_in(row, tools), tools, connector, ticks, _within(connector, role, tools)), ticks)
        replaces = _replaced(row)
        over = [await self._lent_now(project_ref, owner, connector.connector_id, own_agents)]
        if replaces:   # still theirs to end
            over.append(await self._loan_for(owner, project_ref, replaces))
        marks, gone = await self._marks(project_ref)
        named = {one for one in ends if isinstance(one, str)} if isinstance(ends, (list, tuple)) else set()
        about = {"project_ref": project_ref, "lender_subject": owner, "connector_id": connector.connector_id,
                 "own_agents": own_agents, "marks": marks, "several": _several(connector),
                 "endpoint": same_service(connector.endpoint)}   # all with a key of their own there are one service
        ending = await self._loans.would_end(**about, besides=gone)
        if not ending <= {replaces, *named}:   # before anybody is told
            raise ProjectAccountLoanError("project_servers_moved")
        capacity_exclusions = await self._capacity_exclusions(project_ref, owner, connector, own_agents, role["term"])
        # No yes makes an agent's list too long. The project's services and a person's own are counted apart, so a member's
        # never stand in an admin's way. Said here before anybody is told; ``allow`` counts again, under the lock.
        if not await self._loans.fits(
                project_ref=project_ref, lender_subject=owner, connector_id=connector.connector_id, own_agents=own_agents,
                marks=marks, endpoint=same_service(connector.endpoint), tools=tools,
                besides={*ending, *gone, replaces, *(old["loan_id"] for old in over if old is not None)},
                capacity_exclusions=capacity_exclusions):
            raise ProjectAccountLoanError("project_server_too_many_tools")
        if any(way["always"] and needs_a_list(connector, tool) for tool, way in (ways or {}).items()):   # the list they looked at
            if _listed_right(await self._list_now(over[0], connector, own_agents)) not in row["rights"]:
                raise ProjectAccountRefused("project_server_list_changed")
        if renew is not None:
            await renew(project_ref, await self._name(connector), own_agents)
        try:   # before it is saved: no server is used that the agents' owners were not told of
            if not own_agents:
                await self._tell(project_ref, owner, [{"provider_id": PROVIDER, "name": connector.label,
                                                       "rights": [f"{_TOOL}{tool}" for tool in sorted(tools)]}])
        except Exception as exc:  # noqa: BLE001 - not told is not allowed
            LOGGER.warning("[connection-hub.project-servers] the project was not told: %s", type(exc).__name__)
            raise ProjectAccountRefused("project_not_told", retryable=True) from None
        ended = [loan for one in {*ending, *gone, replaces, *(old["loan_id"] for old in over if old is not None)} - {""}
                 if (loan := await self._loans.read(project_ref=project_ref, loan_id=one)) is not None]
        for loan_id in gone:
            await self._loans.end(project_ref=project_ref, loan_id=loan_id, ended_by=owner, reason=END_ACCOUNT)
        saved = await self._loans.allow(
            **about, incarnation=row["incarnation"], lender_term=role["term"], tools=tools,
            expected_revision=row["expected_revision"], replaces=replaces, named=named, ways=ways,
            capacity_exclusions=capacity_exclusions,
            **({"purpose": row["purpose"]} if "purpose" in row else {}),
            **({"access": access_of(connector.entry, tools)} if isinstance(connector, PlatformConnector) else {}))
        await self._end_cards(over_now := [loan for loan in ended if loan["loan_id"] != saved["loan_id"]])
        await self._forget_lists(over_now)
        if isinstance(connector, PlatformConnector):
            try:
                await self._platform.cards.make(saved, connector.entry)
            except Exception as exc:   # a yes that no agent could use isn't kept
                LOGGER.warning("[connection-hub.project-servers] a yes without a card: %s", type(exc).__name__)
                await self._loans.end(project_ref=project_ref, loan_id=saved["loan_id"], ended_by=owner, reason=END_LENDER)
                await self._end_cards([saved])
                await self._forget_lists([saved])
                await self._changed(project_ref, owner, own_agents and all(old is None or old["own_agents"] for old in over))
                raise
        await self._changed(project_ref, owner, own_agents and all(old is None or old["own_agents"] for old in over))
        pending = [row for row in await self._ending(owner, project_ref) if row["connector_id"] == connector.connector_id]
        return {"ok": True, "allowed": True, "project_ref": project_ref, "loans": [saved["loan_id"]],
                **({"ending_on_machines": True, "ending_accounts": pending} if pending else {})}

    async def lower(self, *, owner: str, project_ref: str, loan_id: str, tools: Any) -> dict[str, Any]:
        """Set the tools within what the lender allowed, by name. For any owner or admin; for its own agents, the lender.
        While servers are off only fewer, never more."""
        loan = await self._loan_for(owner, project_ref, loan_id)
        if not isinstance(tools, list) or any(not isinstance(name, str) for name in tools):
            raise ProjectAccountLoanError("project_server_tools_invalid")
        if not set(tools) <= set(loan["tools_allowed"]):
            raise ProjectAccountLoanError("lender_must_allow")
        if not self._counts_for(project_ref) and not set(tools) <= set(loan["tools"]):
            raise ProjectAccountRefused("project_servers_off")
        if more := set(tools) - set(loan["tools"]):
            connector = await self._get(loan["lender_subject"], loan["connector_id"])
            if connector is None:
                raise ProjectAccountRefused("project_server_unavailable", retryable=True)
            _within(connector, await self._may_allow(project_ref, loan["lender_subject"], connector, loan["own_agents"]), more)
        saved = await self._loans.set_tools(
            project_ref=project_ref, loan_id=loan_id, tools={name: loan["tools_allowed"][name] for name in tools},
            changed_by=owner, expected_revision=loan["revision"])
        if saved["tools_allowed"] != loan["tools_allowed"]:   # the lender's own change; the next call makes the Card anew
            await self._end_cards([loan])
        await self._changed(project_ref, loan["lender_subject"], loan["own_agents"])
        return {"ok": True, "loan": await self._shown(saved, owner)}

    async def end(self, *, owner: str, project_ref: str, loan_id: str) -> dict[str, Any]:
        """The lender ends it at any time, also when the application is away. Anybody else must be owner or admin."""
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        own = loan is not None and loan["lender_subject"] == owner
        if not own:
            loan = await self._loan_for(owner, project_ref, loan_id)
        await self._loans.end(project_ref=project_ref, loan_id=loan_id, ended_by=owner,
                              reason=END_LENDER if own else END_ADMIN)
        await self._end_cards([loan])
        await self._forget_lists([loan])
        await self._changed(project_ref, loan["lender_subject"], loan["own_agents"])
        pending = [row for row in await self._ending(owner, project_ref) if row["loan_id"] == loan_id]
        return {"ok": True, "ended": True, **({"ending_on_machines": True, "ending_accounts": pending} if pending else {})}

    async def describe(self, *, owner: str, project_ref: str, loan_id: str, purpose: Any) -> dict[str, Any]:
        """Set what is written about the account: its lender, and for the project's also its owners and admins."""
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is None or loan["lender_subject"] != owner:
            loan = await self._loan_for(owner, project_ref, loan_id)
        saved = await self._loans.describe(project_ref=project_ref, loan_id=loan_id, purpose=purpose, changed_by=owner,
                                           expected_revision=loan["revision"])
        return {"ok": True, "loan": await self._shown(saved, owner)}

    async def write_to(self, *, owner: str, project_ref: str, loan_id: str, everyone: Any, recipients: Any, was: Any = None) -> dict[str, Any]:
        """To whom agents of this project may send mail from this mailbox. Only its owner says so, also for the project's.

        ``was``, ``{everyone, recipients}``: the list the window began with. Another one is kept by now: nothing is saved, so an
        address taken off in a second window doesn't come back, and one added there isn't lost. None: an older page, which is
        heard only as long as each mail asks: without a question the list alone decides who gets one.
        """
        before = shown_before(was)
        loan = await self._loans.read(project_ref=project_ref, loan_id=loan_id)
        if loan is None or loan["lender_subject"] != owner or loan["ended_at"] is not None:
            raise ProjectAccountRefused("project_account_loan_not_found")
        connector = await self._get(owner, loan["connector_id"])
        if not _sends(connector) or self._platform.recipients is None:
            raise ProjectAccountRefused("project_server_sends_nothing")
        may = _checked_list(connector, everyone, recipients)
        if incarnation_of(connector) != loan["incarnation"]:
            raise ProjectAccountRefused("lender_must_allow_again")
        recipient_always = recipient_choices(loan, connector)
        if before is None and recipient_always:
            raise ProjectAccountRefused("project_server_page_too_old")
        now = await self._platform.recipients.read(loan)
        if before is not None and not now.same(before) and not now.same(may):
            raise ProjectAccountRefused("project_server_list_changed")   # before the pick is touched
        if _in_channels(connector):   # before the pick is touched too: a name that leads nowhere changes nothing
            may = await self._platform.channels_as_kept(loan, connector, may, now)
        if may.names_nobody() and recipient_always:
            # without an address nothing may go unasked, so the pick itself ends; an address added later doesn't bring it back
            loan = await self._loans.each_time_again(project_ref=project_ref, loan_id=loan_id, tools=recipient_always, changed_by=owner,
                                                     expected_revision=loan["revision"])
            await self._changed(project_ref, loan["lender_subject"], loan["own_agents"])
        if not await self._platform.recipients.save(loan, may, before):
            raise ProjectAccountRefused("project_server_list_changed")
        return {"ok": True, "loan": await self._shown(loan, owner)}

    async def _own(self, owner: str, connector_id: Any, digests: set[str]) -> Any:
        """The person's own server, one that may be lent, with every one of these tools as they looked at them."""
        try:
            connector = await self._get(owner, connector_id, asked=True)
        except (RemoteMCPConnectorNotFound, ValueError):   # also an id that can't be one
            raise ProjectAccountRefused("project_account_not_yours") from None
        if connector.address_missing:
            raise ProjectAccountRefused("project_server_address_unavailable", retryable=True)
        if isinstance(connector, PlatformConnector):   # no sign-in of its own, and none of its words are a stranger's
            if connector.state != CONNECTOR_ACTIVE:
                raise ProjectAccountRefused("lender_must_sign_in_again")
            if not connector.asked:   # nothing is known of its tools, so nothing is called changed and nothing is allowed
                raise ServerSilent
            if not digests <= {tool.descriptor_digest for tool in connector.tools}:
                raise ProjectAccountRefused("project_server_tool_changed")
            return connector
        if connector.state != CONNECTOR_ACTIVE:
            raise ProjectAccountRefused("project_server_switched_off")
        try:
            credential = await self._servers.resolve_credential(owner_subject=owner, connector_id=connector.connector_id)
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-servers] a sign-in can't be read: %s", type(exc).__name__)
            raise ProjectAccountRefused("lender_must_sign_in_again") from None
        self._rule.check(connector, credential)
        chosen = [tool for tool in _offered(connector) if tool.descriptor_digest in digests]
        if len(chosen) != len(digests):
            raise ProjectAccountRefused("project_server_tool_changed")
        if sign_in_in([[tool.name, tool.description, tool.input_schema, tool.output_schema] for tool in chosen], [credential],
                      connector.endpoint):
            raise ProjectAccountRefused("project_server_answer_holds_the_sign_in")
        return connector

    async def _shown(self, loan: Mapping[str, Any], viewer: str, read: dict[tuple[str, str], Any] | None = None, *,
                     check_ticks: bool = True) -> dict[str, Any]:
        """``read`` keeps the servers of one list, so one used in many projects is read once."""
        mine, connector, read = loan["lender_subject"] == viewer, None, {} if read is None else read
        key = (loan["lender_subject"], loan["connector_id"])
        try:
            if key not in read:
                read[key] = None
                read[key] = await self._get(*key)
            connector = read[key]
        except Exception as exc:  # noqa: BLE001 - the row stays, so that it can still be ended
            LOGGER.warning("[connection-hub.project-servers] a server can't be read: %s", type(exc).__name__)
        away = connector is not None and connector.address_missing   # for a moment: nothing about it can be said
        same = connector is not None and not away and incarnation_of(connector) == loan["incarnation"]
        service = "" if connector is None else await self._name(connector)
        ticks, removed, most = {}, None, None
        if check_ticks and viewer and same and has_tick_choices(loan, connector):
            try:
                async with asyncio.timeout(LOOK_SECONDS):
                    role = await self._lender(loan["project_ref"], loan["lender_subject"], caller=viewer,
                                              service=service, own_agents=loan["own_agents"])
                if role["admin"] and role["chosen"] and role["term"] == loan["lender_term"]:
                    ticks = role.get("without_asking") or {}
                    most = most_of(connector, role.get("allowed_tools"), ticks)
                    history = role.get("without_asking_removed")
                    if isinstance(history, list):
                        removed = frozenset(history)
            except Exception as exc:  # noqa: BLE001 - the choice needs a current mark
                LOGGER.warning("[connection-hub.project-servers] current approval ticks are unavailable: %s", type(exc).__name__)
        offered = _tools_of(connector) if same else {}
        refused = same and loan.get("sign_in_refused_at") is not None   # by the server itself, when an agent last asked it
        writes = await self._writes_to(loan, connector) if mine and same and _sends(connector) else {}
        return {"loan_id": loan["loan_id"], "project_ref": loan["project_ref"], "name": connector.label if connector is not None else "",
                "purpose": loan.get("purpose", ""), **_purpose_changed(loan),
                "endpoint": "" if connector is None else address_for_others(connector.endpoint),
                "service": service,
                "lender_subject": loan["lender_subject"], "mine": mine, "tools": loan["tools"],
                "tools_allowed": loan["tools_allowed"], "own_agents": loan["own_agents"],
                "always": always_of(loan, connector if same else None, ticks, removed, most), "always_ticks": ticks_of(loan),
                "changed": sorted(name for name, digest in loan["tools"].items() if same and (
                    (getattr(connector, "asked", True) and offered.get(name) != digest) or _asks_for_more(loan, connector, name))),
                "state": "unknown" if away else "active" if same and connector.state == CONNECTOR_ACTIVE and not refused else "sign_in_needed",
                "sign_in_refused": refused,
                "allow_again": connector is not None and not away and not same and connector.state == CONNECTOR_ACTIVE,   # signed in anew
                **({"files_need_yes": new} if same and (new := _files_since(loan, connector)) else {}),
                **writes, **({"connector_id": loan["connector_id"]} if mine else {})}

    async def _writes_after(self, before: Mapping[str, Any] | None, connector: Any, own_agents: bool) -> dict[str, Any]:
        """To whom agents may write after the yes: as before only where the same record stays, with the same sign-in."""
        if before and before["own_agents"] == own_agents and before["incarnation"] == incarnation_of(connector):
            return await self._writes_to(before, connector)
        return {"may_write_to": {**MayWriteTo().shown(), **_of_what(connector)}, "write_to_is_firm": True}

    async def _list_now(self, before: Mapping[str, Any] | None, connector: Any, own_agents: bool) -> Mapping[str, Any]:
        """The same for a pick that lets a mail go without asking: a list that can't be read is none anybody has seen."""
        listed = (await self._writes_after(before, connector, own_agents))["may_write_to"]
        if listed is None:
            raise ProjectAccountRefused("project_server_list_changed")
        return listed

    async def _writes_to(self, loan: Mapping[str, Any], connector: Any) -> dict[str, Any]:
        """Only for the mailbox's owner. ``None``: it can't be read now, and nothing is sent meanwhile."""
        try:
            return {"may_write_to": {**(await self._platform.recipients.read(loan)).shown(), **_of_what(connector)}, "write_to_is_firm": True}
        except Exception as exc:  # noqa: BLE001 - the row stays
            LOGGER.warning("[connection-hub.project-servers] whom a mailbox may write to can't be read: %s", type(exc).__name__)
            return {"may_write_to": None}


def _within(connector: Any, role: Mapping[str, Any], tools: Collection[str]) -> dict[str, bool] | None:
    """The project's table (``most_of``); a refusal when one of these tools isn't in it."""
    most = most_of(connector, role.get("allowed_tools"), role.get("without_asking"))
    if most is not None and not set(tools) <= set(most):
        raise ProjectAccountRefused("project_tool_not_allowed")
    return most


def _several(connector: Any) -> bool:
    """Whether accounts of this service stand side by side in a project: only where the catalog says so of the kind, because
    its tools take the account themselves. Of every other service a second yes ends the first."""
    return isinstance(connector, PlatformConnector) and connector.entry.several is True


def _lowered(listed: Mapping[str, Any]) -> set[str]:
    return {one.lower() for one in listed["recipients"]}


def _listed_right(listed: Mapping[str, Any]) -> str:
    """In a question: the list as it was, whatever the order and the size of its letters."""
    return f"{_LISTED}{canonical_digest([listed['everyone'], sorted(_lowered(listed))])}"


def _purpose_changed(loan: Mapping[str, Any]) -> dict[str, Any]:
    if not loan.get("purpose_by") or not loan.get("purpose_at"):
        return {}
    return {"purpose_changed": {"by": loan["purpose_by"], "at": loan["purpose_at"].isoformat()}}


def _asks_for_more(loan: Mapping[str, Any], connector: Any, tool: str) -> bool:
    """Whether one of our servers' tools asks for another access than its yes was given for, as the question says it too. A yes from before
    that knew of no access is left to the question, which first lets it go over (``said_yeses.gone_over``)."""
    return isinstance(connector, PlatformConnector) and tool in loan["tools_allowed"] and tool in (loan.get("access_allowed") or {}) and (
        not agreed(loan, connector.entry, tool))


def _files_since(loan: Mapping[str, Any] | None, connector: Any) -> list[str]:
    """The tools of a record that take files since after its owner's yes: they go on without files until the next one."""
    return sorted(tool for tool in loan["tools_allowed"] if isinstance(connector, PlatformConnector) and tool in connector.entry.needs
                  and connector.entry.needs[tool].shown_files and not agreed_to_files(loan, connector.entry, tool)) if loan else []


def _sends(connector: Any) -> bool:
    return isinstance(connector, PlatformConnector) and (any(one.sends for one in connector.entry.needs.values()) or _in_channels(connector))


def _in_channels(connector: Any) -> bool:
    """A service whose posts go to one channel: its owner lists channels as they list addresses for a mailbox."""
    return isinstance(connector, PlatformConnector) and any(is_post(connector.entry, tool) for tool in connector.entry.needs)


def _of_what(connector: Any) -> dict[str, str]:
    return {"of": "channels"} if _in_channels(connector) else {}


def _checked_list(connector: Any, everyone: Any, recipients: Any) -> MayWriteTo:
    return (checked_channels if _in_channels(connector) else checked_list)(everyone, recipients)


def _replaced(row: Mapping[str, Any]) -> str:
    return next((right.removeprefix(_REPLACES) for right in row["rights"] if right.startswith(_REPLACES)), "")


def _picked_in(row: Mapping[str, Any], tools: Mapping[str, str]) -> list[str] | None:
    """The names picked for "always" in a question. None: its page knows no pick."""
    if _PICKED not in row["rights"]:
        return None
    picked = {right.rsplit(":", 1)[-1] for right in row["rights"] if right.startswith(_ALWAYS)}
    return sorted(name for name, digest in tools.items() if digest in picked)


def _always_right(connector: Any, tool: str, digest: str) -> str:
    return f"{_ALWAYS}{effect_of_call(connector, tool)}:{digest}"


def _access_rights(connector: Any, tools: Mapping[str, str]) -> list[str]:
    """In a question: the access of each tool the server says itself, together with the tool it is of."""
    if not isinstance(connector, PlatformConnector):
        return []
    return [f"{_ACCESS}{yes_digest(tools[tool], digest)}" for tool, digest in access_of(connector.entry, tools).items()]


def _tools_of(connector: Any) -> dict[str, str]:
    return {tool.name: tool.descriptor_digest for tool in _offered(connector)}


def _told(tool: RemoteMCPTool | None) -> dict[str, Any]:
    """One tool on a page: what its server says it is for and does. In a version that isn't known, nothing."""
    return {"description": ""} if tool is None else {"description": _shown(tool.description or ""), **effect_of(tool)}


def _shown(words: str) -> str:
    """A server's own words on this app's page: what can't be seen is left out, so nothing in them reads as something else."""
    return "".join(one for one in words if one.isprintable() or one == "\n").strip()[:2000]


def _offered(connector: Any) -> tuple[Any, ...]:
    """What the server offered when it was last asked, also when its owner hasn't accepted that for their own agents yet."""
    return connector.pending_tools if connector.descriptor_state == DESCRIPTOR_DRIFTED else connector.tools


__all__ = ["PAGE_PARAMETER", "PROVIDER", "ProjectServers", "ProjectServersConfig", "questions_of", "strict_connections"]
