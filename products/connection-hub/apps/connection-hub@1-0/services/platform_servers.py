# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The servers of this deployment a project may allow, as entries beside a person's own outside servers.

Each kind of service with each account of the person that fits is one entry, so a page adds it as it adds any server. Which
servers these are says the catalog entry (``project_decides``). Which kind a tool belongs to and what it needs says the server
itself (``tools_from_server``), or the entry where it still lists its tools; both are read in one place (``needs_of``). No
service has its name here.

A tool is left out, and refused at every call, when it has a stricter way of its own, when it says no right or no account
(a tool that lists accounts needs none), or when the server doesn't have it now.

A server is asked inside this process, by the platform's own call for that (``ServersSay``): once in a request, in nobody's
name, and the same for everybody. Nothing is kept between two requests. One that doesn't answer is never taken for one without
tools, and what stood in the settings before doesn't take its place: its entries stay, and say that it doesn't answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any
from urllib.parse import quote, unquote

from connection_hub.delegated_credentials.catalog.descriptors import same_server_access, yes_to_files
from connection_hub.delegated_credentials.catalog.server_tools import (
    read_server_tool,
    rights_of_servers,
    said_services,
    says_read_only,
)
from connection_hub.delegated_credentials.oauth.config import oauth_delegated_config_from_connections
from connection_hub.delegated_credentials.named_service_policy import project_tool_apps, project_tool_needs
from connection_hub.delegated_to_kdcube.models import as_str_list
from connection_hub.remote_mcp.address import NO_HOST, host_of
from connection_hub.remote_mcp.models import RemoteMCPTool, says_it_deletes, says_it_reads

from .each_time import CHANGES, DELETES, READS, a_tick_lets, for_page
from .old_yeses import Successor
from .other_mailbox import CLAIM, OUR_READER, OUR_WHICH, PROVIDER, catalog_provider
from . import mail_question, post_question
from .platform_loans import PREFIX, TOOLS_OF, PlatformConnector, PlatformEntry, ServerSilent, ToolNeeds

LOGGER = logging.getLogger("kdcube.connection_hub.platform_servers")
OTHER = "Other"


class ServersSay:
    """What the servers of this deployment say of their tools. ``ask(resource)`` answers a list as ``tools/list`` gives it, or
    raises. Made for one request: whoever needs a server's tools in it gets the same answer."""

    def __init__(self, ask: Callable[[str], Awaitable[Iterable[Mapping[str, Any]]]]) -> None:
        self._ask = ask
        self._asked: dict[str, asyncio.Task[tuple[Mapping[str, Any], ...] | None]] = {}
        self.silent = False   # whether one didn't answer in this request

    async def of(self, resource: str) -> tuple[Mapping[str, Any], ...] | None:
        """None: it doesn't answer."""
        if resource not in self._asked:
            self._asked[resource] = asyncio.create_task(self._answer(resource))
        return await asyncio.shield(self._asked[resource])

    async def _answer(self, resource: str) -> tuple[Mapping[str, Any], ...] | None:
        try:
            return tuple(await self._ask(resource))
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.platform-servers] a server didn't say its tools: %s", type(exc).__name__)
            self.silent = True
            return None


@dataclass(frozen=True)
class Door:
    """One server of this deployment, as its catalog entry describes it, with what the server itself says where the entry
    leaves its tools to it."""

    resource: str
    label: str
    tools: Mapping[str, Mapping[str, Any]]
    groups: Mapping[str, Mapping[str, Any]]
    by_server: bool = False
    most: frozenset[str] = frozenset()   # the rights the entry names: no tool of its server gets another. Empty: any
    said: Mapping[str, str] = field(default_factory=dict)   # tool -> the fingerprint of the access its server says for it
    left_out: Mapping[str, tuple[str, ...]] = field(default_factory=dict)   # tool -> its rights that nobody can give
    counts: bool = False                 # its entry names who may give the rights its server says
    silent: bool = False                 # its server doesn't answer, so nothing is known of its tools
    sending: Mapping[str, frozenset[str]] = field(default_factory=dict)   # provider -> the account's rights only sending needs
    title: str = ""                      # what a project's page calls all of it
    publishing: Mapping[str, frozenset[str]] = field(default_factory=dict)   # the same of what makes something public


@dataclass(frozen=True)
class Needed:
    """What one tool needs: its kind, the server's own rights, and at which providers which rights of the account."""

    kind: str
    kind_label: str
    grants: tuple[str, ...]
    accounts: Mapping[str, tuple[str, ...]]
    recipients: tuple[str, ...] = ()   # the arguments that hold mail addresses
    sends: bool = False                # it goes out: only to whom the mailbox's owner allowed
    not_given: tuple[str, ...] = ()    # arguments no agent may use
    our_reader: str = ""               # what our own reader of any other mailbox does for this tool: "search" or "read"
    takes_over: str = ""               # the right from before the services that this tool does the work of (``old_yeses``)
    apps: Mapping[str, tuple[str, ...]] = field(default_factory=dict)   # provider -> the connected apps an account must be of
    publishes: bool = False            # others see it at once, and no argument says who
    shown_files: tuple[str, ...] = ()  # of ``not_given``: taken in a call whose account's owner opens the files first
    place: bool = False                # it only gives a place in the store for a file that one of the others then names
    others_text: bool = False          # its answer can hold what somebody else wrote
    opens: tuple[tuple[str, str], ...] = ()   # arguments that hold an address, and how it begins
    uploads: bool = False              # puts a file in the linked account


