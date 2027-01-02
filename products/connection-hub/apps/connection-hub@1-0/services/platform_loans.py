# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A loan of an account at one of this platform's own MCP servers: its card, and the call with it.

An outside server is called with its owner's sign-in there. A server of this platform asks for a Card instead, so each loan
has one of its own (``LoanCards``), in the lender's name: exactly one server, the tools the lender allowed, exactly one
account with the rights those tools need. It is made by the lender's yes and ends with the record.

The server checks that Card by itself at every call. It doesn't know the project: that the record is open, the agent belongs
to the project and the project allows the tool, only this app's door checks (``project_server_use``), and before every call.
So the access of such a Card never leaves this app: it is in no answer, no list, no error and no log line.

Which servers, kinds and accounts there are says ``platform_servers``. No service is named here.
"""

from __future__ import annotations

import asyncio
import logging
import time
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

from connection_hub.delegated_credentials.cards.identity import stable_resident_access_id
from connection_hub.delegated_credentials.named_service_policy import LOAN_CLIENT_PREFIX
from connection_hub.delegated_gateway.models import canonical_digest
from connection_hub.mcp_consent import CONSENT_NEEDED_CODE
from connection_hub.remote_mcp import RemoteMCPConnectorNotFound
from connection_hub.remote_mcp.models import CONNECTOR_ACTIVE, CONNECTOR_DISABLED, DESCRIPTOR_ACCEPTED, RemoteMCPTool

from . import mail_question, post_question
from .an_hour import an_hour
from .other_mailbox import MailboxRefused, OtherMailboxes, read_other_mailbox
from .project_account_loan import call_name
from .project_account_use import ProjectAccountRefused
from .project_mail_recipients import addresses_in, checked_arguments
from .project_server_loan import incarnation_of
from .said_yeses import agreed, agreed_to_files, counting, file_places, gone_over

LOGGER = logging.getLogger("kdcube.connection_hub.platform_loans")

#: The form of a tool asks for an id like that of an outside server. It names no connector of anybody.
TOOLS_OF = "mcp_" + "platform".ljust(24, "0")
PREFIX = "platform:"      # begins the id of every entry of this kind, and of no outside server's
OWN_ACCESS = "own_access"  # the way of signing in that such an entry shows
ACCESS_SECONDS = 3600     # renewed at a call once less than half is left: what nobody uses runs out by itself
ACCOUNT = "account_id"    # the argument in which these servers are told the account; this app sets it, no agent does
#: Why no Card is made for a lender who may not lend this any more. Any other failure may pass by itself.
_NO_RIGHT = frozenset({"delegated_access_grants_not_delegable", "delegated_access_resource_requires_admin",
                       "delegated_access_grants_not_allowed_for_resources", "delegated_access_unknown_resources"})
#: By which words these servers say that the account's person has to do something. An exact list: "title_required" is the agent's.
_FOR_ITS_PERSON = frozenset({
    CONSENT_NEEDED_CODE, "account_required", "agent_account_binding_required", "agent_grant_required", "claim_upgrade_required",
    "connect_required", "connection_required", "connections.consent_needed", "connections_account_required", "consent_required",
    "reconnect_required", "user_required"})


def is_platform(connector_id: Any) -> bool:
    return isinstance(connector_id, str) and connector_id.startswith(PREFIX)


# An argument a server closes to agents: only this app says in it that the account is lent to its owner's own agents alone.
FOR_OWN_AGENTS = "for_own_agents"
_PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,199}")   # the last part of an address: no way further, no question, no user


@dataclass(frozen=True)
class ToolNeeds:
    """What a Card must hold for one tool: the server's own rights, and the rights at the account. None may be empty."""

    grants: tuple[str, ...]
    claims: tuple[str, ...]
    recipients: tuple[str, ...] = ()   # its arguments that hold mail addresses (``project_mail_recipients``)
    sends: bool = False
    not_given: tuple[str, ...] = ()    # its arguments no agent may use
    publishes: bool = False            # others see it at once, and no argument says who
    our_reader: str = ""               # this app reads the mailbox itself; the server is never asked with such an account
    shown_files: tuple[str, ...] = ()  # of ``not_given``: taken in a call whose account's owner opens the files first
    place: bool = False                # it only gives a place in the store for a file that one of the others then names
    opens: tuple[tuple[str, str], ...] = ()   # arguments that name what is changed by its address, and how that begins
    closed_files: tuple[str, ...] = ()   # the same, while a yes to this tool is from before it took files (``files_as_agreed``)
    uploads: bool = False              # puts a file in the linked account