def _marked(row: Mapping[str, Any], name: str) -> bool:
    return row.get(name) not in (None, False)   # as the project's rule reads it: a typo only closes


def _texts(value: Any) -> tuple[str, ...]:
    values = value if isinstance(value, (list, tuple, set, frozenset)) else ()
    return tuple(sorted({str(one).strip() for one in values if str(one or "").strip()}))


def doors(connections: Mapping[str, Any]) -> tuple[Door, ...]:
    """The marked entries. One that stands there twice is left out: never guessed."""
    node: Any = connections
    for key in ("delegated_credentials", "oauth", "resources"):
        node = node.get(key) if isinstance(node, Mapping) else None
    found: dict[str, list[Door]] = {}
    for row in node if isinstance(node, (list, tuple)) else ():
        if not isinstance(row, Mapping) or not row.get("resource") or not _marked(row, "project_decides"):
            continue
        by_server = row.get("tools_from_server") is True
        tools, groups = ({}, {}) if by_server else (row.get("tools"), row.get("operation_groups"))
        if not isinstance(tools, Mapping):
            tools = {str(tool.get("name") or ""): tool for tool in tools or () if isinstance(tool, Mapping)}
        resource = str(row["resource"])
        found.setdefault(resource, []).append(Door(
            resource, str(row.get("label") or "").strip() or resource,
            {str(name): tool if isinstance(tool, Mapping) else {} for name, tool in tools.items() if name},
            {str(key): value if isinstance(value, Mapping) else {} for key, value in groups.items()}
            if isinstance(groups, Mapping) else {}, by_server, frozenset(_texts(row.get("grants"))) if by_server else frozenset(),
            counts=by_server and bool(_texts(row.get("delegable_roles"))), title=str(row.get("project_label") or row.get("label") or "").strip() or resource))
    return tuple(rows[0] for _resource, rows in sorted(found.items()) if len(rows) == 1)


def with_its_tools(door: Door, tools: Iterable[Mapping[str, Any]] | None) -> Door:
    """The door of a server that says its tools itself, read as strictly as a Card's page reads them. A tool without an access
    anybody knows, with a right beyond the entry's, or named twice is left out."""
    if not door.by_server:
        return door
    if tools is None:
        return replace(door, silent=True)
    read: dict[str, tuple[Any, str, Mapping[str, Any]]] = {}
    twice: set[str] = set()
    for tool in tools:
        found = read_server_tool(tool)
        if found is None:
            continue
        name, access, digest = found
        if name in read:
            twice.add(name)
        read[name] = (access, digest, tool)
    kept = {name: one for name, one in read.items()
            if name not in twice and (not door.most or set(one[0].grants) <= door.most)}
    sending: dict[str, set[str]] = {}
    reading: dict[str, set[str]] = {}
    for access, _digest, _tool in read.values():   # also of a tool that isn't offered
        for one in (each for need in access.accounts for each in need.alternatives()):
            for rights in ([sending] if access.sends else []) + ([reading] if access.mailbox else []):
                rights.setdefault(one.provider_id, set()).update(one.claims)
    return replace(
        door, publishing=_publishing(read.values()), sending={name: frozenset(rights - reading.get(name, set())) for name, rights in sending.items()},
        groups=said_services(access for access, _digest, _tool in kept.values()),
        said={name: digest for name, (_access, digest, _tool) in kept.items()},
        tools={name: {**access.to_dict(), "group": access.service_id, "label": str(tool.get("title") or name),
                      "our_reader": access.mailbox, "deletes": says_it_deletes(tool), "only_reads": says_it_reads(tool),
                      # a tool that searches or reads a mailbox does what its own right alone allowed before the services
                      "takes_over": access.grants[0] if access.mailbox and len(access.grants) == 1 else ""}
               for name, (access, _digest, tool) in kept.items()})


def _publishing(read: Iterable[tuple[Any, str, Mapping[str, Any]]]) -> dict[str, frozenset[str]]:
    """Provider -> the account's rights with which something becomes public: those of the tools that say so, without what a tool
    that only reads needs too. Where one right does both, all of them count: then only what says it reads goes without the word."""
    says: list[tuple[str, set[str]]] = []
    reading: dict[str, set[str]] = {}
    for access, _digest, tool in read:   # also of a tool that isn't offered
        for one in (each for need in access.accounts for each in need.alternatives()):
            if access.publishes:
                says.append((one.provider_id, set(one.claims)))
            elif says_read_only(tool):
                reading.setdefault(one.provider_id, set()).update(one.claims)
    found: dict[str, set[str]] = {}
    for provider, rights in says:
        found.setdefault(provider, set()).update(rights - reading.get(provider, set()) or rights)
    return {provider: frozenset(rights) for provider, rights in found.items()}


def only_givable(found: Iterable[Door], connections: Mapping[str, Any]) -> tuple[Door, ...]:
    """The doors without the tools whose right nobody can give: a save that names one is refused as a whole, for every kind. By
    the rule the save itself reads (``rights_of_servers``). Settings that declare no right at all judge nothing."""
    found = tuple(found)
    if not any(door.by_server for door in found):
        return found
    settings = oauth_delegated_config_from_connections(connections)
    declared = {one.grant for one in settings.capabilities}
    if not declared:
        return found
    said = [(door.counts, {right for tool in door.tools.values() for right in tool["grants"]}) for door in found if door.by_server]
    written = [(False, {*row.grants, *(right for tool in row.tools for right in tool.grants)})
               for row in settings.resources if not (row.tools_from_server and row.delegable_roles)]
    known = declared | rights_of_servers(declared, (*said, *written))

    def kept(door: Door) -> Door:
        out = {name: tuple(sorted(set(tool["grants"]) - known)) for name, tool in door.tools.items()} if door.by_server else {}
        out = {name: rights for name, rights in out.items() if rights}
        return replace(door, left_out=out, tools={name: tool for name, tool in door.tools.items() if name not in out},
                       said={name: digest for name, digest in door.said.items() if name not in out}) if out else door
    return tuple(map(kept, found))


def live_tools(tools: Iterable[Mapping[str, Any]]) -> tuple[RemoteMCPTool, ...]:
    """The answer in the form in which an outside server's tools are kept, with the same fingerprint of their words."""
    return tuple(RemoteMCPTool.build(
        connector_id=TOOLS_OF, name=tool.get("name"), description=tool.get("description") or "",
        input_schema=tool.get("inputSchema") or {}, output_schema=tool.get("outputSchema"),
        deletes=says_it_deletes(tool), reads=says_it_reads(tool)) for tool in tools)


def _effect(row: Mapping[str, Any]) -> str:
    """By the server's own marks, without asking it again. Whether a tool sends stands at what it needs."""
    return DELETES if _marked(row, "deletes") else READS if _marked(row, "only_reads") else CHANGES


def effect_of(tool: RemoteMCPTool) -> dict[str, bool]:
    """For a page, what the server says a tool does: ``deletes``, and ``reads``: whether it only reads. Without
    ``reads`` nobody knows: the list is from before this was kept."""
    return {**({"deletes": True} if tool.deletes else {}), **({} if tool.reads is None else {"reads": tool.reads})}


def needs_of(door: Door, tool: str) -> Needed | None:
    """What a tool needs, or None when a project can't allow it. Where this is written is known in one place."""
    entry = door.tools.get(tool)
    if isinstance(entry, Mapping) and _marked(entry, "place_for_files"):   # it stands with each kind that takes files (``_kinds``)
        more = any(_marked(entry, name) for name in ("sends", "publishes", "recipients", "not_given", "shown_files", "others_text"))
        return None if more or entry["place_for_files"] is not True else Needed(
            str(entry.get("group") or "").strip(), "", _texts(entry.get("grants")), {}, place=True)
    needs = project_tool_needs(entry)   # the server's own address reads a tool the same way
    if needs is None:
        return None
    grants, accounts = needs
    recipients, not_given, sends = _texts(entry.get("recipients")), _texts(entry.get("not_given")), _marked(entry, "sends")
    if (sends and not recipients) or any(entry.get(name) and not _texts(entry[name]) for name in ("recipients", "not_given")):
        return None   # whom it writes to couldn't be checked
    if accounts and not sends:   # one that doesn't say it sends gets no right that sends, with addresses or without
        accounts = {name: rights for name, rights in accounts.items() if not door.sending.get(name, frozenset()) & set(rights)}
        if not accounts:
            return None
    publishes = _marked(entry, "publishes")
    if accounts and not publishes and not entry.get("only_reads"):   # nor does one that forgot to say it makes something public
        accounts = {name: rights for name, rights in accounts.items() if not door.publishing.get(name, frozenset()) & set(rights)}
        if not accounts:
            return None
    ours = str(entry.get("our_reader") or "")
    if ours:
        if ours not in OUR_READER or PROVIDER in accounts:
            return None
        accounts[PROVIDER] = (CLAIM,)   # the server itself knows nothing of such a mailbox, and is never asked about it
    shown_files = tuple(one for one in _texts(entry.get("shown_files")) if one in not_given)
    if shown_files and _marked(entry, "only_reads"):
        return None
    kind = str(entry.get("group") or "").strip()
    return Needed(kind, str(door.groups.get(kind, {}).get("label") or "").strip() or kind or OTHER, grants, accounts,
                  recipients, sends, not_given, ours, "" if sends or recipients else str(entry.get("takes_over") or "").strip(),
                  project_tool_apps(entry), publishes=publishes, others_text=_marked(entry, "others_text"),
                  shown_files=shown_files, uploads=bool(shown_files and not (sends or publishes or recipients)),
                  opens=tuple(sorted(dict(entry.get("opens") or {}).items())))