@dataclass(frozen=True)
class PlatformEntry:
    """One kind of service with one account of a person, as ``platform_servers`` answers it."""

    connector_id: str
    label: str
    service: str         # the name by which projects know this kind: an address without a key
    provider_id: str
    account_id: str
    incarnation: str     # another one after a sign-in that may be somebody else's
    connected: bool
    resource: str        # the server's key in the catalog
    url: str             # where it answers
    tools: tuple[RemoteMCPTool, ...]
    needs: Mapping[str, ToolNeeds] = field(default_factory=dict)
    service_label: str = ""      # what the kind is called, for an agent: whose account it is isn't its business
    private: tuple[str, ...] = ()   # what names the account and belongs in no refusal, such as its address
    several: bool = False   # a project may use several accounts of this kind side by side
    provider_label: str = ""   # what its provider is called, such as one of several that keep mail
    address: str = field(default="", repr=False)   # by which its letters name it, if they do
    effects: Mapping[str, str] = field(default_factory=dict)   # tool -> what it does, by its server's own marks (``each_time``)
    said: Mapping[str, str] = field(default_factory=dict)   # tool -> the fingerprint of the access its server itself says
    silent: tuple[str, ...] = ()   # the servers that don't answer, one of which has this kind: nothing is known of its tools
    letters: tuple[str, ...] = ()   # its tools that give an agent what others wrote: letters, messages, documents
    mail: tuple[str, ...] = ()      # those of ``readers`` that give letters, which anybody can send
    mailbox: bool = False           # whether it is a mailbox itself, whoever keeps it: the project's table doesn't count for one
    readers: tuple[str, ...] = ()   # the same of every kind of its server: a post is another kind than the mailbox that was read
    drafts: str = ""   # its one tool that writes to the same places as the one that sends, and sends nothing
    channel: ToolNeeds | None = None   # what the tool needs that says which channel a post goes to: for this app alone
    channel_tool: str = ""             # its name; the call of a post goes out only after it answered
    which: ToolNeeds | None = None     # the same for the one that says which mail an id means


@dataclass(frozen=True)
class PlatformConnector:
    """An entry in the form of a person's own server, so that a question, a record and a page treat both alike."""

    owner_subject: str
    entry: PlatformEntry = field(repr=False)
    credential_mode: str = OWN_ACCESS
    descriptor_state: str = DESCRIPTOR_ACCEPTED
    pending_tools: tuple[RemoteMCPTool, ...] = ()
    address_missing: bool = False
    asked: bool = True   # False: only looked up, so nothing is known of its tools now

    connector_id = property(lambda self: self.entry.connector_id)
    label = property(lambda self: self.entry.label)
    endpoint = property(lambda self: self.entry.service)
    credential_ref = property(lambda self: self.entry.incarnation)
    tools = property(lambda self: self.entry.tools)
    state = property(lambda self: CONNECTOR_ACTIVE if self.entry.connected else CONNECTOR_DISABLED)


class LoanCards:
    """``access()`` is the service for Cards. ``person(subject)`` answers somebody's present roles, never kept ones."""

    def __init__(self, *, access: Callable[[], Awaitable[Any]], person: Callable[[str], Awaitable[Mapping[str, Any]]],
                 clock: Callable[[], float] = time.time) -> None:
        self._access, self._person, self._clock = access, person, clock

    async def make(self, loan: Mapping[str, Any], entry: PlatformEntry) -> str:
        """The Card for what the lender allowed, in place of the one before, and its access. What an admin set lower is
        the record's: they may set it back without the lender. A tool the platform no longer has takes no other with it."""
        tools = _tools(loan, entry)
        needs = [entry.needs[tool] for tool in tools]
        # an empty list would count as every right of the account, or as every account
        if (not tools or not entry.account_id or not entry.provider_id or not entry.resource
                or any(not _whole(one.grants) or not _whole(one.claims) for one in needs)):
            raise ProjectAccountRefused("project_server_rights_unclear")
        made = await (await self._access()).create_access(
            await self._person(loan["lender_subject"]), label="Loan", client_id=client_of(loan["loan_id"]),
            merge_existing=False, ttl_seconds=ACCESS_SECONDS, operations=_on_card(tools, entry),
            # else the Card would keep the access of an earlier yes, and its server refuse each call after a new one
            _accepted_operations={entry.resource: _on_card([
                tool for tool in tools if tool in entry.said and (entry.needs[tool].place or dict(loan.get("access_allowed") or {}).get(tool) == entry.said[tool])], entry)},
            resource_grants={entry.resource: _together(one.grants for one in needs)},
            resource_operations={entry.resource: _on_card(tools, entry)},
            # none for a mailbox this app reads itself: then the Card tells the tools and opens no account
            account_scope={} if any(one.our_reader for one in needs) else {
                entry.provider_id: {entry.account_id: _together(one.claims for one in needs)}})
        access = str(made.get("access_token") or "") if made.get("ok") is True else ""
        if not access:
            LOGGER.warning("[connection-hub.platform-loans] no card: %s", made.get("error"))
            if made.get("error") in _NO_RIGHT:
                raise LenderMayNot("lender_may_not_lend_this")
            raise ProjectAccountRefused("project_server_unavailable", retryable=True)
        return access

    async def access(self, loan: Mapping[str, Any], entry: PlatformEntry) -> str:
        """The access for one call. Only for a record the door has just found open."""
        if held := await self._held(loan, entry, ACCESS_SECONDS / 2):
            return held
        try:
            return await self.make(loan, entry)
        except LenderMayNot:
            raise
        except ProjectAccountRefused as refusal:
            # two calls at once: the other one has renewed it, or the old one lasts for this call
            if refusal.retryable and (held := await self._held(loan, entry, 30)):
                return held
            raise

    async def holds(self, loan: Mapping[str, Any], entry: PlatformEntry) -> dict[str, Any] | None:
        """What this loan's Card holds for its account, also after its access has run out. None: there is none, or it isn't for
        exactly this server and this account. A Card for a mailbox this app reads itself names no account (``make``)."""
        held = await (await self._access()).agent_card_rights(
            grantor_subject=loan["lender_subject"], client_id=client_of(loan["loan_id"]))
        if held is None or set(held["resource_grants"]) != {entry.resource}:
            return None
        accounts = held["account_scope"] or {entry.provider_id: {entry.account_id: ()}}
        if set(accounts) != {entry.provider_id} or set(accounts[entry.provider_id]) != {entry.account_id}:
            return None
        return {"tools": held["resource_operations"].get(entry.resource, ()), "grants": held["resource_grants"][entry.resource],
                "claims": accounts[entry.provider_id][entry.account_id]}

    async def newer(self, loan: Mapping[str, Any], entry: PlatformEntry, than: str) -> str:
        """The access another call has put in place of this one meanwhile, or "": then the server's no was meant."""
        held = await self._held(loan, entry, 0)
        return held if held != than else ""

    async def _held(self, loan: Mapping[str, Any], entry: PlatformEntry, seconds: float) -> str:
        held = await (await self._access()).agent_access_token(
            grantor_subject=loan["lender_subject"], client_id=client_of(loan["loan_id"]), resources=[entry.resource])
        if not held or int(held.get("expires_at") or 0) - self._clock() < seconds:
            return ""
        if sorted(held["resource_operations"].get(entry.resource, ())) != _on_card(_tools(loan, entry), entry):
            return ""   # made before the lender's last yes
        return str(held.get("access_token") or "")

    async def end(self, loan: Mapping[str, Any]) -> None:
        """Takes the Card away. A failure is only logged: the record has ended, no door opens for it, and without a door
        nothing renews the access."""
        subject = loan["lender_subject"]
        try:
            done = await (await self._access()).revoke_access(
                {"user_id": subject}, access_id=stable_resident_access_id(subject, client_of(loan["loan_id"])))
            failed = "" if done.get("ok") is True else str(done.get("error"))
        except Exception as exc:  # noqa: BLE001 - its kind only
            failed = type(exc).__name__
        if failed:
            LOGGER.warning("[connection-hub.platform-loans] a card isn't ended: %s", failed)