def allowed(control: Any, entry: PlatformEntry, tool: str) -> bool:
    """Whether the project's own Card names this tool of this entry. Whatever the project's rule for joining Cards says. Where
    the server says itself what the tool needs, the project's yes counts for the access it was given for and for no other.

    While the server doesn't answer, only the name can be compared. That opens nothing: no tool is shown or called then."""
    if control is None:
        return False
    if entry.silent:
        named = dict(control.resource_operations or {})
        return any(tool in tuple(named.get(resource) or ()) for resource in entry.silent)
    needed = _granted_tool(control, entry, tool)
    return needed is not None and _accepts_access(entry, tool, needed, _accepted_access(control, entry, tool))


def _granted_tool(control: Any, entry: PlatformEntry, tool: str) -> ToolNeeds | None:
    needed = entry.needs.get(tool)
    if needed is None or tool not in tuple(dict(control.resource_operations or {}).get(entry.resource) or ()):
        return None
    grants = dict(control.resource_grants or {}).get(entry.resource) or ()
    return needed if set(needed.grants) <= set(grants) else None


def _accepted_access(control: Any, entry: PlatformEntry, tool: str) -> str | None:
    return dict(getattr(control, "accepted_access", None) or {}).get(entry.resource, {}).get(tool)


def _accepts_access(entry: PlatformEntry, tool: str, needed: ToolNeeds, given: str | None) -> bool:
    return given is None or tool not in entry.said or same_server_access(given, entry.said[tool], needed.shown_files)


def project_approval_outdated(control: Any, entry: PlatformEntry, tool: str) -> bool:
    """The project still grants the tool and its rights, and the recorded tool access needs renewal."""
    if control is None or entry.silent:
        return False
    needed = _granted_tool(control, entry, tool)
    given = _accepted_access(control, entry, tool)
    return (needed is not None and isinstance(given, str) and len(given) == 64
            and not _accepts_access(entry, tool, needed, given))


def allowed_files(control: Any, entry: PlatformEntry, tool: str) -> bool:
    """Whether the project's yes to an allowed tool was given when it already took files."""
    given = _accepted_access(control, entry, tool)
    return tool not in entry.said or (given is not None and yes_to_files(given, entry.said[tool]))


def _letters(needed: Mapping[str, Needed]) -> tuple[str, ...]:
    """The tools that give an agent what others wrote: each that says so (``others_text``), and every one that reads, of a kind
    that searches or reads a mailbox: also one for what lies in a letter, which has no mark."""
    mailbox = _mailbox(needed)
    return tuple(sorted(name for name, one in needed.items() if one.others_text or (mailbox and not one.recipients)))


def _mailbox(needed: Mapping[str, Needed]) -> bool:
    return any(one.our_reader for one in needed.values())


def _drafts(fits: Mapping[str, Needed]) -> str:
    """The tool that drafts what another one sends: the only one with the same addresses that doesn't send. Two or none: ""."""
    to = {frozenset(one.recipients) for one in fits.values() if one.sends}
    found = [name for name, one in fits.items() if one.recipients and not one.sends and {frozenset(one.recipients)} == to]
    return found[0] if len(found) == 1 else ""


def account_of(connector_id: str) -> tuple[str, str]:
    """The provider and the account an entry stands for, from its id alone; ("", "") for any other id."""
    parts = connector_id[len(PREFIX):].split(":") if connector_id.startswith(PREFIX) else []
    return (unquote(parts[1]), unquote(parts[2])) if len(parts) == 3 and all(parts) else ("", "")


def _entry_id(service: str, provider: str, account_id: str) -> str:
    return PREFIX + ":".join((service.rsplit("/", 1)[1], quote(provider, safe=""), quote(account_id, safe="")))


def shown_name(account: Any) -> str:
    """As the person sees it among their services, by the page's own rule (``accountName``): its address, or its name where it has
    none, and its workspace. By another rule here nobody could tell which of their accounts is meant."""
    name = account.email or account.display_name or account.external_subject or account.account_id
    return " · ".join(filter(None, (name, account.workspace)))


def _stays(account: Any) -> str:
    """The same after a new sign-in only where the provider names its accounts by a fixed id (as ``same_account``)."""
    fixed = str(account.external_subject or "").strip()
    if fixed and "@" not in fixed and fixed.casefold() != str(account.email or "").strip().casefold():
        return f"fixed:{account.account_id}"
    return account.incarnation


def without_a_way(connections: Mapping[str, Any], found: Iterable[Door]) -> tuple[str, ...]:
    """The services a person can connect here that no project could be given: for the check before settings go live. ``found``
    are the doors with their tools."""
    node = connections.get("delegated_to_kdcube")
    providers = node.get("providers") if isinstance(node, Mapping) else None
    served = {provider for door in found for tool in door.tools
              if (needed := needs_of(door, tool)) is not None for provider in needed.accounts}
    return tuple(sorted(str(name) for name, one in (providers.items() if isinstance(providers, Mapping) else ())
                        if isinstance(one, Mapping) and one.get("enabled", True) is not False and name not in served))


def _several(door: Door, kind: str) -> bool:
    return door.groups.get(kind, {}).get("several_accounts") is True


class PlatformServers:
    """``accounts(owner)`` answers the person's connected accounts; ``say`` what the servers say of their tools;
    ``address(resource)`` where the server is reached, "" for an entry that is no app's own."""

    def __init__(self, *, connections: Mapping[str, Any], secret: str,
                 accounts: Callable[[str], Awaitable[Iterable[Any]]], address: Callable[[str], str],
                 say: ServersSay, any_mailbox: bool = True) -> None:
        self._connections = connections
        self._doors, self._secret = doors(connections), str(secret or "").strip().encode()
        self._accounts, self._address, self._say = accounts, address, say
        self._providers = _provider_labels(connections)
        self._apps = _apps_claims(connections)
        self._sign_ins = (*_sign_ins(connections), *((PROVIDER,) if any_mailbox else ()))   # in the order of the person's page

    async def doors(self) -> tuple[Door, ...]:
        """Every server with its tools. Only one that says them itself is asked for that."""
        async def filled(door: Door) -> Door:
            if not door.by_server:
                return door
            return with_its_tools(door, await self._say.of(door.resource) if self._address(door.resource) else None)
        return only_givable(await asyncio.gather(*map(filled, self._doors)), self._connections)

    async def _live(self, door: Door) -> tuple[RemoteMCPTool, ...] | None:
        """Its tools as they are now, or None when it doesn't answer."""
        said = await self._say.of(door.resource)
        try:
            return None if said is None else live_tools(said)
        except ValueError as exc:
            LOGGER.warning("[connection-hub.platform-servers] a server's tools can't be read: %s", type(exc).__name__)
            return None

    def _service(self, door: Door, kind: str) -> str:
        """The name a project knows a kind by: the same for every person and account, and of the form of an outside one."""
        if not self._secret:
            return ""
        mark = hmac.new(self._secret, b"connection-hub.platform-service:" + json.dumps([door.resource, kind]).encode(),
                        hashlib.sha256).hexdigest()[:24]
        letters = "".join(chr(ord("a") + int(one, 16)) for one in mark)
        return f"{host_of(self._address(door.resource)) or NO_HOST}/hidden/{letters}"

    async def ticked_kinds(self) -> list[tuple[str, str, dict[str, Needed], Mapping[str, str]]]:
        """Every kind a project can tick, with what its tools need and say now: service, resource, needs, said. Not one whose
        server doesn't answer: nothing is known of it, so nothing is called old."""
        return [(self._service(door, kind), door.resource, needed, door.said)
                for door in await self.doors() if not door.silent for kind, needed in self._kinds(door).items()]

    async def several_kinds(self) -> dict[str, dict[str, str]]:
        """The kinds a project may use several accounts of, as the catalog marks them, each with its tools that only list
        accounts: ``{kind's letters: {tool: its label}}``. A project's agent gets that list from this app, out of the
        project's own records; the server isn't asked."""
        found: dict[str, dict[str, str]] = {}
        for door in await self.doors():
            for kind, needed in self._kinds(door).items():
                service = self._service(door, kind) if _several(door, kind) else ""
                if service:
                    found[service.rsplit("/", 1)[1]] = {
                        name: str(tool.get("label") or "").strip() or name for name, tool in door.tools.items()
                        if tool.get("lists_accounts") is True and str(tool.get("group") or "").strip() == kind and name not in needed}
        return found

    def _beside(self, door: Door, needed: Mapping[str, Needed]) -> dict[str, Any]:
        """What a page needs beside a kind's tools: ``sign_ins``, where a person can connect an account for it, which of its
        tools one of them can't open (``not_here``), which tools the server says delete, and which only read, and for which a
        project's own tick lets their owner pick "always" (``always_with_tick``)."""
        sign_ins = [one for one in self._sign_ins if any(one in tool.accounts for tool in needed.values())]
        missing = {one: names for one in sign_ins if (names := sorted(name for name, tool in needed.items() if one not in tool.accounts))}
        deletes = sorted(name for name in needed if _marked(door.tools[name], "deletes"))
        reads = sorted(name for name in needed if name not in deletes and _marked(door.tools[name], "only_reads"))
        ticked = sorted(name for name, tool in needed.items() if a_tick_lets(tool))
        return {"sign_ins": sign_ins, **({"not_here": missing} if missing else {}), **({"deletes": deletes} if deletes else {}),
                **({"always_with_tick": ticked} if ticked else {}), "reads": reads}

    def _kinds(self, door: Door) -> dict[str, dict[str, Needed]]:
        """Its tools by kind. One that gives a place for a file stands with its own kind when that takes files, for the
        same accounts: a loan of one service gets no right of another."""
        found: dict[str, dict[str, Needed]] = {}
        places: dict[str, dict[str, Needed]] = {}
        for tool in door.tools:
            needed = needs_of(door, tool)
            if needed is not None and needed.place:
                places.setdefault(needed.kind, {})[tool] = needed
            elif needed is not None:
                found.setdefault(needed.kind, {})[tool] = needed
        for name, kind in found.items():
            takers = [one for one in kind.values() if one.shown_files]
            for tool, place in places.get(name, {}).items():   # it brings no right that a tool with files hasn't got: nobody is told of it by name
                for one in [one for one in takers if set(place.grants) <= set(one.grants)][:1]:
                    kind[tool] = replace(one, grants=place.grants or one.grants, recipients=(), sends=False, publishes=False, not_given=(),
                                         shown_files=(), opens=(), uploads=False, place=True)
        return found

    def _entry(self, door: Door, kind: str, needed: Mapping[str, Needed], account: Any, live: Iterable[Any]) -> PlatformEntry | None:
        """None when the account has the rights for none of the kind's tools."""
        fits = {tool: one for tool, one in needed.items()
                if account.provider_id in one.accounts and set(one.accounts[account.provider_id]) <= set(account.claims)
                and (not (apps := one.apps.get(account.provider_id)) or account.connector_app_id in apps)}
        service, url = self._service(door, kind), self._address(door.resource)
        if not fits or not service or not url:
            return None
        channel_tool, channel = self._channel(door, kind, [one for one in fits.values() if one.publishes and post_question.FILLED & set(one.not_given)],
                                              account.provider_id)
        return PlatformEntry(
            connector_id=_entry_id(service, account.provider_id, account.account_id),
            label=shown_name(account), service=service, service_label=next(iter(needed.values())).kind_label,
            provider_id=account.provider_id, account_id=account.account_id, incarnation=_stays(account),
            connected=account.connected, resource=door.resource, url=url,
            tools=tuple(tool for tool in live if tool.name in fits),
            needs={tool: ToolNeeds(grants=one.grants, claims=one.accounts[account.provider_id], recipients=one.recipients,
                                   sends=one.sends, not_given=one.not_given, publishes=one.publishes, shown_files=one.shown_files, place=one.place, opens=one.opens,
                                   uploads=one.uploads, our_reader=one.our_reader if account.provider_id == PROVIDER else "")
                   for tool, one in fits.items()},
            private=tuple(filter(None, (account.email, account.external_subject))),
            several=_several(door, kind), provider_label=self._providers.get(account.provider_id, ""),
            address=account.email, effects={tool: _effect(door.tools[tool]) for tool in fits}, said={tool: door.said[tool] for tool in fits if tool in door.said},
            letters=_letters(needed), mailbox=_mailbox(needed), drafts=_drafts(fits), channel=channel, channel_tool=channel_tool,
            which=self._which(door, kind, fits, account.provider_id),
            readers=tuple(sorted(name for one in self._kinds(door).values() for name in _letters(one))),
            mail=tuple(sorted(name for one in self._kinds(door).values() if _mailbox(one) for name in _letters(one))))

    @staticmethod
    def _channel(door: Door, kind: str, posts: list[Needed], provider: str) -> tuple[str, ToolNeeds | None]:
        """The server's tool that says which channel a post goes to, when it is for this app alone and needs nothing the post
        doesn't need: the person's yes to the post is all there is. It is in no list of tools. Two of them say nothing clear."""
        found = [name for name, said in door.tools.items() if said.get("for_host") is True and str(said.get("group") or "").strip() == kind]
        needs = PlatformServers._for_this_app(door, kind, provider, found[0], posts) if len(found) == 1 else None
        return ("", None) if needs is None else (found[0], needs)

    @staticmethod
    def _which(door: Door, kind: str, fits: Mapping[str, Needed], provider: str) -> ToolNeeds | None:
        """The same for the tool that says which mail an id means. A mailbox that only this app reads is asked by this app."""
        reads = [one for one in fits.values() if not one.recipients and not one.place] if _mailbox(fits) else []
        if provider == PROVIDER:
            return ToolNeeds(grants=reads[0].grants, claims=(CLAIM,), our_reader=OUR_WHICH) if reads else None
        return PlatformServers._for_this_app(door, kind, provider, mail_question.WHICH, reads)

    @staticmethod
    def _for_this_app(door: Door, kind: str, provider: str, tool: str, beside: list[Needed]) -> ToolNeeds | None:
        said = door.tools.get(tool)
        if said is None or not beside or said.get("for_host") is not True or str(said.get("group") or "").strip() != kind:
            return None
        needs = project_tool_needs({name: value for name, value in said.items() if name != "for_host"})
        if needs is None or any(not set(needs[0]) <= set(post.grants) or not set(needs[1].get(provider) or ("*",)) <= set(post.accounts[provider])
                                for post in beside):
            return None
        return ToolNeeds(grants=needs[0], claims=needs[1][provider])

    def _asks_again(self, needed: Mapping[str, Needed], account: Any) -> list[dict[str, Any]]:
        """The kind's tools this account can't be used for until its person signs in once more, each with every permission to ask
        for then: what the account has stays in it, so nobody loses one by it. Not one that this sign-in can't give at all."""
        may = self._apps.get((account.provider_id, account.connector_app_id))
        if may is None:
            return []
        has, found = set(account.claims), []
        for tool, one in sorted(needed.items()):
            wants, apps = set(one.accounts.get(account.provider_id) or ()), one.apps.get(account.provider_id)
            if wants - has and (not may or wants <= may) and (not apps or account.connector_app_id in apps):
                found.append({"tool": tool, "claims": sorted((has & may if may else has) | wants)})
        return found

    async def offered(self, owner: str) -> list[dict[str, Any]]:
        """Every kind of every server for this person's page; one without a fitting account says so and names no id."""
        accounts = [one for one in await self._accounts(owner)] if self._doors else []
        items: list[dict[str, Any]] = []
        known = await self.doors() if self._secret else ()
        for door in known:
            kinds, url = self._kinds(door), self._address(door.resource)
            if not kinds or not url:
                continue
            live = await self._live(door) if accounts else ()
            live, state = (live, "active") if live is not None else ((), "unavailable")
            for kind, needed in kinds.items():
                first = next(iter(needed.values()))
                common = {"service": self._service(door, kind), "service_label": first.kind_label,
                          "credential_mode": "own_access", "resource": door.resource,
                          "kind": f"{door.resource}/{kind}",   # as the project's ticks name it
                          **self._beside(door, needed), **({"several_accounts": True} if _several(door, kind) else {})}
                entries = [entry for account in accounts if (entry := self._entry(door, kind, needed, account, live))]
                again = {(one.provider_id, one.account_id): asks for one in accounts if (asks := self._asks_again(needed, one))}
                items += [{**common, "connector_id": one.connector_id, "label": one.label, "provider_id": one.provider_id,
                           "revision": 1, "state": state, "sign_in_refused": not one.connected,
                           "tools": [{"name": tool.name, "description": tool.description,
                                      "descriptor_digest": tool.descriptor_digest,
                                      **effect_of(tool), **for_page(connector, tool.name)} for tool in one.tools if not one.needs[tool.name].place],
                           **({"asks_again": asks} if (asks := again.get((one.provider_id, one.account_id))) else {}),
                           **({"sends": True} if any(need.sends for need in one.needs.values()) else {})}
                          for one in entries for connector in [PlatformConnector(owner, one)]]
                if not entries:
                    items.append({**common, "connector_id": "", "label": "", "provider_id": next(iter(first.accounts)),
                                  "revision": 0, "state": "no_account", "sign_in_refused": False, "tools": [],
                                  **({"sends": True} if any(need.sends for need in needed.values()) else {})})
        order = {kind: place for door in known for kind, place in _places(door).items()}
        return sorted(items, key=lambda one: (order.get(one["service_label"], 0), one["service_label"].casefold(),
                                              one["label"].casefold(), one["connector_id"]))

    async def kinds(self) -> list[dict[str, Any]]:
        """What an admin allows a project, for the page that asks: each server that answers, with its kinds in its own order and
        the rights of each tool. The same for everybody. Whether a project allows them says its own Card, not this."""
        found = []
        for door in await self.doors():
            if door.left_out:
                LOGGER.warning("[connection-hub.platform-servers] nobody can give the rights of these tools, so they are left out: %s",
                               dict(door.left_out))
            kinds, places = self._kinds(door), _places(door)
            if kinds and self._address(door.resource):
                shown = [{"id": f"{door.resource}/{kind}", "label": next(iter(needed.values())).kind_label,
                          "tools": {name: list(one.grants) for name, one in sorted(needed.items()) if not one.place}, **self._beside(door, needed)} for kind, needed in kinds.items()]
                found.append({"resource": door.resource, "label": door.title,
                              "kinds": sorted(shown, key=lambda one: (places.get(one["label"], 0), one["label"].casefold(), one["id"]))})
        return sorted(found, key=lambda one: (one["label"].casefold(), one["resource"]))

    async def seen_by(self, _person: str, resource: str) -> tuple[Any, ...]:
        """A server's tools in the words it has now: no account of anybody is opened, and they are the same for everybody."""
        door = next((one for one in self._doors if one.resource == resource), None)
        if door is None or not self._address(resource):
            return ()
        live = await self._live(door)
        if live is None:
            raise ServerSilent
        return live

    async def tools_at(self, url: str) -> tuple[Any, ...]:
        """The tools of the server at this address of ours."""
        door = next((one for one in self._doors if url and self._address(one.resource) == url), None)
        live = await self._live(door) if door is not None else ()
        if live is None:
            raise ServerSilent
        return live

    async def successors(self) -> list[Successor]:
        """The kinds that take over a right from before the services, with the tools for it at each provider."""
        found = []
        for door in await self.doors():
            for kind, needed in self._kinds(door).items():
                service = self._service(door, kind)
                for right in sorted({one.takes_over for one in needed.values()} - {""}) if service else ():
                    tools: dict[str, set[str]] = {}
                    for name, one in needed.items():
                        for provider in one.accounts if one.takes_over == right else ():
                            tools.setdefault(provider, set()).add(name)
                    found.append(Successor(right, service, {provider: frozenset(names) for provider, names in tools.items()},
                                           partial(_entry_id, service)))
        return found

    async def one(self, owner: str, connector_id: str,
                  tools: Callable[[str], Awaitable[Iterable[Any]]] | None = None) -> PlatformEntry | None:
        """One entry, or None: no such account of this person now, or no server has the kind any longer. ``tools(url)`` answers
        its tools in place of the server. While a server that says its kinds itself doesn't answer, the entry says so."""
        provider, account_id = account_of(connector_id)
        if not provider:
            return None
        account = next((one for one in await self._accounts(owner)
                        if one.provider_id == provider and one.account_id == account_id), None)
        if account is None:
            return None
        known = await self.doors()
        for door in known:
            for kind, needed in self._kinds(door).items():
                entry = self._entry(door, kind, needed, account, ())
                if entry is not None and entry.connector_id == connector_id:
                    live = tuple(await tools(entry.url)) if tools is not None else await self.tools_at(entry.url)
                    return replace(entry, tools=tuple(tool for tool in live if tool.name in entry.needs))
        silent = tuple(door for door in known if door.silent and self._address(door.resource))
        if not silent or not self._secret:
            return None
        first = silent[0]
        letters = connector_id[len(PREFIX):].split(":", 1)[0]
        return PlatformEntry(
            connector_id=connector_id, label=shown_name(account),
            service=f"{host_of(self._address(first.resource)) or NO_HOST}/hidden/{letters}",
            provider_id=account.provider_id, account_id=account.account_id, incarnation=_stays(account),
            connected=account.connected, resource=first.resource, url=self._address(first.resource), tools=(),
            private=tuple(filter(None, (account.email, account.external_subject))),
            provider_label=self._providers.get(account.provider_id, ""), address=account.email,
            silent=tuple(door.resource for door in silent))