class MailLimitReached(ProjectAccountRefused):
    """This mailbox wrote as much in the last hour as agents may, in all or without a question. An agent's own program knows this
    reason and passes on when it goes on."""

    def __init__(self, seconds: int) -> None:
        super().__init__("project_mail_limit_reached")
        self.seconds = seconds


class ServerSilent(ProjectAccountRefused):
    """A server of this platform doesn't say its tools now. It may again in a moment; nothing else stands in for it."""

    def __init__(self) -> None:
        super().__init__("project_server_unavailable", retryable=True)


class LenderMayNot(ProjectAccountRefused):
    """The lender no longer has the right to lend this: the record ends."""


def place_digest(tool: str) -> str:
    """Of a tool that only gives a place: no yes stands behind it that new words could end."""
    return canonical_digest(["a place for a file", tool])


def files_as_agreed(loan: Mapping[str, Any], connector: PlatformConnector) -> PlatformConnector:
    """Files are open at a tool only where both yeses were given when it already took them: the project's (``files_too``) and the
    account owner's. With one from before the tool goes on as it did, without files."""
    entry, needs = connector.entry, dict(connector.entry.needs)
    for tool, need in entry.needs.items():
        if need.shown_files and not (tool in loan.get("files_too", ()) and agreed_to_files(loan, entry, tool)):
            needs[tool] = replace(need, shown_files=(), closed_files=need.shown_files)
    return replace(connector, entry=replace(entry, needs=needs))


class PlatformLoans:
    """What the door and the people's page need for such a loan.

    ``one(owner, connector_id, tools)`` answers a ``PlatformEntry`` or None, with the server's tools of now or, where
    ``tools`` is given, with what ``tools(url)`` answers. ``list_tools(url, access)`` answers them for a loan whose Card stands. ``allowed(control, entry, tool)`` is the project's
    ceiling. ``asks_each_time(found, resource)`` says whether a person is wanted for each call. ``send(url, access, tool,
    arguments)`` calls the server on this machine. ``recipients`` keeps to whom each mailbox may write in a project, and ``count(subject,
    account, only_look)`` counts what it writes: 0, or the seconds to wait; a question only looks. Without them nothing is written.

    Made for one request: a server is asked for its tools once in it, for all its kinds and accounts. They are the same for
    everybody; what each record may use of them is looked up in the record.
    """

    def __init__(self, *, one: Callable[..., Awaitable[PlatformEntry | None]],
                 list_tools: Callable[[str, str], Awaitable[Iterable[RemoteMCPTool]]],
                 allowed: Callable[[Any, PlatformEntry, str], bool], asks_each_time: Callable[[Any, str], Awaitable[bool]],
                 cards: LoanCards, send: Callable[..., Awaitable[Any]], recipients: Any = None,
                 count: Callable[..., Awaitable[int]] | None = None,
                 count_unasked: Callable[[str, str], Awaitable[int]] | None = None,
                 count_wrong_channels: Callable[..., Awaitable[int]] | None = None,
                 count_mail_heads: Callable[[str, str], Awaitable[int]] | None = None,
                 mailboxes: OtherMailboxes | None = None,
                 files_too: Callable[[Any, PlatformEntry, str], bool] = lambda *_: False) -> None:
        self._one, self._allowed, self._asks, self.cards, self._send = one, allowed, asks_each_time, cards, send
        self._list_tools, self.recipients, self._count = list_tools, recipients, count
        self._mailboxes, self._files_too = mailboxes, files_too
        self._count_unasked = count_unasked   # the same for what goes without a question; None: nothing goes
        self._count_wrong_channels = count_wrong_channels   # names that lead to no channel; None: no channel is asked for
        self._count_mail_heads = count_mail_heads   # mails looked up for a question; None: none is looked up
        self._live: dict[str, tuple[RemoteMCPTool, ...]] = {}
        self._asking: dict[str, asyncio.Lock] = {}

    async def get(self, *, owner_subject: str, connector_id: str) -> PlatformConnector:
        """The entry with its tools of now. Only for the person whose it is, while they are signed in."""
        entry = _found(await self._one(owner_subject, connector_id, None))
        return PlatformConnector(owner_subject=owner_subject, entry=entry, asked=not entry.silent)

    async def named(self, *, owner_subject: str, connector_id: str) -> PlatformConnector:
        """The entry without its tools, for a name, a state or an address. A server that says its tools itself is asked for
        it, once in a request."""
        async def nothing(_url: str) -> tuple:
            return ()
        return PlatformConnector(owner_subject=owner_subject, asked=False,
                                 entry=_found(await self._one(owner_subject, connector_id, nothing)))

    async def of(self, loan: Mapping[str, Any]) -> PlatformConnector:
        """The entry with its tools of now, asked with the loan's own Card. Only for a record the door found open."""
        looked_up = await self.named(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"])
        entry = looked_up.entry
        if not entry.connected or incarnation_of(looked_up) != loan["incarnation"]:
            return looked_up   # the door refuses it: no Card is made for it
        if entry.silent:
            raise ServerSilent
        async with self._asking.setdefault(entry.url, asyncio.Lock()):   # whoever gets no answer leaves it to the next one
            if entry.url not in self._live:
                if entry.said:   # told without a Card: one made here would come before anybody looked whether the yes still counts
                    found = await self._list_tools(entry.url, "")
                else:
                    _access, found = await self._with_card(loan, entry, lambda access: self._list_tools(entry.url, access))
                self._live[entry.url] = tuple(found)
        live = self._live[entry.url]
        return replace(looked_up, asked=True, entry=replace(entry, tools=tuple(tool for tool in live if tool.name in entry.needs)))

    async def gone_over(self, loan: Mapping[str, Any], connector: PlatformConnector, records: Any) -> Mapping[str, Any]:
        """The record with its earlier yeses as they count now (``said_yeses``). Before a Card is made or renewed for it."""
        try:
            return await gone_over(loan, connector.entry, cards=self.cards, records=records)
        except Exception as exc:  # noqa: BLE001 - its kind only; nobody is asked for a new yes because something was away
            LOGGER.warning("[connection-hub.platform-loans] an earlier yes can't be looked at: %s", type(exc).__name__)
            raise ProjectAccountRefused("project_server_unavailable", retryable=True) from None

    def allowed_of(self, control: Any, connector: PlatformConnector, tools: Iterable[str]) -> set[str]:
        """The tools the project's Card lets its agents use now. An answer that isn't a plain yes is a no."""
        return {tool for tool in tools if self._allowed(control, connector.entry, tool) is True}

    def places(self, control: Any, connector: PlatformConnector, loan: Mapping[str, Any], tools: Iterable[str]) -> dict[str, str]:
        """The tools that give a place for a file, each with a fingerprint: open exactly where one of ``tools`` takes files now.
        Nobody ticks them and no record names them."""
        entry = connector.entry
        takes = (
            tool for tool in tools
            if tool in entry.needs and entry.needs[tool].shown_files
            and agreed(loan, entry, tool) and agreed_to_files(loan, entry, tool)
            and self._allowed(control, entry, tool) is True
            and self._files_too(control, entry, tool) is True
        )
        return {tool: place_digest(tool) for tool in file_places(entry, takes)}

    def files_too(self, control: Any, connector: PlatformConnector) -> dict[str, list[str]]:
        """The tools whose files the project's Card lets its agents send, for the record as it counts now (``files_as_agreed``)."""
        return {"files_too": sorted(tool for tool, need in connector.entry.needs.items()
                                    if need.shown_files and self._files_too(control, connector.entry, tool) is True)}

    async def asks_each_time(self, found: Any, connector: PlatformConnector) -> bool:
        for resource in connector.entry.silent or (connector.entry.resource,):
            if await self._asks(found, resource):
                return True
        return False

    @staticmethod
    def offered(connector: PlatformConnector) -> Any:
        """The tools as an agent sees them: without the account, which isn't theirs to choose, and what they may not use."""
        needs = connector.entry.needs

        def shown(tool: Any) -> Any:
            need = needs.get(tool.name)
            files = need.shown_files if need is not None else ()
            return replace(tool, input_schema=_without(
                tool.input_schema, {ACCOUNT, *(set(need.not_given) - set(files) if need is not None else ())}))
        tools = tuple(map(shown, connector.tools))
        return SimpleNamespace(tools=tools, descriptor_digest=canonical_digest(
            {tool.name: tool.descriptor_digest for tool in tools}))

    async def checked(self, loan: Mapping[str, Any], connector: PlatformConnector, tool: str,
                      arguments: Mapping[str, Any], *, drafts: str = "", outside: list[str] | None = None,
                      opened: bool = False, counts: bool = True) -> Mapping[str, Any]:
        """The arguments as they may go to the server, or a refusal. Asked for every call, before it is written down.
        ``drafts``: this tool gets them in the place of the one that sends; then both have to take them.
        ``outside``: the mailbox's owner is asked about this very call. Then it gets the addresses that aren't on their list, and
        they are no refusal while that list is empty; without it, or with an address in it, they are. ``opened``: that owner can open this call's files before they say yes.
        ``counts`` False: it only asks now and nothing leaves, so it takes no place of the hour's."""
        needs = connector.entry.needs.get(tool)
        if needs is None:
            raise ProjectAccountRefused("project_server_tool_not_given")
        not_given = {*needs.not_given, *(connector.entry.needs[drafts].not_given if drafts else ())}
        if opened and not drafts:
            not_given -= set(needs.shown_files)
        if any(arguments.get(name) for name in not_given):
            raise ProjectAccountRefused("project_server_argument_not_given")
        arguments = {name: value for name, value in arguments.items() if name not in not_given}
        if FOR_OWN_AGENTS in needs.not_given and loan.get("own_agents") is True:
            arguments[FOR_OWN_AGENTS] = True
        if not needs.recipients:
            if needs.publishes or needs.uploads:
                await self._place(loan, connector, only_look=not counts)
            return arguments
        may = None
        if needs.sends:
            try:
                may = await self.recipients.read(loan)
            except Exception as exc:  # noqa: BLE001 - its kind only; also when nothing keeps them here
                LOGGER.warning("[connection-hub.platform-loans] whom a mailbox may write to can't be read: %s", type(exc).__name__)
                raise ProjectAccountRefused("project_mail_recipients_unavailable", retryable=True) from None
        if outside is not None and may is not None:
            # a list with an address in it is a limit: nobody is asked about another one. Without any the owner decides each time
            arguments = checked_arguments(arguments, needs.recipients, may if may.recipients else None)
            outside.extend(may.refused(one for name in needs.recipients for one in addresses_in(arguments.get(name))))
        else:
            arguments = checked_arguments(arguments, needs.recipients, may)
        await self._place(loan, connector, only_look=not counts)
        return arguments

    async def takes_its_place(self, loan: Mapping[str, Any], connector: PlatformConnector, tool: str) -> None:
        """Count a send, post or upload after the owner's approval is used."""
        need = connector.entry.needs[tool]
        if need.recipients or need.publishes or need.uploads:
            await self._place(loan, connector, only_look=False)

    async def takes_a_place_at_an_added_service(self, loan: Mapping[str, Any], connector: Any) -> None:
        """The same for a call of a service somebody added, where the project has a tick and so the numbers of an hour."""
        await self._place(loan, connector, only_look=False)

    async def _place(self, loan: Mapping[str, Any], connector: Any, *, only_look: bool) -> None:
        try:
            most = an_hour(loan.get("an_hour"))["account"]
            wait = await self._count(loan["lender_subject"], counted_account(connector), only_look=only_look,
                                     project=loan["project_ref"], most=most)
        except Exception as exc:  # noqa: BLE001 - its kind only; also when nothing counts here
            LOGGER.warning("[connection-hub.platform-loans] a mailbox's messages can't be counted: %s", type(exc).__name__)
            raise ProjectAccountRefused("project_mail_limit_unavailable", retryable=True) from None
        if wait:
            raise MailLimitReached(wait)

    async def goes_unasked(self, loan: Mapping[str, Any], connector: PlatformConnector, tool: str, arguments: Mapping[str, Any]) -> bool:
        """Whether a message whose owner picked "always" needs no question: it goes only to addresses they listed. An address that
        isn't on the list is refused later, not asked about. Without a list, or when it can't be read, it isn't sent unasked. A post in
        a channel is the same with its channels (``allows_channel``); what is published for everybody has no list."""
        needs = connector.entry.needs[tool]
        in_channel = post_question.is_post(connector.entry, tool)
        if needs.publishes and not in_channel:
            return True
        addresses = [one for name in needs.recipients for one in addresses_in(arguments.get(name))]
        try:
            may = await self.recipients.read(loan)
            return not may.names_nobody() and (in_channel or (bool(addresses) and not may.refused(addresses)))
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.platform-loans] whether a message goes unasked can't be read: %s", type(exc).__name__)
            return False

    async def takes_an_unasked_place(self, loan: Mapping[str, Any], connector: Any, *, agent: str) -> None:
        """The last step before a message goes without a question: one of the few of this hour. Over it nothing goes and nobody is
        asked; the agent hears when it goes on."""
        try:
            most = an_hour(loan.get("an_hour"))["agent"]
            wait = await self._count_unasked(loan["lender_subject"], counted_account(connector), project=loan["project_ref"], agent=agent,
                                             most=most)
        except Exception as exc:  # noqa: BLE001 - its kind only; also when nothing counts here
            LOGGER.warning("[connection-hub.platform-loans] messages without a question can't be counted: %s", type(exc).__name__)
            raise ProjectAccountRefused("project_mail_limit_unavailable", retryable=True) from None
        if wait:
            raise MailLimitReached(wait)
        await self._place(loan, connector, only_look=False)

    async def allows_channel(self, loan: Mapping[str, Any], channel_id: str, *, unasked: bool = False) -> None:
        """Refused where the account's owner has listed channels and this one isn't among them: nobody is asked about it. ``unasked``: the
        post goes without a question, so the channel must stand there itself, also when the list was emptied a moment ago."""
        try:
            may = await self.recipients.read(loan)
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.platform-loans] where an account may post can't be read: %s", type(exc).__name__)
            raise ProjectAccountRefused("project_mail_recipients_unavailable", retryable=True) from None
        if not post_question.is_listed(may, channel_id, unasked=unasked):
            raise ProjectAccountRefused(post_question.NOT_LISTED)

    async def channels_as_kept(self, loan: Mapping[str, Any], connector: PlatformConnector, may: Any, now: Any) -> Any:
        """The channels their owner names, each with its id. One that stands there already keeps the id it was listed with."""
        kept = {one.partition(" ")[2].lower(): one for one in now.recipients}
        tool = post_question.posts_of(connector.entry)[0]
        found = [kept.get(name.lower()) or post_question.kept_channel(await self._post_channel(loan, connector, name, tool))
                 for name in may.recipients]
        return replace(may, recipients=tuple(found))

    async def outside(self, loan: Mapping[str, Any], tool: str, arguments: Mapping[str, Any], *, limit: bool = False,
                      channel: tuple[str, str] = ("", "")) -> list[str] | None:
        """The addresses in these arguments that the mailbox's owner hasn't listed, for their own page. ``limit``: only those that keep
        the message from going, whatever its owner says to it. ``channel``: the id and the name of the one a post would go to.
        For a channel preview, None means its owner has no channel list."""
        entry = (await self.named(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"])).entry
        needs = entry.needs.get(tool)
        if needs is None or not (needs.sends or channel[0]):
            return []
        may = await self.recipients.read(loan)
        if channel[0]:
            if not limit and may.names_nobody():
                return None
            listed = channel[0] in {one.partition(" ")[0] for one in may.recipients}
            return [] if may.everyone or listed or (limit and not may.recipients) else [channel[1]]
        if limit and not may.recipients:   # without an address there is no limit but the question itself
            return []
        return may.refused(one for name in needs.recipients for one in addresses_in(arguments.get(name)))

    async def files_of(self, loan: Mapping[str, Any], tool: str) -> tuple[str, ...]:
        """Which arguments of this tool hold files, as its server says, for the page of the account's owner. Without an answer it
        raises: a page that takes a file for plain words would let somebody approve what they can't read."""
        needs = (await self.named(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"])).entry.needs.get(tool)
        if needs is None:
            raise ProjectAccountRefused("project_server_unavailable", retryable=True)
        return needs.shown_files

    async def opens_in(self, loan: Mapping[str, Any], tool: str, arguments: Mapping[str, Any]) -> dict[str, str]:
        """The addresses in these arguments that the account's owner may open first. Each is put together here, from how its server
        says that it begins and one plain name: an address an agent thought of is never one."""
        needs = (await self.named(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"])).entry.needs.get(tool)
        found = {}
        for name, begins in needs.opens if needs is not None else ():
            value = arguments.get(name)
            rest = value.strip().removeprefix(begins).rstrip("/") if isinstance(value, str) and value.strip().startswith(begins) else ""
            if _PLAIN_NAME.fullmatch(rest):
                found[name] = begins + rest
        return found

    async def call(self, loan: Mapping[str, Any], connector: PlatformConnector, tool: str,
                   arguments: Mapping[str, Any], *, before_dispatch: Callable[[], None] | None = None) -> tuple[str, Any]:
        """The access it was called with, for the door's last look, and the answer as the agent may have it."""
        entry = connector.entry
        if ACCOUNT in arguments:
            raise ProjectAccountRefused("project_server_account_is_set")
        if ours := entry.needs[tool].our_reader:
            access = await self.cards.access(loan, entry)   # also here: its lender may still lend it
            if before_dispatch is not None:
                before_dispatch()
            return access, await self._read_here(loan["lender_subject"], entry.account_id, ours, arguments)
        asked = {**arguments, ACCOUNT: entry.account_id}

        def send(access: str) -> Awaitable[Any]:
            if before_dispatch is not None:
                before_dispatch()
            return self._send(entry.url, access, tool, asked)

        access, answer = await self._with_card(loan, entry, send)
        return access, _for_the_agent(answer, loan, entry)

    async def post_channel(self, loan: Mapping[str, Any], connector: PlatformConnector, name: Any, *, answered: bool = False,
                           tool: str) -> dict[str, Any]:
        """The channel a post would go to, asked before its account's owner is (``post_question``). Whatever isn't a clear answer
        is a refusal. ``answered``: it comes back with its owner's yes for this very name, which nobody's wrong names may stop."""
        if not answered and (wait := await self._wrong_channels(loan, connector, only_look=True)):
            raise post_question.ChannelRefused(post_question.TOO_MANY, retry_after_seconds=wait)
        try:
            return await self._post_channel(loan, connector, name, tool)
        except post_question.ChannelRefused:
            await self._wrong_channels(loan, connector, only_look=False)
            raise

    async def _wrong_channels(self, loan: Mapping[str, Any], connector: PlatformConnector, *, only_look: bool) -> int:
        try:
            return await self._count_wrong_channels(loan["lender_subject"], connector.entry.account_id, only_look=only_look)
        except Exception as exc:  # noqa: BLE001 - its kind only; also when nothing counts here
            LOGGER.warning("[connection-hub.platform-loans] wrong channels can't be counted: %s", type(exc).__name__)
            raise ProjectAccountRefused(post_question.NOT_READ, retryable=True) from None

    async def _post_channel(self, loan: Mapping[str, Any], connector: PlatformConnector, name: Any, tool: str) -> dict[str, Any]:
        entry = connector.entry
        if not post_question.can_ask(entry, tool):
            raise ProjectAccountRefused(post_question.NOT_READ, retryable=True)
        if not isinstance(name, str) or not 1 < len(name.strip()) <= 81:
            raise post_question.ChannelRefused(post_question.NOT_THIS_CHANNEL)
        asked = {"channel": name.strip(), ACCOUNT: entry.account_id}
        try:
            _access, answer = await self._with_card(loan, entry, lambda access: self._send(entry.url, access, entry.channel_tool, asked))
        except ProjectAccountRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.platform-loans] a channel can't be read: %s", type(exc).__name__)
            raise ProjectAccountRefused(post_question.NOT_READ, retryable=True) from None
        plain = answer.model_dump(mode="json") if hasattr(answer, "model_dump") else answer
        refused = _refusal(plain)
        if refused is not None and refused & _FOR_ITS_PERSON:
            raise ProjectAccountRefused("lender_must_sign_in_again")
        return post_question.channel_from(plain, refused=refused, name=name, account_id=entry.account_id)

    async def which_mail(self, loan: Mapping[str, Any], connector: PlatformConnector, message_id: str) -> str:
        """The mail its account's owner is asked about, as a row keeps it (``mail_question``). Whatever goes wrong is UNREAD."""
        entry = connector.entry
        try:
            async with asyncio.timeout(mail_question.SECONDS):
                if entry.which is None or self._count_mail_heads is None or await self._count_mail_heads(loan["lender_subject"], entry.account_id):
                    return mail_question.UNREAD
                if entry.which.our_reader:
                    said = await self._read_here(loan["lender_subject"], entry.account_id, entry.which.our_reader, {mail_question.MESSAGE_ID: message_id})
                    return mail_question.mail_from({"ret": {**(said["ret"] or {}), "account_id": entry.account_id}}, account_id=entry.account_id)
                asked = {mail_question.MESSAGE_ID: message_id, ACCOUNT: entry.account_id}
                _access, answer = await self._with_card(loan, entry, lambda access: self._send(entry.url, access, mail_question.WHICH, asked))
                return mail_question.mail_from(answer.model_dump(mode="json") if hasattr(answer, "model_dump") else answer, account_id=entry.account_id)
        except Exception as exc:  # noqa: BLE001 - its kind only: the question stands without it
            LOGGER.warning("[connection-hub.platform-loans] which mail it is can't be read: %s", type(exc).__name__)
            return mail_question.UNREAD

    async def _read_here(self, owner: str, account_id: str, ours: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """The answer of our own reader, in the form of the server's. A refusal has our words, none of the mailbox's."""
        try:
            return {"ok": True, "error": None, "ret": await read_other_mailbox(self._mailboxes, owner, account_id, ours, arguments)}
        except MailboxRefused as refusal:
            if refusal.code in ("mailbox_password_refused", "lender_must_sign_in_again"):
                raise ProjectAccountRefused("lender_must_sign_in_again") from None
            return {"ok": False, "error": {"code": refusal.code, "message": refusal.message or "The mailbox gave no mail for this call.",
                                           **({"retryable": True} if refusal.retryable else {})},
                    "ret": None}

    async def _with_card(self, loan: Mapping[str, Any], entry: PlatformEntry,
                         ask: Callable[[str], Awaitable[Any]]) -> tuple[str, Any]:
        """Ask the server with the loan's access. A second call may renew the Card between our reading and our asking: then the
        server refuses the old access before it does anything (401), and the new one is tried once."""
        access = await self.cards.access(loan, entry)
        try:
            return access, await ask(access)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 401 or not (newer := await self.cards.newer(loan, entry, access)):
                raise
        return newer, await ask(newer)


def _found(entry: PlatformEntry | None) -> PlatformEntry:
    if entry is None:
        raise RemoteMCPConnectorNotFound("connector_not_found")
    return entry


def client_of(loan_id: str) -> str:
    return f"{LOAN_CLIENT_PREFIX}{loan_id}"


def without_loan_cards(listing: Mapping[str, Any]) -> dict[str, Any]:
    """A person's list of Cards without those of loans: they stand under their loan and end with it."""
    return {name: [one for one in value if not (isinstance(one, Mapping)
                                                and str(one.get("client_id") or "").startswith(LOAN_CLIENT_PREFIX))]
            if isinstance(value, list) else value for name, value in listing.items()}


def _tools(loan: Mapping[str, Any], entry: PlatformEntry) -> list[str]:
    return counting(loan, entry)


def counted_account(connector: Any) -> str:
    """The account whose messages are counted: at a service somebody added its connection is the account."""
    return connector.entry.account_id if isinstance(connector, PlatformConnector) else connector.connector_id


def _on_card(tools: list[str], entry: PlatformEntry) -> list[str]:
    """What the loan's Card names: the allowed tools and, beside a post, the one that says its channel, beside what reads mail, the one
    that says which mail it is. These get no right the others don't have (``PlatformServers._for_this_app``)."""
    beside = {entry.channel_tool} if entry.channel is not None and any(one in tools for one in post_question.posts_of(entry)) else set()
    if entry.which is not None and not entry.which.our_reader and any(one in tools for one in entry.mail):
        beside.add(mail_question.WHICH)
    return sorted({*tools, *beside}) if beside else tools


def _whole(rights: Iterable[str]) -> bool:
    """At least one right, each of them named: ``*`` would be every one."""
    named = list(rights)
    return bool(named) and all(isinstance(one, str) and one.strip() and one.strip() != "*" for one in named)


def _together(rights: Iterable[Iterable[str]]) -> list[str]:
    return sorted({one for some in rights for one in some})


def _without(schema: Mapping[str, Any], names: set[str]) -> dict[str, Any]:
    shown = dict(schema)
    if isinstance(shown.get("properties"), Mapping):
        shown["properties"] = {name: one for name, one in shown["properties"].items() if name not in names}
    if isinstance(shown.get("required"), (list, tuple)):
        shown["required"] = [name for name in shown["required"] if name not in names]
    return shown


def _for_the_agent(answer: Any, loan: Mapping[str, Any], entry: PlatformEntry) -> Any:
    """The account under the loan's name. A refusal that names the lender's account, or carries a link for them, is one
    plain word instead: such a link is for the person whose account it is."""
    plain = answer.model_dump(mode="json") if hasattr(answer, "model_dump") else answer
    reasons = _refusal(plain)
    if reasons is not None:
        if reasons & _FOR_ITS_PERSON:
            raise ProjectAccountRefused("lender_must_sign_in_again")
        names = [one for one in (entry.account_id, *entry.private) if one]
        if any("://" in text or any(name in text for name in names) for text in _texts(plain)):
            raise ProjectAccountRefused("project_server_refused_it")
    return _renamed(plain, entry.account_id, call_name(loan["loan_id"]))


def _refusal(answer: Any) -> set[str] | None:
    """The words of a refusal wherever the server put it, or None for an answer that is none."""
    found: set[str] = set()
    refused = False
    todo = [answer]
    while todo:
        one = todo.pop()
        if isinstance(one, Mapping):
            if one.get("ok") is False or one.get("isError") is True or one.get("is_error") is True:
                refused = True
            for name in ("error", "reason", "code", "status", "kind"):
                if isinstance(one.get(name), str):
                    found.add(one[name])
            todo.extend(value for name, value in one.items() if name in {
                "error", "structuredContent", "structured_content", "result", "consent"})
    return found if refused or found & _FOR_ITS_PERSON else None


def refused_in(answer: Any) -> bool:
    return _refusal(answer) is not None


def _texts(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for name, one in value.items():
            yield from _texts(name)
            yield from _texts(one)
    elif isinstance(value, (list, tuple)):
        for one in value:
            yield from _texts(one)


def _renamed(value: Any, account: str, name: str) -> Any:
    if isinstance(value, str):
        return value.replace(account, name)
    if isinstance(value, Mapping):
        return {_renamed(key, account, name): _renamed(one, account, name) for key, one in value.items()}
    if isinstance(value, (list, tuple)):
        return [_renamed(one, account, name) for one in value]
    return value


__all__ = ["ACCESS_SECONDS", "LenderMayNot", "LoanCards", "MailLimitReached", "OWN_ACCESS", "PREFIX", "PlatformConnector", "PlatformEntry",
           "PlatformLoans", "ServerSilent", "ToolNeeds", "TOOLS_OF", "client_of", "counted_account", "is_platform", "refused_in", "without_loan_cards"]