async def shown_or_none(owner: str, build: Callable[[], Awaitable[PlatformServers]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
    """The entries that stand beside the person's own outside servers, and the kinds a project can allow. ([], None) when it
    can't be said, so the person's own are always shown."""
    try:
        servers = await build()
        return await servers.offered(owner), await servers.kinds()
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("[connection-hub.platform-servers] the list is not available: %s", type(exc).__name__)
        return [], None


def _provider_labels(connections: Mapping[str, Any]) -> dict[str, str]:
    """What the providers are called; the mailbox this app reads itself stands in no settings."""
    node = connections.get("delegated_to_kdcube")
    providers = node.get("providers") if isinstance(node, Mapping) else None
    named = {str(name): str(one.get("label") or "").strip() for name, one in (providers.items() if isinstance(providers, Mapping) else ())
             if isinstance(one, Mapping)}
    return {PROVIDER: catalog_provider(enabled=True).label, **{name: label for name, label in named.items() if label}}


def _sign_ins(connections: Mapping[str, Any]) -> tuple[str, ...]:
    """The providers a person can connect here, in the order of their page."""
    node = connections.get("delegated_to_kdcube")
    providers = node.get("providers") if isinstance(node, Mapping) else None
    return tuple(str(name) for name, one in (providers.items() if isinstance(providers, Mapping) else ())
                 if str(name) != PROVIDER and isinstance(one, Mapping) and one.get("enabled", True) is not False)


def _apps_claims(connections: Mapping[str, Any]) -> dict[tuple[str, str], frozenset[str]]:
    """What a sign-in through each application may ask for; empty where its settings name no limit."""
    node = connections.get("delegated_to_kdcube")
    providers = node.get("providers") if isinstance(node, Mapping) else None
    found = {}
    for provider, one in (providers.items() if isinstance(providers, Mapping) else ()):
        apps = one.get("connector_apps") if isinstance(one, Mapping) and one.get("enabled", True) is not False else None
        for name, app in (apps.items() if isinstance(apps, Mapping) else ()):
            if isinstance(app, Mapping) and app.get("enabled", True) is not False:
                found[str(provider), str(name)] = frozenset(as_str_list(app.get("allowed_claims") or app.get("claims")))
    return found


def _places(door: Door) -> dict[str, float]:
    """Where each heading stands, by the entry's own order."""
    found = {}
    for key, group in door.groups.items():
        order = group.get("order")
        found[str(group.get("label") or key)] = (order if isinstance(order, (int, float)) and not isinstance(order, bool)
                                                 else float("inf"))
    return found


__all__ = ["Door", "Needed", "PlatformServers", "ServersSay", "account_of", "allowed", "doors", "live_tools",
           "needs_of", "only_givable", "shown_or_none", "shown_name", "with_its_tools", "without_a_way"]
