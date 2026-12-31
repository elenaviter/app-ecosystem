# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One call to an outside MCP server a project may use: decided anew each time, and written down before it is made.

What holds for an account of the project holds here (``project_account_use``): the agent's Card belongs to the project,
its owner has not switched the project's accounts off, and the application says the lender is an owner or admin in the
same term as at their yes. Beside that the project's own switch for outside MCP servers is on, the record names exactly
this tool in exactly this version, and the server is one that may be lent (``ServerRule``).

A record for the lender's own agents opens for no other agent: to them it isn't there. For it any member of the project
may be the lender. For both kinds the application also says whether the project uses this server in this way now.

The server is called with the lender's sign-in. An answer that holds that sign-in is not passed on.

A server of this platform goes the same way (``platform_loans``). Instead of the switch for outside servers the project's Card
allows each of its tools, and it is called with the loan's own Card, which ends with the record.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from itertools import takewhile
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from connection_hub.delegated_credentials.card_succession import asserted_session
from connection_hub.delegated_credentials.controls.effective import control_has_union
from connection_hub.delegated_credentials.controls.external_mcp_switch import EXTERNAL_MCP_FAMILY_PROPERTY, FAMILY_ON
from connection_hub.delegated_gateway.models import canonical_digest
from connection_hub.delegated_gateway.service import DEFAULT_MAX_ARGUMENT_BYTES
from connection_hub.remote_mcp import AUTH_OAUTH, RemoteMCPOAuthCredential
from connection_hub.remote_mcp.address import NO_HOST, holds_a_key, host_of, looks_like_a_key, path_part_is_a_key
from connection_hub.remote_mcp.models import AUTH_HEADER, AUTH_NONE, CONNECTOR_ACTIVE, OAUTH_CLIENT_SOURCE_DCR, OAUTH_CLIENT_SOURCE_PROVISIONED

from . import application_rights, call_fields, call_permit, mail_question, post_question, server_traffic, upload_act
from .an_hour import ADDED_AT_THE_START
from .file_scan import Scanner
from .files_beside import FilesBeside, FilesNeeded, checked as checked_beside
from .staged_files import GONE, StagedFiles, kept as kept_files, named_in, of_row, place_reply, without_places
from .upload_act_store import PostgresUploadActs
from .platform_loans import (
    ACCOUNT, files_as_agreed, is_platform, LenderMayNot, place_digest, PlatformConnector, PlatformLoans, refused_in,
)
from .project_account_loan import END_ROLE
from .each_time import READS, effect_of_call, goes_by_a_tick, kept_from_shared, most_of, must_ask, needs_a_list, with_tick
from .lent_apps import ENDED as APP_ENDED
from .project_account_use import LETTER, TEXT, LenderRole, ProjectAccountDoor, ProjectAccountRefused, _answer, names_of
from .outside_limits import BUSY, LIST_WAITS, Place, ServiceBusy
from .project_server_lists import NotOffered
from .project_server_loan import incarnation_of
from .said_yeses import agreed, yes_digest
from .shown_whole import shown_whole
from .waiting_calls import FAILED, SENT, UNKNOWN, FileCallExpired, Kept, WaitsForOwner, checked_ids, checksum, for_agent, is_id, upload_of

LOGGER = logging.getLogger("kdcube.connection_hub.project_server_use")

CHOICE_SECONDS = 3.0   # for the application's answer whether a server is used, while a list is made
LIST_SECONDS = 6.0
RIGHT = "outside_server_tool"   # the name of the right in the trace
UNASKED = "outside_server_tool_unasked"   # the same for a message that went without a question, so that its owner sees which did


@dataclass
class _CallPlace:
    door: ProjectServerDoor
    scope: tuple[str, str, str] | None = None
    place: Place | None = None


_CALL_PLACE = ContextVar[_CallPlace | None]("project_server_call_place", default=None)
_RELEASING_PLACES: set[asyncio.Task[None]] = set()


_CALLED_A_KEY = re.compile(r"key|token|secret|auth|sig|pass|pwd|credential|session|code", re.I)


def _may_be_called_elsewhere(connector: Any) -> bool:
    """Whether a machine that said none of the words for other kinds may call this service (``call_permit``): a sign-in, and no key
    in the address, which has no end. Every other kind: ``_may_be_a_machines``."""
    return _may_be_a_machines(connector) and connector.credential_mode == AUTH_OAUTH and not _secret_address(connector)


def _may_be_a_machines(connector: Any) -> bool:
    """Every service a person added, whatever its sign-in: a machine that said ``every_connector_v1`` can call it."""
    return not isinstance(connector, PlatformConnector) and connector.transport == "streamable-http"


def _secret_address(connector: Any) -> bool:
    return bool(connector.endpoint_ref or holds_a_key(connector.endpoint) or _parts_that_are_keys(connector.endpoint))


def _parts_that_are_keys(address: str) -> list[str]:
    """What of an address may be in no answer: parts of the path and of the host that look like a key, what stands before
    ``@``, and behind ``?`` or ``#`` what looks like a key or is called one. A date or a list of features there is a
    setting, and many an answer holds it. Short ones are left out for the same reason."""
    try:
        parts = urlsplit(address)
    except ValueError:
        return []
    behind = [value for pair in f"{parts.query}&{parts.fragment}".split("&") for name, is_named, value in [pair.partition("=")]
              for value in [value if is_named else name]
              if path_part_is_a_key(unquote(value)) or (is_named and _CALLED_A_KEY.search(unquote(name)))]
    before = parts.netloc.rpartition("@")[0].split(":")
    whole = [one for one in parts.path.split("/") if path_part_is_a_key(unquote(one))]
    whole += [one for one in (parts.hostname or "").split(".") if looks_like_a_key(one)]
    return [one for raw in (*whole, *behind, *before) for one in {raw, unquote(raw)} if len(one) >= 8]


def same_service(address: str) -> str:
    """Equal for two addresses of one service. **Only to compare with, in this server**: ``ServiceNames`` makes what others get.

    An ordinary address stands for itself. Of any other the host counts, and its path up to a part that surely is a key:
    another person's address there, with a key of theirs, is the same service, and so are two that differ only behind the
    key. Without such a part the whole path counts, so that two services of one host stay two.
    """
    return _named(address, lambda without: hashlib.sha256(without).hexdigest())


class ServiceNames:
    """The name under which a project and its people know a service.

    An ordinary address is that name itself. Of any other they get the host, and in place of the rest a mark made with this
    server's secret: nobody can try out a guessed address against it. It counts on this server only; with another secret
    such a service has to be added again.
    """

    def __init__(self, secret: str) -> None:
        self._secret = str(secret or "").strip().encode()

    def of(self, connector: Any) -> str:
        """``""`` while its address can't be read: the host alone would be the name of another service."""
        return "" if connector.address_missing else self.at(connector.endpoint)

    def at(self, address: str) -> str:
        if address and holds_a_key(address) and not self._secret:
            return ""
        return _named(address, lambda without: hmac.new(self._secret, b"connection-hub.service-address:" + without,
                                                        hashlib.sha256).hexdigest())


def _named(address: str, digest: Callable[[bytes], str]) -> str:
    if not address or not holds_a_key(address):
        return address
    try:
        parts = urlsplit(address)
        host, port = (parts.hostname or "").lower(), parts.port or 443
    except ValueError:
        return ""
    path = [unquote(one) for one in parts.path.rstrip("/").split("/")]
    before = list(takewhile(lambda one: not path_part_is_a_key(one), path))
    without = json.dumps(["*" if looks_like_a_key(one) else one for one in host.split(".")]
                         + ([] if port == 443 else [f":{port}"]) + ["/", *before])
    mark = "".join(chr(ord("a") + int(one, 16)) for one in digest(without.encode())[:24])   # letters only: digits in between would look like a key
    return f"{host_of(address) or NO_HOST}/hidden/{mark}"


def address_for_others(address: str) -> str:
    """What anybody but its owner may read of a server's address: only the host when the rest could hold a key."""
    return host_of(address) if address and holds_a_key(address) else address


@dataclass(frozen=True)
class ServerRule:
    """Which servers may be lent: over ``https``, and none of our own.

    ``own_hosts`` are the names this deployment answers at. The sign-in such a server gave out is the lender's own access
    here, and no project may have that. An empty list lends nothing: a setting that was forgotten opens no door.
    That the address is a public one is checked by the connection itself, each time.
    """

    own_hosts: frozenset[str] = frozenset()

    def check(self, connector: Any, credential: Any) -> None:
        if not self.own_hosts:
            raise ProjectAccountRefused("project_servers_not_set_up")
        for address in (connector.endpoint, *_sign_in_addresses(credential)):
            self._address(address)
        _no_client_secret_of_unknown_origin(credential)

    def _address(self, address: str) -> None:
        try:
            parts = urlsplit(address)
            host = (parts.hostname or "").lower().rstrip(".")
        except ValueError:
            host, parts = "", None
        if parts is None or parts.scheme.lower() != "https" or not host:
            raise ProjectAccountRefused("project_server_needs_https")
        if any(host == own or host.endswith(f".{own}") for own in self.own_hosts):
            raise ProjectAccountRefused("project_server_is_our_own")


def _oauth(credential: Any) -> RemoteMCPOAuthCredential | None:
    return RemoteMCPOAuthCredential.from_json(credential.value) if credential.mode == AUTH_OAUTH else None


def _no_client_secret_of_unknown_origin(credential: Any) -> None:
    """A project uses an account's access and never its secret. One a person typed in goes to the token address of that sign-in
    and nowhere else. (Since 25 December 2026 they are shown its host first; such accounts exist since 2 September.) A sign-in
    that doesn't say where its secret came from stays its person's alone."""
    signed_in = _oauth(credential)
    if signed_in is not None and signed_in.client_secret and signed_in.client_source not in (
            OAUTH_CLIENT_SOURCE_DCR, OAUTH_CLIENT_SOURCE_PROVISIONED):
        raise ProjectAccountRefused("project_server_own_client_secret")


def _sign_in_addresses(credential: Any) -> list[str]:
    signed_in = _oauth(credential)
    if signed_in is None:
        return []
    return [address for address in (signed_in.authorization_server, signed_in.token_endpoint, signed_in.revocation_endpoint,
                                    signed_in.resource) if address]


def _basic_sign_in_parts(encoded: str) -> Iterable[str]:
    token = encoded.strip().replace("\r", "").replace("\n", "")
    try:
        raw = base64.b64decode(token + "=" * (-len(token) % 4), validate=True)
    except ValueError:
        return
    try:
        pair = raw.decode("utf-8")
    except UnicodeDecodeError:
        pair = raw.decode("latin-1")
    username, colon, password = pair.partition(":")
    if not colon:
        return
    dummy = password.strip().lower()
    placeholder = len(dummy) < 8 or dummy in {"api_token", "x-oauth-basic"}
    username_is_key = len(username) >= 16 and "@" not in username and any(char.isdecimal() for char in username)
    for part in (pair, username if placeholder and username_is_key else password):
        if len(part.strip().encode()) >= 8:
            yield part.strip()


def sign_in_in(value: Any, credentials: Iterable[Any], address: str = "") -> bool:
    """Whether an answer holds one of these sign-ins or a key out of the address, as it is or in one of the usual codings.

    Whoever takes it apart first gets it through: this stops a server that echoes what it was sent, not a hostile one,
    which has the sign-in anyway.
    """
    needles: set[str] = set()

    def hide(secret: str) -> None:
        raw = secret.encode()
        needles.update((secret, quote(secret, safe=""), json.dumps(secret)[1:-1], base64.b64encode(raw).decode().rstrip("="),
                        base64.urlsafe_b64encode(raw).decode().rstrip("=")))
    for one in _parts_that_are_keys(address):
        hide(one)
    for credential in credentials:
        if credential.mode == AUTH_NONE:
            continue
        signed_in = _oauth(credential)
        held = (signed_in.access_token, signed_in.refresh_token, signed_in.client_secret) if signed_in else (credential.value,)
        for secret in filter(None, (str(one).strip() for one in held)):
            kind, _, token = secret.partition(" ")
            scheme = kind.lower()
            hide(token if token and scheme in {"bearer", "basic"} else secret)
            if scheme == "basic" and credential.mode == AUTH_HEADER and credential.header.lower() == "authorization":
                for part in _basic_sign_in_parts(token):
                    hide(part)
    if not needles:
        return False
    return any(needle in read for text in _texts(value) for read in _as_read(text) for needle in needles)


_IN_JSON = re.compile(r'\\(?:u([0-9a-fA-F]{4})|(["\\/]))')
_JSON_IN_JSON = 4   # a text in JSON may be JSON itself


def _as_read(text: str) -> Iterable[str]:
    """The text, and what a reader of JSON makes of it: there ``\\/`` and ``\\u002f`` are a slash like any other."""
    yield text
    for _ in range(_JSON_IN_JSON):
        read = _IN_JSON.sub(lambda sign: chr(int(sign[1], 16)) if sign[1] else sign[2], text)
        if read == text:
            return
        yield (text := read)


def _texts(value: Any) -> Iterable[str]:
    todo = [value]
    while todo:
        one = todo.pop()
        if isinstance(one, str):
            yield one
        elif isinstance(one, Mapping):
            todo.extend(one.keys())
            todo.extend(one.values())
        elif isinstance(one, (list, tuple)):
            todo.extend(one)
        elif hasattr(one, "model_dump"):
            todo.append(one.model_dump(mode="json"))


class ProjectServerDoor(ProjectAccountDoor):
    """Decides one call to a server. ``servers`` is the Hub's own connector service, asked for the lender's server."""

    # The one place that says what a person's yes to a single call covers. True: it may go out after the agent read a letter, and
    # to an address the mailbox's owner hasn't listed; both stand in the window. False: after a letter only a draft is made, and
    # another address is refused, as without a question.
    a_yes_is_enough = True
    needs_newer_program = "project_needs_newer_pb"   # its one place: the calling program keeps no waiting call

    def __init__(self, *, loans: Any, trace: Any, composition: Callable[[str, str], Awaitable[Any]],
                 lender_role: Callable[[str, str, str], Awaitable[LenderRole]],
                 chosen: Callable[[Any], Awaitable[bool | None]], asks_each_time: Callable[[Any], Awaitable[bool]],
                 servers: Any, rule: ServerRule, counts_for: Callable[[str], bool], secret: Callable[[], Awaitable[str]],
                 service_name: Callable[[str, str], Awaitable[str]] | None = None, lists: Any = None,
                 platform: PlatformLoans | None = None, old: Any = None,
                 uses: Callable[[str, str, list[dict[str, Any]]], Awaitable[list[LenderRole]]] | None = None,
                 scan: Callable[[list[bytes]], Awaitable[None]] = Scanner(), staged: StagedFiles | None = None,
                 upload_slots: PostgresUploadActs | None = None, beside: FilesBeside | None = None,
                 waiting: Any = None, told: Callable[[Mapping[str, Any]], Awaitable[None]] | None = None,
                 places: Callable[..., Awaitable[Any]] | None = None, all_calls_from_here: bool = False,
                 shared_connectors_on_machines: bool = False, refuse_without_machine: bool = False,
                 rights_store: application_rights.PostgresApplicationRights | None = None,
                 rights_application: str = "", rights_publisher: Any = None,
                 issuance: application_rights.IssuanceSettings | None = None,
                 count_reported: Callable[..., Awaitable[int]] | None = None,
                 receipts: server_traffic.Receipts | None = None) -> None:
        async def no_account(*_: Any) -> None:
            return None

        async def asks(found: Any, _right: str) -> bool:
            return await asks_each_time(found)
        super().__init__(loans=loans, trace=trace, composition=composition, lender_role=lender_role, account=no_account,
                         claim_of=lambda *_: "", chosen=chosen, asks_each_time=asks, counts_for=counts_for,
                         offered=frozenset())
        self._servers, self._rule, self._service_name, self._secret = servers, rule, service_name, secret
        self._lists = lists   # ``KeptLists``; None: every reader asks the server
        self._platform = platform   # None: this platform's own servers aren't lent here
        self._called_here: dict[str, str] = {}   # by record, for this request
        self._roles: dict[str, LenderRole] = {}   # the same: what the application said when the list was made
        self._caller = ""
        self._list_caller = ("", "")
        self._from_here = all_calls_from_here   # a setting: no machine is offered a call, and none gets a permit
        self._shared_connectors_on_machines = shared_connectors_on_machines
        self._refuse_without_machine = refuse_without_machine   # else this server makes a call that no machine can make
        self._rights, self._rights_application, self._rights_publisher = rights_store, rights_application, rights_publisher
        self._issuance = issuance
        self._count_reported = count_reported
        self._receipts = receipts   # None: no call can run through this server by its owner's choice
        self._not_there: dict[str, str] = {}   # by record, for this request: why its access isn't the machine's
        self._server_only: set[str] = set()   # by record, for this request: its owner chose that
        self._ends_here: set[str] = set()   # the same: accounts whose calls the agent's own machine makes, or asks to make
        self._uses = uses   # the same as ``lender_role`` for many services of a project at once; None: each is asked for alone
        self._waiting, self._told = waiting, told   # ``PostgresWaitingCalls``, and who hears of a change; None: what has to ask is refused
        self._places = places   # ``OutsideLimits.place``: how many calls to outside services run at once; None: no limit
        self._staged = staged or StagedFiles()   # the files that lie in the store while a call only names them
        self._upload_slots = upload_slots
        self._beside = beside   # None: nobody can be shown a file that is only named beside a call
        self._scan = scan   # raises unless a virus scanner called all of them clean; as it stands no file goes
        self._together: asyncio.Task[dict[str, LenderRole]] | None = None
        self._old = old   # ``OldYeses``: what a person allowed before the services goes over before their agent's list is made

    async def open_servers(self, *, access_id: str, client_id: str, project_ref: str) -> list[dict[str, Any]]:
        """The records an agent of this project may find in its list. It opens none of them: ``not_used`` says of each whether
        it is shown, ``call`` decides."""
        found, loans = await self._open_records(access_id, client_id, project_ref)
        if not loans:
            return []
        self._caller = str(found.caller_card.grantor_subject or "")
        self._list_caller = (access_id, client_id)
        open_ones, refusal = [], None
        for loan in loans:
            if is_platform(loan["connector_id"]):
                if shown := await self._platform_tools(found, loan):
                    open_ones.append({**loan, **shown})
            elif refusal is None:
                try:
                    if not any(not is_platform(one["connector_id"]) for one in open_ones):   # one answer for all of them
                        await self._project_lets_servers(found)
                    open_ones.append(loan)
                except ProjectAccountRefused as exc:
                    refusal = exc
        if refusal is not None and (refusal.retryable or not open_ones):
            raise refusal
        return open_ones

    async def _open_records(self, access_id: str, client_id: str, project_ref: str, *,
                            for_call_refusal: bool = False) -> tuple[Any, list[dict[str, Any]]]:
        if not self._counts_for(project_ref):
            return None, []
        if not for_call_refusal and self._old is not None and await self._old.waiting(project_ref):
            found, own_project = await self._agent(access_id, client_id)
            if own_project == project_ref:
                await self._old.of_person(project_ref=project_ref, person=str(found.caller_card.grantor_subject or ""))
        loans = await _answer(self._loans.open_in_project(project_ref), "project_server_unavailable")
        if not any(loan["tools"] for loan in loans):
            return None, []   # most projects have none: nothing more is read for them
        found, own_project = await self._agent(access_id, client_id)
        if own_project != project_ref:
            return None, []
        loans = [loan for loan in loans if loan["tools"] and _for_this_agent(loan, found)]
        if not loans:
            return None, []
        await self._owner_left_it_on(found.caller_card)
        return found, loans

    async def upload_renewal(self, *, access_id: str, client_id: str, project_ref: str,
                             select: Callable[[list[dict[str, Any]]], Awaitable[tuple[Mapping[str, Any], str] | None]]) -> str:
        """Explain a refused tool from this agent's open records without calling a service or making a Card."""
        found, loans = await self._open_records(access_id, client_id, project_ref, for_call_refusal=True)
        picked = await select([loan for loan in loans if is_platform(loan["connector_id"])])
        if picked is None:
            return ""
        loan, tool = picked
        connector = await self._connector(loan)
        if (connector.state != CONNECTOR_ACTIVE or connector.address_missing
                or incarnation_of(connector) != loan["incarnation"]
                or (not loan["own_agents"] and kept_from_shared(connector, tool))
                or await self._platform.asks_each_time(found, connector)):
            return ""
        # Discovery imports this service for help with older approvals.
        from .platform_servers import project_approval_outdated

        entry = connector.entry
        need = entry.needs.get(tool)
        if need is None or not need.uploads or entry.silent:
            return ""
        admin = project_approval_outdated(found.control_card, entry, tool)
        if not admin and tool not in self._platform.allowed_of(found.control_card, connector, [tool]):
            return ""
        owner = not agreed(loan, entry, tool) or any(
            one.name == tool and one.descriptor_digest != loan["tools"][tool] for one in connector.tools)
        if not (admin or owner):
            return ""
        role = await self._lender_role(project_ref, loan["lender_subject"], str(found.caller_card.grantor_subject or ""),
                                       service=await self._name(connector), own_agents=loan["own_agents"])
        if not (role.admin and role.chosen and role.term == loan["lender_term"] and not role.paused_until):
            return ""
        approvers = " and ".join(name for needed, name in ((admin, "the project admin"), (owner, "the account owner")) if needed)
        return f"This upload tool has changed. Ask {approvers} to renew approval. Read the tool list again before retrying."

    async def _platform_tools(self, found: Any, loan: Mapping[str, Any]) -> dict[str, Any]:
        """The tools of such a record that the project's Card allows now, and what the account is called. Its address and its
        name there only where one of these tools reads it: such an agent finds them in every letter anyway. A record that can't
        be read is left out of the list."""
        try:
            connector = await self._connector(loan)
            if await self._platform.asks_each_time(found, connector):
                return {}
            allowed = {name for name in self._platform.allowed_of(found.control_card, connector, loan["tools"])
                       if loan["own_agents"] or not kept_from_shared(connector, name)}
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-server-use] a server of this platform isn't listed: %s", type(exc).__name__)
            return {}
        entry, tools = connector.entry, {name: digest for name, digest in loan["tools"].items() if name in allowed}
        if not tools:
            return {}
        reads = any(name in entry.needs and not entry.needs[name].recipients for name in tools)
        tools |= self._platform.places(found.control_card, connector, loan, tools)
        return {"tools": tools, **self._platform.files_too(found.control_card, connector), "account_kind": entry.provider_label,
                "account_names": tuple(dict.fromkeys(filter(None, (entry.label, entry.address)))) if reads else ()}

    async def _connector(self, loan: Mapping[str, Any]) -> Any:
        """The server as it is written down here. It isn't asked for anything."""
        if not is_platform(loan["connector_id"]):
            return await self._servers.get(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"])
        if self._platform is None:
            raise ProjectAccountRefused("project_servers_off")
        return await self._platform.named(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"])

    def ask_together(self, loans: Iterable[Mapping[str, Any]]) -> None:
        """For a list: ``not_used`` of these is one question to the application, asked once in a request."""
        loans = list(loans)
        if self._uses is not None and self._together is None and len(loans) > 1:
            self._together = asyncio.create_task(self._uses_of(loans))

    async def _uses_of(self, loans: list[Mapping[str, Any]]) -> dict[str, LenderRole]:
        """By record. One whose name can't be read isn't in it, and none is where the application doesn't know this question:
        those are asked for alone. One that is too late is so for all."""
        async def asked(loan: Mapping[str, Any]) -> dict[str, Any] | None:
            try:
                connector = await self._connector(loan)
                return None if connector.address_missing else {
                    "subject": loan["lender_subject"], "service": await self._name(connector), "own_agents": loan["own_agents"]}
            except Exception:  # noqa: BLE001 - ``not_used`` says it for this one
                return None
        try:
            known = [(loan, one) for loan, one in zip(loans, await asyncio.gather(*map(asked, loans)), strict=True) if one]
            if len(known) < 2:
                return {}
            # two agents' records of one service are one question
            questions = list({tuple(one.values()): one for _loan, one in known}.values())
            async with asyncio.timeout(CHOICE_SECONDS):
                roles = await self._uses(known[0][0]["project_ref"], self._caller, questions)
        except TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-server-use] services are asked for one by one: %s", type(exc).__name__)
            return {}
        said = {tuple(one.values()): role for one, role in zip(questions, roles, strict=True)}
        return {loan["loan_id"]: said[tuple(one.values())] for loan, one in known}

    async def not_used(self, loan: Mapping[str, Any], *, fresh: bool = False) -> str:
        """Why the project doesn't use this one in this way now, or "". Asked after ``open_servers``, before its server is.

        It isn't shown then, so an agent told of a change finds it gone, and a call says why. Where that can't be learned in
        time it is shown: ``call`` asks again.
        """
        caller = self._caller
        try:
            async with asyncio.timeout(CHOICE_SECONDS):
                role = None
                if self._together is not None and not fresh:
                    role = (await asyncio.shield(self._together)).get(loan["loan_id"])
                if role is None:
                    connector = await self._connector(loan)
                    if connector.address_missing:   # whether the project uses it can't be asked without its name
                        return ""
                    role = await self._lender_role(loan["project_ref"], loan["lender_subject"], caller,
                                                   service=await self._name(connector), own_agents=loan["own_agents"])
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-server-use] whether a server is used isn't known: %s", type(exc).__name__)
            return "lender_must_allow_again" if loan.get("over_at") else ""
        self._called_here[loan["loan_id"]], self._roles[loan["loan_id"]] = role.service_name, role
        (self._server_only.add if role.server_only else self._server_only.discard)(loan["loan_id"])
        if not role.admin or not role.term:   # ``call`` ends the record of somebody who left their role
            return ""
        if not role.chosen:
            return "project_does_not_allow_this"
        return "" if role.term == loan["lender_term"] else "lender_must_allow_again"

    async def closed_here(self, loan: Mapping[str, Any]) -> frozenset[str]:
        """Which tools of this record the project's table leaves out, for the agent's list; ``call`` asks anew. After ``not_used``:
        where that wasn't answered, none is left out."""
        role = self._roles.get(loan["loan_id"])
        most = None if role is None else most_of(await self._connector(loan), role.allowed_tools, role.without_asking)
        return frozenset() if most is None else frozenset(loan["tools"]) - set(most)

    async def write_refused(self, loan: Mapping[str, Any], *, access_id: str, client_id: str, tool: str, reason: str) -> None:
        """A call of one that isn't used stands in the project's record too, though its server was never asked."""
        await _answer(self._trace.write(loan=loan, access_id=access_id, client_id=client_id, right=RIGHT, operation=tool,
                                        refused=reason), "project_account_trace_unavailable")

    async def server(self, loan: Mapping[str, Any]) -> Any:
        """The lender's server as it was chosen, or a refusal. It isn't called; one of this platform's own is asked what it
        offers now.

        One that isn't found ends nothing: a store that is away for a moment says the same. When its owner removes a
        server, its loans end before it does.
        """
        try:
            if self._platform is not None and is_platform(loan["connector_id"]):
                try:
                    connector = await self._platform.of(loan)
                finally:   # also when the server said nothing: a Card may have been made
                    await self._card_ends_with(loan)
            else:
                connector = await self._connector(loan)
        except LenderMayNot:
            await self._end(loan, END_ROLE)
            raise
        except ProjectAccountRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - its kind only
            raise _away(exc) from None
        if connector.address_missing:   # nobody has to allow anything anew: it comes back by itself
            raise ProjectAccountRefused("project_server_unavailable", retryable=True)
        if incarnation_of(connector) != loan["incarnation"]:
            raise ProjectAccountRefused("lender_must_allow_again")   # the record stays for its owner's new yes
        if isinstance(connector, PlatformConnector):   # by what it is, never by what a record or a server says of itself
            if connector.state != CONNECTOR_ACTIVE:
                raise ProjectAccountRefused("lender_must_sign_in_again")
            return connector
        if connector.state != CONNECTOR_ACTIVE:
            raise ProjectAccountRefused("project_server_switched_off")
        credential = await self._credential(loan)
        self._rule.check(connector, credential)
        if not self._from_here and self._goes_to_the_machine_of(self._caller, loan) and _may_be_a_machines(connector):
            self._ends_here.add(loan["loan_id"])   # whatever its sign-in: the machine says the words for its kind
        elif self._refuse_without_machine and not self._from_here and self._caller:
            self._ends_here.add(loan["loan_id"])   # it asks for a permit, and hears why there is none
        return connector

    def _goes_to_the_machine_of(self, person: str, loan: Mapping[str, Any]) -> bool:
        """Whether this account's access may go to a machine of ``person``: its owner's always, a teammate's while the setting for
        shared connectors is on and the account is lent to the project, not to its owner's own agents."""
        return bool(person) and (person == loan["lender_subject"]
                                 or self._shared_connectors_on_machines and not loan["own_agents"])

    def machine_calls(self, loan_id: str) -> bool:
        return loan_id in self._ends_here and loan_id not in self._server_only

    async def address(self, loan: Mapping[str, Any]) -> str:
        """The server's address, also when its sign-in is over: enough to say which service needs one."""
        try:
            connector = await self._connector(loan)
        except ProjectAccountRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - its kind only
            raise _away(exc) from None
        return connector.endpoint

    @asynccontextmanager
    async def hold_call_place(self, outstanding: Callable[[], Iterable[asyncio.Task[Any]]]) -> AsyncIterator[None]:
        """Take one place lazily for the descriptor check and the tool call."""
        state = _CallPlace(self)
        token = _CALL_PLACE.set(state)
        try:
            yield
        finally:
            _CALL_PLACE.reset(token)
            pending = tuple(outstanding())
            if pending:
                # The gateway lets a dispatched call complete after its requester goes away.
                async def after_dispatch() -> None:
                    await asyncio.wait(pending)
                    if state.place is not None:
                        await state.place.leave()

                release = asyncio.create_task(after_dispatch())
                _RELEASING_PLACES.add(release)
                release.add_done_callback(_RELEASING_PLACES.discard)
            elif state.place is not None:
                await state.place.leave()

    @asynccontextmanager
    async def _at_service(self, loan: Mapping[str, Any], *, list_only: bool = False) -> AsyncIterator[bool]:
        """Whether the caller must check authorization again after waiting for a place."""
        if self._places is None or is_platform(loan["connector_id"]):
            yield False
            return
        owner, project, service = scope = (loan["lender_subject"], loan["project_ref"], loan["connector_id"])
        state = None if list_only else _CALL_PLACE.get()
        if state is not None and state.door is not self:
            state = None
        if state is not None and state.place is not None:
            if state.scope != scope:
                raise ProjectAccountRefused("project_server_unavailable", retryable=True)
            yield False
            return
        waits = {"waits": LIST_WAITS} if list_only else {}
        place = await self._places(owner, project=project, service=service, **waits)
        if state is not None:
            state.scope, state.place = scope, place
            yield place.waited
        else:
            try:
                yield place.waited
            finally:
                await place.leave()

    async def tools_of(self, loan: Mapping[str, Any], *, now: bool = True, answer_seconds: float = LIST_SECONDS) -> tuple[str, Any]:
        """The service's name, and what it offers: at this moment, or, for a list, what it said within the last minute.

        Several accounts of one service have names of their own. An agent is told the service's: it is asked to look in
        "Notion", and which account that is isn't its business. The project's name for it comes first (``not_used`` heard
        it), so it stays when another account takes its place; then the one the server's owner wrote, then the server's.
        """
        async with asyncio.timeout(answer_seconds):
            connector = await self.server(loan)
            named = self._called_here.get(loan["loan_id"], "")
            if not named and self._service_name:
                named = await self._service_name(loan["lender_subject"], connector.endpoint)
            if isinstance(connector, PlatformConnector):   # asked live when it was read, a moment ago
                agreed_loan = await self._platform.gone_over(loan, connector, self._loans)
                connector = files_as_agreed({**agreed_loan, "files_too": loan.get("files_too", ())}, connector)
                return named or connector.entry.service_label, _as_agreed(self._platform.offered(connector), connector, agreed_loan)

        @asynccontextmanager
        async def prepare() -> AsyncIterator[Callable[[], Awaitable[Any]]]:
            async with self._at_service(loan, list_only=not now) as waited:
                current, server = loan, connector
                async with asyncio.timeout(answer_seconds):
                    if waited:
                        found, current = await self._found(*self._list_caller, loan["loan_id"])
                        if current["ended_at"] is not None or any(current[key] != loan[key] for key in
                                ("lender_subject", "project_ref", "connector_id", "incarnation", "tools")):
                            raise ProjectAccountRefused("project_server_unavailable", retryable=True)
                        await self._owner_left_it_on(found.caller_card)
                        await self._project_lets_servers(found)
                        if reason := await self.not_used(current, fresh=True):
                            raise ProjectAccountRefused(reason)
                        server = await self.server(current)
                        if server.revision != connector.revision:
                            raise ProjectAccountRefused("project_server_unavailable", retryable=True)
                    before = await self._credential(current)

                async def ask() -> Any:
                    async with self._sign_in_watched(current):
                        offered = await self._servers.observe(server)
                    after = await self._credential(current)   # reading may have renewed it
                    if sign_in_in([offered.server_name, offered.server_version, *(tool.to_dict() for tool in offered.tools)],
                                  [before, after], server.endpoint):
                        raise ProjectAccountRefused("project_server_answer_holds_the_sign_in")
                    return offered

                yield ask

        try:
            if self._lists is None:
                async with prepare() as ask:
                    async with asyncio.timeout(answer_seconds):
                        return named or connector.label, await ask()
            read = self._lists.fresh if now else self._lists.read
            return named or connector.label, await read(connector, loan["incarnation"], prepare)
        except ServiceBusy:
            raise ProjectAccountRefused(BUSY, retryable=True) from None
        except NotOffered as heard:   # somebody else asked, and wrote down what there was to write
            raise ProjectAccountRefused(heard.reason or "project_server_unavailable", retryable=not heard.reason) from None

    @asynccontextmanager
    async def _sign_in_watched(self, loan: Mapping[str, Any]) -> AsyncIterator[None]:
        """Keeps on the record when the server stops taking the sign-in, and when it takes it again, for the project's page.

        Only the server's own 401 counts. A 403 may be about one tool, and a sign-in that couldn't be renewed may be a
        sign-in server that is busy: neither sends a person to sign in for nothing.
        """
        try:
            yield
        except Exception as exc:
            if refused_there(exc) == 401:
                await self._keep_sign_in(loan, refused=True)
            raise
        await self._keep_sign_in(loan, refused=False)

    async def _keep_sign_in(self, loan: Mapping[str, Any], *, refused: bool) -> None:
        if (loan.get("sign_in_refused_at") is not None) == refused:
            return   # as it stands there: an ordinary call writes nothing
        try:
            await self._loans.sign_in_refused(loan_id=loan["loan_id"], incarnation=loan["incarnation"], refused=refused)
        except Exception as exc:  # noqa: BLE001 - only the page's line is late: the call goes on as it would
            LOGGER.warning("[connection-hub.project-servers] a sign-in's state isn't kept: %s", type(exc).__name__)

    async def call(self, *, access_id: str, client_id: str, loan_id: str, tool: str, digest: str,
                   arguments: Mapping[str, Any], kept: Kept | None = None) -> Any:
        """The server's answer, or ``ProjectAccountRefused``. ``digest`` is the tool's version the server has now.

        A call its owner has to say yes to goes out only with that yes (``waiting_calls``). Everything below is decided anew when it
        comes again with one: the yes opens nothing else."""
        kept = kept or Kept(arrived=arguments)
        if kept.makes_call.words_here and arguments:   # said to be kept back, and here all the same
            raise ProjectAccountRefused(call_permit.INVALID)
        found, loan = await self._found(access_id, client_id, loan_id)
        try:
            async with self._at_service(loan) as waited:
                if waited:
                    found, loan = await self._found(access_id, client_id, loan_id)
                return await self._call(found, loan, access_id, client_id, tool, digest, arguments, kept)
        except ServiceBusy:
            raise await self.busy_refusal(loan, access_id=access_id, client_id=client_id, tool=tool, kept=kept) from None

    async def upload_machine(self, *, access_id: str, client_id: str, loan_id: str, act: upload_act.UploadAct,
                             digests: tuple[str, str], disconnect_discard: bool = False,
                             endless: bool = False) -> tuple[Any, Mapping[str, Any], bool]:
        """Authorize both approved tool versions and the existing owner-machine route for one upload phase."""
        connector, loan, asks = await self.upload_rights(
            access_id=access_id, client_id=client_id, loan_id=loan_id, first=act.first.tool, last=act.last.tool,
            digests=digests, disconnect_discard=disconnect_discard, endless=endless)
        self._fits(connector, act.first.tool, act.first.arguments)
        schema = next((one.input_schema for one in connector.tools if one.name == act.last.tool), None)
        call_fields.check(schema, act.last.arguments, strict=False, not_looked_at=(act.id_path[0],))
        return connector, loan, asks

    async def upload_rights(self, *, access_id: str, client_id: str, loan_id: str, first: str, last: str,
                            digests: tuple[str, str], disconnect_discard: bool, endless: bool = False) -> tuple[Any, Mapping[str, Any], bool]:
        """Resolve the current Card, loan, owner-machine route and both tools before releasing more authority."""
        found, loan = await self._found(access_id, client_id, loan_id)
        connector, loan = await self._decide_server(found, loan, first, digests[0], makes=True, shared_machine=False)
        other, last_loan = await self._decide_server(found, loan, last, digests[1], makes=True, shared_machine=False)
        if loan["server_only"] or last_loan["server_only"]:   # a file is sent by the owner's machine alone
            raise ProjectAccountRefused(upload_act.THROUGH_SERVER)
        if connector.revision != other.revision or loan["machine_key"] != last_loan["machine_key"]:
            raise ProjectAccountRefused("project_server_tool_changed")
        if not loan["machine_key"]:
            raise ProjectAccountRefused(upload_act.NEEDS_MACHINE)
        if not _may_be_called_elsewhere(connector):
            raise ProjectAccountRefused(upload_act.NEEDS_ACCESS)
        credential = await self._credential(loan)
        no_end = endless and self._owns(found, loan) and call_permit.names_no_end(credential)
        if not no_end and not call_permit.ends_soon(credential, disconnect_discard=disconnect_discard):
            raise ProjectAccountRefused(upload_act.NEEDS_ACCESS)
        if not loan["own_agents"] and any(kept_from_shared(connector, tool) for tool in (first, last)):
            raise ProjectAccountRefused("project_server_tool_not_given")
        asks = must_ask(loan, connector, first) or must_ask(last_loan, other, last)
        if not asks and any(must_ask(loan, connector, tool, read=(LETTER,)) for tool in (first, last)):
            read = await self._had_letters(names_of(found.caller_card, client_id), client_id, connector)
            asks = must_ask(loan, connector, first, read=read) or must_ask(last_loan, other, last, read=read)
        return connector, loan, asks

    async def busy_refusal(self, loan: Mapping[str, Any], *, access_id: str, client_id: str,
                           tool: str, kept: Kept) -> ProjectAccountRefused:
        """Record the refusal of this attempt and check if the same call went out earlier."""
        await self.write_refused(loan, access_id=access_id, client_id=client_id, tool=tool, reason=BUSY)
        return await self._refused(ProjectAccountRefused(BUSY, retryable=True), kept, access_id)

    async def _found(self, access_id: str, client_id: str, loan_id: str) -> tuple[Any, dict[str, Any]]:
        """The calling agent and the loan, as both are now."""
        found, project_ref = await self._agent(access_id, client_id)
        loan = await _answer(self._loans.read(project_ref=project_ref, loan_id=loan_id), "project_server_unavailable")
        if loan is None or not _for_this_agent(loan, found):
            # also a record of another project, or for somebody else's own agents: the caller learns nothing about it
            raise ProjectAccountRefused("project_account_loan_not_found")
        return found, loan

    @staticmethod
    @asynccontextmanager
    async def _within_file_check_time(kept: Kept) -> AsyncIterator[None]:
        window = kept.file_call_window
        deadline = window.check_deadline() if window is not None else None
        clock = asyncio.get_running_loop().time
        if deadline is not None and clock() >= deadline:
            raise ProjectAccountRefused("project_call_files_not_checked", retryable=True)
        try:
            async with asyncio.timeout_at(deadline):
                yield
                if deadline is not None and clock() >= deadline:
                    raise ProjectAccountRefused("project_call_files_not_checked", retryable=True)
        except TimeoutError:
            raise ProjectAccountRefused("project_call_files_not_checked", retryable=True) from None

    async def _call(self, found: Any, loan: Any, access_id: str, client_id: str, tool: str, digest: str,
                    arguments: Mapping[str, Any], kept: Kept) -> Any:
        connector, refusal, letters, what, drafts, asked, right, staged = None, None, (), TEXT, "", None, RIGHT, []
        access = given = None
        refs: list[str] = []
        beside: list[dict[str, Any]] = []
        actor = {"access_id": access_id, "client_id": client_id}
        names = names_of(found.caller_card, client_id)
        try:
            connector, loan = await self._decide_server(found, loan, tool, digest, makes=bool(kept.makes_call))
            if not loan["own_agents"] and kept_from_shared(connector, tool):   # before a draft, a question or anything else comes of it
                raise ProjectAccountRefused("project_server_tool_not_given")
            self._may_run_through_here(loan)
            # an outside server doesn't say which of its answers hold what others wrote: each may
            own = isinstance(connector, PlatformConnector)
            post = own and post_question.is_post(connector.entry, tool)
            letters = names if not own or tool in connector.entry.letters else ()
            what = LETTER if own and tool in connector.entry.mail else TEXT
            asks, had = must_ask(loan, connector, tool), frozenset()
            if own and not asks and not kept.waiting_id and (connector.entry.needs[tool].sends or connector.entry.needs[tool].publishes):
                asks = not await self._platform.goes_unasked(loan, connector, tool, arguments)
                right = RIGHT if asks else UNASKED
            if asks or must_ask(loan, connector, tool, read=(LETTER,)):   # only where it changes anything
                try:
                    had = await self._had_letters(names, client_id, connector)
                except ProjectAccountRefused as unread:
                    if not post or not unread.retryable:
                        raise
                    had = frozenset({LETTER})   # nobody can tell: its owner is told that it has read
                asks = asks or must_ask(loan, connector, tool, read=had)   # what was read only adds a question
            if not asks and not kept.waiting_id and (not own or connector.entry.needs[tool].uploads):
                if goes_by_a_tick(loan, connector, tool):
                    right = UNASKED
            goes, only_there = not asks or bool(kept.waiting_id), self._only_a_machine_calls(loan, connector)
            if loan["machine_key"] and (goes or only_there):
                access = await self._access(loan, connector, disconnect_discard=kept.makes_call.disconnect_discard,
                                            endless=kept.makes_call.endless, every=kept.makes_call.every,
                                            owns=self._owns(found, loan))
            if only_there and access is None:   # before anybody is asked: their yes couldn't be carried out
                raise self._no_machine(found, loan, asked=bool(kept.makes_call))
            if not goes:
                access = None
            if kept.makes_call.words_here and access is None:   # somebody has to look at them, or this server makes the call
                raise WordsNeeded()
            if isinstance(connector, PlatformConnector):
                needs = connector.entry.needs[tool]
                if needs.publishes and had and not (asks and self.a_yes_is_enough and kept.keeps):
                    raise ProjectAccountRefused("project_only_a_person_publishes")   # its owner can't be asked, and nothing keeps a draft of a post
                if needs.sends and asks and had and not (self.a_yes_is_enough and kept.keeps):
                    drafts, loan = await self._draft_instead(found, loan, connector)
                    asks = must_ask(loan, connector, drafts, read=(LETTER,))
            files = self._files(connector, tool, arguments)
            staged = named_in(arguments, self._fields(connector, tool))
            refs = [one["staged_ref"] for one in staged]
            if refs:
                async with self._within_file_check_time(kept):
                    await self._require_places(loan, refs, **actor)
            unasked = right == UNASKED
            if unasked and files:
                if not own or not connector.entry.needs[tool].uploads:
                    raise ProjectAccountRefused("project_server_argument_not_given")
                # An inline file list needs Once even when a staged upload can go under Always.
                unasked, right = False, RIGHT
            if (files or staged) and not asks and not unasked:
                asks = True
            if asks and not kept.waiting_id:   # nobody is asked about a call its service can only refuse
                self._fits(connector, tool, arguments)
            if post:   # before anybody outside is asked for it: what only this app fills in isn't in it
                await self._platform.checked(loan, connector, tool, arguments, counts=False, opened=self.a_yes_is_enough)
            beside = checked_beside(kept.beside)   # with "Always" nobody is shown them and none comes here; the record names them
            if asks or kept.waiting_id:
                asked = await self._asked(found, loan, connector, drafts or tool, kept, access_id, client_id, bool(had),
                                          files=bool(files or staged), post=post, beside=beside)
            if post:   # the channel as it is now. One its owner didn't list is refused, and nobody is asked about it
                where = asked["post"] if asked is not None else await self._post(found, loan, connector, tool, arguments, answered=False)
                await self._platform.allows_channel(loan, where[post_question.CHANNEL_ID], unasked=unasked and asked is None)
            if isinstance(connector, PlatformConnector):
                open_to_all = asked is not None and not drafts and self.a_yes_is_enough
                arguments = await self._platform.checked(loan, connector, tool, arguments, drafts=drafts,
                                                         outside=[] if open_to_all else None, opened=open_to_all or unasked,
                                                         counts=asked is None and not unasked)
                if post:
                    arguments = post_question.filled(arguments, where)
            if staged:   # read each time: also when it comes with a yes, only the files that were seen go out
                async with self._within_file_check_time(kept):
                    staged_bytes = await self._staged.read(loan["lender_subject"], staged)
                if kept.file_call_window is not None and not files:
                    kept.file_call_window.extend_for_staged_files()
                files += staged_bytes
            if asked is not None and not kept.waiting_id:
                if await self._went(kept, access_id):   # a yes goes out under the question's own number: it would be made twice
                    raise ProjectAccountRefused(call_permit.ALREADY)
                if files:   # before a person is asked to open them
                    async with self._within_file_check_time(kept):
                        await self._scan(files)
                if refs:
                    async with self._within_file_check_time(kept):
                        await self._require_places(loan, refs, keep=True, **actor)
                if beside:   # last: nobody puts up a copy for a call that is refused anyway
                    asked = await self._with_copies(asked, loan, beside, kept, **actor)
                mail = mail_question.named_mail(connector.entry, tool, arguments) if own and not drafts else ""
                await self._ask_owner(asked, kept, partial(self._say_which, loan, connector, mail) if mail else None,
                                      has_files=bool(files or beside))   # always a refusal: this call goes nowhere
            if asked is None and unasked:
                right = UNASKED
                if files:   # nobody opens them first, so what the scanner doesn't call clean stays here
                    async with self._within_file_check_time(kept):
                        await self._scan(files)
                if self._platform is None:   # nothing counts here
                    raise ProjectAccountRefused("project_mail_limit_unavailable", retryable=True)
                await self._platform.takes_an_unasked_place(loan, connector, agent=access_id)
        except ProjectAccountRefused as exc:
            refusal = exc
        if isinstance(refusal, (WordsNeeded, FilesNeeded)):   # nothing was decided: the same call comes again with what was missing
            raise refusal
        if access is not None and refusal is None:
            if asked is None and not files and not staged and kept.makes_call.keeps_access:
                try:
                    given = await self._reusable_permit(found, loan, connector, access, access_id, client_id, tool, digest, kept)
                except ProjectAccountRefused as exc:
                    refusal = exc
            if given is None and refusal is None:
                given = call_permit.permit(key=loan["machine_key"], access=access, call=kept.makes_call.call, connector=connector, tool=tool,
                                           arguments=arguments if asked is not None else None, waiting_id=kept.waiting_id, invocation=kept.invocation,
                                           keep_out=_parts_that_are_keys(connector.endpoint))
        # Written first. A call nobody could look up later is not made. Its number too, unless the tool only reads: an answer that got
        # lost says nothing of whether the call was done, and the agent may ask again with the same number.
        number = "" if refusal is not None or (not given and effect_of_call(connector, drafts or tool) == READS) else kept.invocation
        new = await _answer(self._trace.write(loan=loan, access_id=access_id, client_id=client_id, right=right, operation=drafts or tool,
                                        refused=refusal.reason if refusal is not None else "", letters=letters,
                                        what=what, **({"files": beside} if beside and refusal is None else {}),
                                        **({"permit": given.row} if given else {"invocation": number} if number else {})),
                      "project_account_trace_unavailable")
        if refusal is not None:
            raise await self._refused(refusal, kept, access_id)
        if new is False:
            raise ProjectAccountRefused(call_permit.ALREADY)
        window = kept.file_call_window
        before_dispatch = window.require_dispatch_time if files and window is not None else None
        if before_dispatch is not None:
            try:
                before_dispatch()
            except FileCallExpired:
                await self._not_made(given, number, access_id)
                raise
        if asked is None and given:
            return given.answer
        if asked is None:
            try:
                return await self._go(loan, connector, tool, drafts, arguments, before_dispatch, refs=refs, **actor)
            except Exception as exc:
                refused_file = isinstance(exc, ProjectAccountRefused) and exc.reason == GONE
                if isinstance(exc, FileCallExpired) or refused_file or refused_there(exc):
                    await self._frees(number, access_id)
                raise
            finally:
                if staged:   # as after a yes: nothing stays behind, also when nobody knows whether it went
                    await self._staged.drop(loan["lender_subject"], staged)
        # the last step before it goes out: one statement uses up the yes, for this very call
        used = await _answer(self._waiting.use(kept.waiting_id, asked), "project_waiting_unavailable")
        if used is None:
            await self._not_made(given, number, access_id)
            await self.write_refused(loan, access_id=access_id, client_id=client_id, tool=drafts or tool, reason="project_waiting_call_over")
            raise ProjectAccountRefused("project_waiting_call_over")
        if beside:   # the question knows where their copies lie; they go with it
            asked = {**asked, "staged": used["staged"]}
        counted = not own and self._platform is not None and with_tick(connector, tool) and bool(loan.get("without_asking"))
        if own or counted:
            try:
                await (self._platform.takes_a_place_at_an_added_service(loan, connector) if counted else
                       self._platform.takes_its_place(loan, connector, tool))
            except ProjectAccountRefused as exc:   # nothing went out, and the yes is used up
                await self._not_made(given, number, access_id)
                await self.write_refused(loan, access_id=access_id, client_id=client_id, tool=drafts or tool, reason=exc.reason)
                await self._ended(kept.waiting_id, FAILED, asked)
                raise
        if given:   # the yes is used up; that machine says what became of it (``permit_report``)
            return given.answer
        became = UNKNOWN   # whatever stops it from here on, also the end of the time: it may have been done
        try:
            answer = await self._go(loan, connector, tool, drafts, arguments, before_dispatch, refs=refs, **actor)
            became = UNKNOWN if post_question.not_known(answer) else FAILED if _said_no(answer) else SENT
            return answer
        except Exception as exc:
            refused_file = isinstance(exc, ProjectAccountRefused) and exc.reason == GONE
            became = FAILED if isinstance(exc, FileCallExpired) or refused_file or refused_there(exc) else UNKNOWN
            if became == FAILED:
                await self._frees(number, access_id)
            raise
        finally:
            await self._ended(kept.waiting_id, became, asked)

    @staticmethod
    def _fields(connector: Any, tool: str) -> tuple[str, ...]:
        return connector.entry.needs[tool].shown_files if isinstance(connector, PlatformConnector) else ()

    @staticmethod
    def _fits(connector: Any, tool: str, arguments: Mapping[str, Any]) -> None:
        """Refuses a call that doesn't fit the tool's fields. Of an outside service only what its own list forbids."""
        own = isinstance(connector, PlatformConnector)
        if own and ACCOUNT in arguments:
            raise ProjectAccountRefused("project_server_account_is_set")
        needs = connector.entry.needs[tool] if own else None
        schema = next((one.input_schema for one in connector.tools if one.name == tool), None)
        call_fields.check(schema, arguments, strict=own,
                          not_looked_at={ACCOUNT, *needs.not_given, *needs.shown_files, *needs.closed_files} if own else ())

    @staticmethod
    def _files(connector: Any, tool: str, arguments: Mapping[str, Any]) -> list[bytes]:
        """What this call holds of files that its account's owner can open. All else in a call keeps the ordinary size."""
        named = connector.entry.needs[tool].shown_files if isinstance(connector, PlatformConnector) else ()
        if isinstance(connector, PlatformConnector) and any(arguments.get(name) for name in connector.entry.needs[tool].closed_files):
            raise ProjectAccountRefused("project_server_files_need_a_yes")
        held = {name: arguments[name] for name in named if arguments.get(name)}
        if len(json.dumps({name: value for name, value in arguments.items() if name not in held})) > DEFAULT_MAX_ARGUMENT_BYTES:
            raise ProjectAccountRefused("project_server_arguments_too_large")
        return shown_whole(held, named)

    async def _asked(self, found: Any, loan: Mapping[str, Any], connector: Any, tool: str, kept: Kept, access_id: str, client_id: str,
                     had_letters: bool, files: bool = False, post: bool = False,
                     beside: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
        """The call as its owner is asked about it, or as it comes back with their yes. Nothing is written yet."""
        if not kept.keeps or not (kept.waiting_id or is_id(kept.candidate)) or (kept.waiting_id and not is_id(kept.waiting_id)):
            raise ProjectAccountRefused(self.needs_newer_program)
        if self._waiting is None:
            raise ProjectAccountRefused("project_waiting_unavailable", retryable=True)
        machine, session = asserted_session(found.caller_card)
        if not machine or not session:   # nobody could say which agent asks, nor bring it the answer
            raise ProjectAccountRefused("project_account_needs_an_agent")
        own = isinstance(connector, PlatformConnector)
        shown_whole(kept.arrived, connector.entry.needs[tool].shown_files if own and files else ())
        digest = str(loan["tools"][tool])
        same = {"project_ref": loan["project_ref"], "loan_id": loan["loan_id"], "incarnation": loan["incarnation"],
                "lender_subject": loan["lender_subject"], "access_id": access_id, "client_id": client_id, "machine_id": machine,
                "session_id": session, "tool": tool, "digest": digest}
        shown = {}
        if post:   # the number alone is only what the agent says
            yes = await _answer(self._waiting.approved(kept.waiting_id, same), "project_waiting_unavailable") if kept.waiting_id else None
            answered = yes is not None and post_question.is_for(yes["post"], kept.arrived.get("channel"))
            shown = {"post": await self._post(found, loan, connector, tool, kept.arrived, answered=answered)}
        service = self._called_here.get(loan["loan_id"], "") or (connector.entry.service_label if own else connector.label)
        account = (connector.entry.address or connector.entry.label) if own else connector.label
        title = next((str(getattr(one, "title", "") or "") for one in connector.tools if one.name == tool), "")
        fields = self._fields(connector, tool)
        return {**same, "service": str(service or "")[:200], "account": str(account or "")[:320],
                "title": title[:200], "has_read": had_letters,
                "was_always": False, "from_before": False,   # an earlier version says with them why "always" asked after all
                "staged": kept_files(named_in(kept.arrived, fields)),
                "checksum": checksum(await self._secret(), loan_id=loan["loan_id"], incarnation=loan["incarnation"], tool=tool,
                                     digest=digest, arguments=without_places(kept.arrived, fields), beside=beside, **shown), **shown}

    async def _with_copies(self, asked: Mapping[str, Any], loan: Mapping[str, Any], beside: Sequence[Mapping[str, Any]], kept: Kept,
                           *, access_id: str, client_id: str) -> dict[str, Any]:
        """The question with a copy of each file its call only names: received, compared and called clean before anybody opens it."""
        if self._beside is None:
            raise ProjectAccountRefused("project_waiting_unavailable", retryable=True)
        async with self._within_file_check_time(kept):
            copies, contents = await self._beside.copies(self._staged, loan, beside, access_id=access_id, client_id=client_id)
        if kept.file_call_window is not None:
            kept.file_call_window.extend_for_staged_files()
        async with self._within_file_check_time(kept):
            await self._scan(contents)
        return {**asked, "staged": kept_files([*of_row(asked), *copies])}

    async def _post(self, found: Any, loan: Mapping[str, Any], connector: PlatformConnector, tool: str,
                    arguments: Mapping[str, Any], *, answered: bool) -> dict[str, Any]:
        """Which channel it goes to now, and the agent by the name the application has for it, which will stand below the post."""
        person = str(found.caller_card.grantor_subject or "")
        role = await _answer(self._lender_role(loan["project_ref"], loan["lender_subject"], person, service=await self._name(connector),
                                               own_agents=loan["own_agents"], agent_card=found.caller_card.access_id), "lender_role_unavailable")
        if not role.agent or len(role.agent) > post_question.NAME_MAX:   # nobody would know who asks
            raise ProjectAccountRefused("project_post_agent_not_known", retryable=True)
        try:
            try:
                channel = await self._platform.post_channel(loan, connector, arguments.get("channel"), answered=answered, tool=tool)
            finally:
                await self._card_ends_with(loan)
        except LenderMayNot:
            await self._end(loan, END_ROLE)
            raise
        return {**channel, "agent": role.agent, "person": person}

    async def _ask_owner(self, asked: Mapping[str, Any], kept: Kept, which: Callable[[str], Awaitable[None]] | None = None,
                         *, has_files: bool = False) -> None:
        await self._staged.keep(asked["lender_subject"], of_row(asked))
        if has_files and kept.file_call_window is not None:
            kept.file_call_window.require_dispatch_time()
        row, new = await _answer(self._waiting.ask({**asked, "mail": which is not None}, candidate=kept.candidate), "project_waiting_unavailable")
        if new:
            await self._tell(row)
            if which is not None:   # beside it: the agent's answer doesn't wait for the mailbox, nor say how long that took
                reading = asyncio.create_task(which(row["id"]))
                _NEWS.add(reading)
                reading.add_done_callback(_NEWS.discard)
        raise WaitsForOwner(row)

    async def _say_which(self, loan: Mapping[str, Any], connector: PlatformConnector, message_id: str, name: str) -> None:
        """Which mail a new question means, kept beside it for the account's owner alone."""
        try:
            said = await self._platform.which_mail(loan, connector, message_id)
            await self._waiting.keep_mail(name, said)
            await self._card_ends_with(loan)
        except Exception as exc:  # noqa: BLE001 - its kind only: the page says that it couldn't be read
            LOGGER.warning("[connection-hub.project-server-use] which mail a question means isn't kept: %s", type(exc).__name__)

    async def _tell(self, row: Mapping[str, Any]) -> None:
        """A hint: whoever doesn't hear it finds the row when they look."""
        if self._told is not None:
            await self._told(row)

    async def _ended(self, name: str, became: str, asked: Mapping[str, Any], *, drop_files: bool = True) -> None:
        """What isn't written here reads as "unknown" after a while. The agent gets its answer all the same. The files go last:
        a store that is slow or away must not keep back what became of the call."""
        try:
            async with asyncio.timeout(CHOICE_SECONDS):
                await self._waiting.end(name, became)
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-server-use] what became of a call isn't kept: %s", type(exc).__name__)
        if self._told is not None:
            news = asyncio.create_task(self._told({**asked, "id": name, "state": became}))
            _NEWS.add(news)
            news.add_done_callback(_NEWS.discard)
        if drop_files:
            await self._staged.drop(asked["lender_subject"], of_row(asked))

    async def waiting_calls(self, *, access_id: str, client_id: str, ids: Any = None) -> list[dict[str, Any]]:
        """What became of this agent's own questions. Nobody else's are in it, and one that isn't its own is simply missing."""
        ids = checked_ids(ids)
        found, project_ref = await self._agent(access_id, client_id)
        machine, session = asserted_session(found.caller_card)
        if self._waiting is None or not machine or not session:
            return []
        rows = await _answer(self._waiting.of_agent(project_ref=project_ref, access_id=access_id, machine_id=machine,
                                                    session_id=session, ids=ids), "project_waiting_unavailable")
        return [for_agent(row) for row in rows]

    async def take_back(self, *, access_id: str, client_id: str, name: Any) -> bool:
        """This agent's own question is over, and its owner's pages hear it. False: it isn't there for this agent, or it was answered."""
        name = checked_ids([name])[0]
        found, project_ref = await self._agent(access_id, client_id)
        machine, session = asserted_session(found.caller_card)
        if self._waiting is None or not machine or not session:
            return False
        row = await _answer(self._waiting.take_back(name, project_ref=project_ref, access_id=access_id, machine_id=machine,
                                                    session_id=session), "project_waiting_unavailable")
        if row is None:
            return False
        await self._tell(row)
        await self._staged.drop(row["lender_subject"], of_row(row))
        return True

    async def is_off(self, row: Mapping[str, Any]) -> bool:
        """Whether a call that waits would be refused now, for its owner's page. Decided as when the call itself comes; without an
        answer from somewhere this raises, for that is no "off"."""
        try:
            found, project_ref = await self._agent(row["access_id"], row["client_id"])
            if project_ref != row["project_ref"]:
                return True
            loan = await _answer(self._loans.read(project_ref=project_ref, loan_id=row["loan_id"]), "project_server_unavailable")
            if loan is None or loan["incarnation"] != row["incarnation"] or not _for_this_agent(loan, found):
                return True
            upload = upload_of(row)
            connector, loan = await self._decide_server(
                found, loan, row["tool"], row["digest"], makes=upload is not None, shared_machine=False)
            if upload is not None:
                if upload.get("revision") != loan["revision"]:
                    return True
                last, last_loan = await self._decide_server(
                    found, loan, upload["last_tool"], upload["last_digest"], makes=True, shared_machine=False)
                if (not loan["machine_key"] or loan["machine_key"] != last_loan["machine_key"]
                        or connector.revision != last.revision or not _may_be_called_elsewhere(last)):
                    return True
                if not loan["own_agents"] and kept_from_shared(last, upload["last_tool"]):
                    return True
            return not loan["own_agents"] and kept_from_shared(connector, row["tool"])
        except ProjectAccountRefused as refusal:
            # who rests works again by itself, a suspended agent once its person restores it: until then the question waits
            if refusal.retryable or refusal.paused_until or refusal.reason == "agent_suspended":
                raise
            return True

    async def _require_places(self, loan: Mapping[str, Any], refs: list[str], *,
                              access_id: str, client_id: str, keep: bool = False) -> None:
        if self._upload_slots is None or not await _answer(
            self._upload_slots.owns_places(refs=refs, loan=loan, access_id=access_id, client_id=client_id, keep=keep),
            "project_waiting_unavailable",
        ):
            raise ProjectAccountRefused(GONE)

    async def _go(self, loan: Mapping[str, Any], connector: Any, tool: str, drafts: str, arguments: Mapping[str, Any],
                  before_dispatch: Callable[[], None] | None, *, refs: list[str], access_id: str, client_id: str) -> Any:
        """The call itself. Everything is decided."""
        if isinstance(connector, PlatformConnector):
            actual = drafts or tool
            place = connector.entry.needs[actual].place
            if place and self._upload_slots is None:
                raise ProjectAccountRefused("project_waiting_unavailable", retryable=True)
            if refs:
                latest = await _answer(self._platform.named(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"]),
                                       "project_server_unavailable")
                if latest.state != CONNECTOR_ACTIVE or incarnation_of(latest) != loan["incarnation"]:
                    raise ProjectAccountRefused(GONE)
                await self._require_places(loan, refs, access_id=access_id, client_id=client_id)
            answer = await self._call_platform(loan, connector, actual, arguments, before_dispatch)
            if place and not _said_no(answer):
                reply = place_reply(answer)
                if not _said_no(reply):
                    ref = reply.get("staged_ref")
                    if not isinstance(ref, str) or not ref.startswith("staged:") or len(ref) > 512 or not ref.isprintable():
                        raise ProjectAccountRefused("project_waiting_unavailable", retryable=True)
                    await _answer(self._upload_slots.slot(id=None, staged_ref=ref, loan=loan, access_id=access_id, client_id=client_id),
                                  "project_waiting_unavailable")
            return only_drafted(answer) if drafts else answer
        used = [await self._credential(loan)]
        traffic = server_traffic.Traffic() if loan["server_only"] else None
        try:
            async with self._sign_in_watched(loan):
                with server_traffic.counted(traffic):
                    answer = await self._servers.call_tool(connector=connector, tool_name=tool, arguments=dict(arguments))
        except Exception as exc:
            if self._lists is not None and refused_there(exc) == 401:
                await self._lists.forget(connector, loan["incarnation"])   # the next list says that a sign-in is needed
            raise
        finally:   # also when it failed or its time was over: what left, left
            if traffic is not None:
                self._receipts.of_call(project_ref=loan["project_ref"], owner=loan["lender_subject"], traffic=traffic)
        used.append(await self._credential(loan))   # the call may have renewed it
        if sign_in_in(answer, used, connector.endpoint):
            raise ProjectAccountRefused("project_server_answer_holds_the_sign_in")
        return answer

    def _may_run_through_here(self, loan: Mapping[str, Any]) -> None:
        """Where its owner chose this server: only while their month has traffic for it, and only counted. It never goes to a
        machine instead."""
        if not loan["server_only"]:
            return
        if self._receipts is None or not server_traffic.can_count(self._servers):
            raise ProjectAccountRefused(server_traffic.NOT_COUNTED)
        if loan["server_traffic_left"] is None:
            raise ProjectAccountRefused(server_traffic.NOT_KNOWN, retryable=True)
        if not loan["server_traffic_left"]:
            raise ProjectAccountRefused(server_traffic.USED_UP)

    def _only_a_machine_calls(self, loan: Mapping[str, Any], connector: Any) -> bool:
        """Whether this server stays out of the call: an added service whose owner didn't choose the server for it."""
        return (self._refuse_without_machine and not self._from_here and not loan["server_only"]
                and not isinstance(connector, PlatformConnector))

    def _no_machine(self, found: Any, loan: Mapping[str, Any], *, asked: bool) -> ProjectAccountRefused:
        """The refusal of a call that no machine can make, with its reason. ``asked``: the program asked for a permit."""
        if loan["machine_key"]:
            why = self.why_not_there(loan["loan_id"])
        elif not self._owns(found, loan) and not self._shared_connectors_on_machines:
            why = call_permit.OWNER_ONLY
        else:   # with a program that asks, no update helps: it runs on somebody else's machine, or the machine couldn't be read now
            why = call_permit.NOT_KNOWN if asked else call_permit.NEEDS_NEWER_CLIENT
        return ProjectAccountRefused(call_permit.REFUSED[why], retryable=why in (call_permit.CHANGED, call_permit.NOT_KNOWN))

    async def _had_letters(self, names: tuple[str, ...], client_id: str, connector: Any) -> frozenset[str]:
        """What others wrote and this agent was given, letters and other texts apart, in whichever project and through whichever
        account. What somebody wrote could make it send: then nothing it writes leaves without the account's owner."""
        entry = connector.entry if isinstance(connector, PlatformConnector) else None   # an outside server names no tool that reads letters
        return await _answer(self._trace.had_letters(
            names=names, client_id=client_id, tools=entry.readers if entry else (), mail_tools=entry.mail if entry else (),
            outside=(RIGHT, UNASKED)),
            "project_account_trace_unavailable")

    async def gave_others_text(self, *, access_id: str, client_id: str) -> None:
        """A service of this agent's person answers it past this door now. Raises when that can't be kept."""
        found = await _answer(self._composition(access_id, client_id), "agent_card_unavailable")
        await _answer(self._trace.note(names_of(getattr(found, "caller_card", None), client_id), TEXT), "project_account_trace_unavailable")

    async def _draft_instead(self, found: Any, loan: Mapping[str, Any], connector: PlatformConnector) -> tuple[str, Mapping[str, Any]]:
        """The tool that only drafts, when project and person allow it too, decided like a call of it."""
        drafts = connector.entry.drafts
        try:
            if not drafts:
                raise ProjectAccountRefused("project_server_tool_not_given")
            _connector, loan = await self._decide_server(found, loan, drafts, str(loan["tools"].get(drafts) or ""))
        except ProjectAccountRefused as refusal:
            if refusal.retryable:
                raise
            raise ProjectAccountRefused("project_mail_only_drafts") from None
        return drafts, loan

    async def _call_platform(self, loan: Mapping[str, Any], connector: PlatformConnector, tool: str,
                             arguments: Mapping[str, Any], before_dispatch: Callable[[], None] | None) -> Any:
        try:
            try:
                access, answer = await self._platform.call(loan, connector, tool, arguments, before_dispatch=before_dispatch)
            finally:
                await self._card_ends_with(loan)
        except LenderMayNot:
            await self._end(loan, END_ROLE)
            raise
        if any(access in text for text in _texts(answer)):
            raise ProjectAccountRefused("project_server_answer_holds_the_sign_in")
        return answer

    async def _card_ends_with(self, loan: Mapping[str, Any]) -> None:
        """The record may have ended while its Card was made or renewed: then that Card ends too."""
        now = await _answer(self._loans.read(project_ref=loan["project_ref"], loan_id=loan["loan_id"]),
                            "project_server_unavailable")
        if now is None or now["ended_at"] is not None:
            await self._platform.cards.end(loan)
            raise ProjectAccountRefused("project_account_loan_ended")

    async def _end(self, loan: Mapping[str, Any], reason: str) -> None:
        """Record and Card in one step, the record first: without it no door opens."""
        await super()._end(loan, reason)
        if self._platform is not None and is_platform(loan["connector_id"]):
            await self._platform.cards.end(loan)
            if self._platform.recipients is not None:
                await self._platform.recipients.forget(loan)

    async def _access(self, loan: Mapping[str, Any], connector: Any, *, disconnect_discard: bool,
                      endless: bool = False, every: bool = False, owns: bool = True) -> call_permit.Access | None:
        """The account's access for a permit, renewed here when it was about to end. None: this server makes the call.

        Asked only for a machine that may have it: ``_decide_server`` gave its key.
        ``endless``: it said both words; an access that names no end is then the machine's.
        ``every``: it said the third one too; then also a typed-in key, no sign-in at all, and an address that holds a key.
        ``owns``: the machine is the owner's. A teammate's gets only the access that was shared, never one its owner saved since.
        ``why_not_there`` says afterwards why it gave none."""
        self._not_there.pop(loan["loan_id"], None)

        def none(why: str) -> None:
            self._not_there[loan["loan_id"]] = why

        if not _may_be_a_machines(connector):
            return none(call_permit.NO_WAY)
        if not every and not _may_be_called_elsewhere(connector):
            return none(call_permit.NEEDS_NEWER_CLIENT)
        secret = _secret_address(connector)
        try:
            # the same step as before a call from here: the one place that renews an access, under the account's lock
            headers = await self._servers._transport_headers(
                connector_id=connector.connector_id, credential=await self._credential(loan), owner_subject=connector.owner_subject,
                credential_ref=connector.credential_ref)
        except ProjectAccountRefused:
            raise
        except Exception as exc:  # noqa: BLE001 - its kind only
            raise _away(exc) from None
        credential = await self._credential(loan)
        kind = call_permit.without_a_sign_in(credential)
        if not owns and (credential.mode != connector.credential_mode or not await self._still_as_shared(loan)):
            return none(call_permit.CHANGED)
        if kind and not every:   # the owner changed the sign-in since this call was looked at
            return none(call_permit.NEEDS_NEWER_CLIENT)
        if kind:   # only what the person typed in, whatever else was prepared
            typed = credential.request_headers()
            if any(headers.get(name) != value for name, value in typed.items()):
                return none(call_permit.CHANGED)
            return call_permit.Access(typed, 0, 0, True, kind, secret)
        endless = endless and call_permit.names_no_end(credential)
        ends = 0 if endless else call_permit.ends_soon(credential, disconnect_discard=disconnect_discard)
        if not endless and not ends:
            if call_permit.names_no_end(credential):
                return none(call_permit.NEEDS_NEWER_CLIENT)
            return none(call_permit.why_not_soon(credential, disconnect_discard=disconnect_discard))
        # Header preparation can refresh a sign-in. Use the lifetime only for the same access it returned.
        authorization = next((value for name, value in headers.items() if name.lower() == "authorization"), None)
        expected = next((value for name, value in credential.request_headers().items() if name.lower() == "authorization"), None)
        if authorization is None or authorization != expected:
            return none(call_permit.CHANGED)
        return call_permit.Access(headers, ends, 0 if endless else call_permit.lifetime_hours(credential), endless, "", secret)

    async def _still_as_shared(self, loan: Mapping[str, Any]) -> bool:
        """Read after the access itself: each new sign-in or key is kept under a name of its own that never comes back, so an access
        read before this is the one that was shared. A renewal keeps its name. "No sign-in" has none: there the kind is compared too."""
        try:
            now = await self._connector(loan)
        except Exception as exc:  # noqa: BLE001 - its kind only
            raise _away(exc) from None
        return now.state == CONNECTOR_ACTIVE and incarnation_of(now) == loan["incarnation"]

    def why_not_there(self, loan_id: str) -> str:
        """Why the last ``_access`` of this request gave nothing for the machine, "" when it gave something or wasn't asked."""
        return self._not_there.get(loan_id, "")

    @staticmethod
    def _owns(found: Any, loan: Mapping[str, Any]) -> bool:
        """The calling agent's person is the owner of this account, as the record says now."""
        return str(found.caller_card.grantor_subject or "") == loan["lender_subject"]

    async def _reusable_permit(
        self, found: Any, loan: Mapping[str, Any], connector: Any, access: call_permit.Access,
        access_id: str, client_id: str, tool: str, digest: str, kept: Kept,
    ) -> call_permit.Permit | None:
        store, publisher, application = self._rights, self._rights_publisher, self._rights_application
        issuance = self._issuance
        teammate = str(found.caller_card.grantor_subject) != loan["lender_subject"]
        if access.endless or access.secret_address:   # one permit, one call: neither is ever kept for a reusable permit
            return None
        if (
            store is None or publisher is None or issuance is None
            or not (issuance.teammates if teammate else issuance.owner)
            or kept.waiting_id or not access.hours or not loan["rights_changes_ready"]
        ):
            return None
        if needs_a_list(connector, tool):
            return None
        if not await _answer(store.issuance_enabled(application=application, teammate=teammate), "project_server_unavailable"):
            return None
        grant = await _answer(store.record_holder(
            application=application, scope_ref=loan["project_ref"], account_ref=loan["loan_id"],
            connector_id=loan["connector_id"], agent_ref=loan["agent"] or access_id, card=access_id,
            subject=str(found.caller_card.grantor_subject), owner_subject=loan["lender_subject"],
            expires_at=datetime.fromtimestamp(access.ends_at, timezone.utc),
        ), "project_server_unavailable")
        try:
            live = await publisher.has_live_line(card=access_id)
        except Exception as exc:  # noqa: BLE001 - transit failures never widen a grant
            LOGGER.warning("[connection-hub.project-server-use] live Card lookup unavailable: %s", type(exc).__name__)
            live = False

        async def current(connection: Any) -> bool:
            reread = await self._loans.read(project_ref=loan["project_ref"], loan_id=loan["loan_id"], connection=connection)
            if reread is None or reread["ended_at"] is not None or reread["revision"] != loan["revision"]:
                return False
            source = await self._servers._current(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"])
            return source.state == CONNECTOR_ACTIVE and source.revision == connector.revision and source.endpoint == connector.endpoint

        if not live:
            await _answer(store.confirm(
                application=application, grant=grant, has_live_line=False, still_allowed=current,
            ), "project_server_unavailable")
            return None

        fresh_found, fresh_loan = await self._found(access_id, client_id, loan["loan_id"])
        fresh_connector, fresh_loan = await self._decide_server(fresh_found, fresh_loan, tool, digest, makes=True)
        descriptors = {entry.name: entry.descriptor_digest for entry in fresh_connector.tools}
        modes = [
            {"name": name, "writes": effect_of_call(fresh_connector, name) != READS,
             **({"counted": True} if goes_by_a_tick(fresh_loan, fresh_connector, name) else {})}
            for name, tool_digest in sorted(fresh_loan["tools"].items())
            if descriptors.get(name) == tool_digest and not needs_a_list(fresh_connector, name)
            and not must_ask(fresh_loan, fresh_connector, name)
            and (fresh_loan["own_agents"] or not kept_from_shared(fresh_connector, name))
            and (effect_of_call(fresh_connector, name) == READS or self._count_reported is not None)
        ]
        if (
            not fresh_loan["rights_changes_ready"] or fresh_loan["machine_key"] != loan["machine_key"]
            or fresh_loan["agent"] != loan["agent"] or fresh_loan["revision"] != loan["revision"]
            or fresh_connector.revision != connector.revision
            or not any(item["name"] == tool for item in modes)
        ):
            await _answer(store.confirm(
                application=application, grant=grant, has_live_line=False, still_allowed=current,
            ), "project_server_unavailable")
            raise ProjectAccountRefused("project_server_authority_changed", retryable=True)
        policy = {"right": grant.right, "number": grant.number,
                  "account": canonical_digest([loan["loan_id"], loan["incarnation"]])[-12:], "tools": modes, "files_in_report": True}
        first_counted = kept.makes_call.call if any(item["name"] == tool and item.get("counted") for item in modes) else ""
        if any(item.get("counted") for item in modes):
            limits = fresh_loan["an_hour"]
            left = await _answer(self._count_reported(
                owner=loan["lender_subject"], connector=loan["connector_id"], scope=loan["project_ref"],
                card=access_id, limits=limits, recorded=(),
            ), "project_mail_limit_unavailable")
            until = (int(datetime.now(timezone.utc).timestamp()) // 3600 + 1) * 3600
            policy["counted"] = {"left": min(5, left + bool(first_counted)), "until": call_permit.until_at(until)}
        else:
            limits = {}
        permit = call_permit.permit(
            key=loan["machine_key"], access=access, call=kept.makes_call.call, connector=connector,
            tool=tool, arguments=None, waiting_id="", invocation=kept.invocation, stays=policy,
            keep_out=_parts_that_are_keys(connector.endpoint),
        )
        if not await _answer(store.confirm(
            application=application, grant=grant, has_live_line=True, still_allowed=current,
            permit_id=permit.row["use_id"], report_digest=permit.row["report"],
            policy={**policy, "limits": limits, "first_counted": first_counted, "first_call": kept.makes_call.call,
                    "client_id": client_id, "machine": fresh_loan["machine_label"], "first_files": checked_beside(kept.beside)},
        ), "project_server_unavailable"):
            raise ProjectAccountRefused("project_server_authority_changed", retryable=True)
        return permit

    async def _refused(self, refusal: ProjectAccountRefused, kept: Kept, access_id: str) -> ProjectAccountRefused:
        """What the agent hears. Many a refusal says that nothing was sent. That is true of this try; where the same call went out before
        and its answer got lost, the agent would believe it of the call. The record keeps why this try was refused."""
        if refusal.reason == "project_waits_for_owner" or not await self._went(kept, access_id):
            return refusal
        return ProjectAccountRefused(call_permit.ALREADY)

    async def _went(self, kept: Kept, access_id: str) -> bool:
        return await _answer(self._trace.went(access_id=access_id, invocation=kept.invocation), "project_account_trace_unavailable")

    async def _not_made(self, given: call_permit.Permit | None, number: str, access_id: str) -> None:
        """Nothing went out. With a permit, which never left this server, the record says so and gives the number back in one step:
        a second one could take it from the same call when it has come again meanwhile."""
        if not given:
            await self._frees(number, access_id)
        else:
            await _answer(self._trace.reported(name=given.row["use_id"], report=given.row["report"], became=call_permit.NOT_SENT,
                                               access_id=access_id), "project_account_trace_unavailable")

    async def _frees(self, number: str, access_id: str) -> None:
        """This call reached nobody, or was turned away at the door. Kept only when the record can't be written: then its number stays
        used, which asks for a look too many and never makes a call twice."""
        if number:
            try:
                await self._trace.frees(access_id=access_id, invocation=number)
            except Exception as exc:  # noqa: BLE001 - its kind only
                LOGGER.warning("[connection-hub.project-server-use] a call's number stays used: %s", type(exc).__name__)

    async def permit_report(self, *, access_id: str, client_id: str, said: Any) -> None:
        """What the person's machine says became of a call it had a permit for. Its word stands beside ours, never in its place."""
        said = call_permit.report_of(said)
        await self._agent(access_id, client_id)
        found = await _answer(self._trace.reported(name=said.id, report=call_permit.report_hash(said.report), became=said.became,
                                                   access_id=access_id), "project_account_trace_unavailable")
        if found is None:
            raise ProjectAccountRefused(call_permit.INVALID)
        row, first = found
        if not first:
            return
        loan = await _answer(self._loans.read(project_ref=row["project_ref"], loan_id=row["loan_id"]), "project_server_unavailable")
        if loan is not None and (said.status == 401 or said.became == call_permit.DONE):
            await self._keep_sign_in(loan, refused=said.status == 401)
            if said.status == 401 and self._lists is not None:
                try:
                    await self._lists.forget(await self._connector(loan), loan["incarnation"])   # as after a call from here (``_go``)
                except Exception as exc:  # noqa: BLE001 - the list ends by itself within the minute, and the report counts
                    LOGGER.warning("[connection-hub.project-servers] a list isn't forgotten: %s", type(exc).__name__)
        if row["waiting_id"] and self._waiting is not None:
            asked = await _answer(self._waiting.read(row["waiting_id"], owner=row["lender_subject"]), "project_waiting_unavailable")
            if asked is not None:
                await self._ended(row["waiting_id"], {call_permit.DONE: SENT, call_permit.UNKNOWN: UNKNOWN}.get(said.became, FAILED), asked)

    async def permit_calls_report(self, *, access_id: str, client_id: str, said: Any) -> dict[str, Any]:
        try:
            permit_id, report, calls = application_rights.read_calls(said)
        except ValueError:
            raise ProjectAccountRefused("project_permit_calls_report_invalid") from None
        await self._agent(access_id, client_id)
        if self._rights is None:
            raise ProjectAccountRefused("project_permit_calls_report_unavailable", retryable=True)
        result = await _answer(self._rights.report_calls(
            card=access_id, permit_id=permit_id, report_digest=call_permit.report_hash(report) if report else None, calls=calls,
            count_reported=self._count_reported,
        ), "project_permit_calls_report_unavailable")
        if result is None:
            raise ProjectAccountRefused("project_permit_calls_report_invalid")
        return result

    async def _decide_server(self, found: Any, loan: Mapping[str, Any], tool: str, digest: str, *,
                             makes: bool = False, shared_machine: bool = True) -> tuple[Any, Mapping[str, Any]]:
        """The server and the record as it counts for this call. ``makes``: ask which key the caller's own machine has."""
        if loan["ended_at"] is not None:
            raise ProjectAccountRefused("project_account_loan_ended")
        await self._owner_left_it_on(found.caller_card)
        if not is_platform(loan["connector_id"]):
            await self._project_lets_servers(found)
        places: dict[str, str] = {}
        if tool not in loan["tools"] and is_platform(loan["connector_id"]):   # no record names one that only gives a place for a file
            written = await _answer(self._connector(loan), "project_server_unavailable")
            places = self._platform.places(found.control_card, written, loan, [
                one for one in loan["tools"] if loan["own_agents"] or not kept_from_shared(written, one)])
            loan = {**loan, "tools": {**loan["tools"], **places}}
        if tool not in loan["tools"]:
            raise ProjectAccountRefused("project_server_tool_not_given")
        if not digest or loan["tools"][tool] != digest:
            raise ProjectAccountRefused("project_server_tool_changed")
        if is_platform(loan["connector_id"]):   # before the loan's own Card is touched
            written = await _answer(self._connector(loan), "project_server_unavailable")
            if tool not in places and tool not in self._platform.allowed_of(found.control_card, written, [tool]):
                raise ProjectAccountRefused("project_does_not_allow_this")
            if await _answer(self._platform.asks_each_time(found, written), "agent_card_unavailable"):
                raise ProjectAccountRefused("project_account_asks_each_time")
        connector = await self.server(loan)
        if isinstance(connector, PlatformConnector):   # it was asked just now
            loan = await self._platform.gone_over(loan, connector, self._loans)
            offered = {one.descriptor_digest for one in connector.tools if one.name == tool}
            if not offered or (tool not in places and (digest not in offered or not agreed(loan, connector.entry, tool))):
                raise ProjectAccountRefused("project_server_tool_changed")
            connector = files_as_agreed({**loan, **self._platform.files_too(found.control_card, connector)}, connector)
        caller = str(found.caller_card.grantor_subject or "")
        machine = (makes and not self._from_here and not isinstance(connector, PlatformConnector)
                   and self._goes_to_the_machine_of(caller, loan) and (shared_machine or caller == loan["lender_subject"]))
        role = await self._lender_still_may(loan, found.caller_card,
                                            service=await self._name(connector), own_agents=loan["own_agents"])
        most = most_of(connector, role.allowed_tools, role.without_asking)
        if most is not None and tool not in most and tool not in places:
            raise ProjectAccountRefused("project_tool_not_allowed")
        numbers = ADDED_AT_THE_START if role.an_hour_default and not isinstance(connector, PlatformConnector) else role.an_hour
        server_only = role.server_only and not isinstance(connector, PlatformConnector)
        machine = machine and not server_only
        return connector, {**loan, "tools": {**loan["tools"], **places}, "without_asking": role.without_asking,
                           "server_only": server_only, "server_traffic_left": role.server_traffic_left,
                           "without_asking_removed": role.removed_ticks, "most": most,
                           "an_hour": numbers,
                           "agent": role.agent if machine else "",
                           "machine_key": role.machine_key if machine else "",
                           "machine_label": role.machine_label if machine else "",
                           "rights_changes_ready": machine and role.rights_changes_ready}

    async def _name(self, connector: Any) -> str:
        return ServiceNames(await self._secret()).of(connector)

    async def _project_lets_servers(self, found: Any) -> None:
        control = found.control_card
        if control_has_union(control):
            raise ProjectAccountRefused("project_account_not_with_either_one")
        if dict(control.properties or {}).get(EXTERNAL_MCP_FAMILY_PROPERTY) != FAMILY_ON:
            raise ProjectAccountRefused("project_does_not_allow_this")
        if await _answer(self._asks_each_time(found, RIGHT), "agent_card_unavailable"):
            raise ProjectAccountRefused("project_account_asks_each_time")

    async def _credential(self, loan: Mapping[str, Any]) -> Any:
        try:
            return await self._servers.resolve_credential(owner_subject=loan["lender_subject"],
                                                          connector_id=loan["connector_id"])
        except Exception as exc:  # noqa: BLE001 - its kind only
            raise _away(exc) from None


def _as_agreed(offered: Any, connector: PlatformConnector, loan: Mapping[str, Any]) -> Any:
    """What the server offers, where a tool that asks for another access than was agreed to counts as changed, like one with
    other words: it gets a fingerprint no record has."""
    places = {name for name, need in connector.entry.needs.items() if need.place}
    tools = tuple(replace(tool, descriptor_digest=place_digest(tool.name)) if tool.name in places else
                  tool if agreed(loan, connector.entry, tool.name) else
                  replace(tool, descriptor_digest=yes_digest(tool.descriptor_digest, connector.entry.said[tool.name]))
                  for tool in offered.tools)
    files = {name: need.shown_files for name, need in connector.entry.needs.items() if need.shown_files}
    return SimpleNamespace(tools=tools, shown_files=files, places=places,
                           descriptor_digest=canonical_digest({tool.name: tool.descriptor_digest for tool in tools}))


class WordsNeeded(ProjectAccountRefused):
    """The agent's program kept the arguments back, and this call can't be decided or made without them."""

    def __init__(self) -> None:
        super().__init__(call_permit.WORDS_NEEDED, retryable=True)


ONLY_DRAFTED = ("Not sent. You have read what others wrote, such as mail or a document, so this message is a draft in the mailbox. "
                "Its owner reads it there and sends it.")


def only_drafted(answer: Any) -> Any:
    """The answer to an agent that asked to send: first that nothing left, then what the tool for drafts said."""
    return answer if refused_in(answer) else {"ok": True, "error": None, "sent": False, "message": ONLY_DRAFTED, "draft": answer}


_NEWS: set[asyncio.Task[None]] = set()   # held until they are done: the loop alone keeps no task


def _said_no(answer: Any) -> bool:
    """Whether the service answered that it didn't do it, in our own servers' form or in the protocol's."""
    said = answer if isinstance(answer, Mapping) else {}
    return refused_in(answer) or any(said.get(name) is True for name in ("isError", "is_error"))


def refused_there(exc: Exception) -> int:
    """401 or 403 when the server itself refused, else 0. The connection leaves the status on its error."""
    status = getattr(exc, "status_code", None)
    return status if status in {401, 403} else 0


def refusal_there(exc: Exception) -> str:
    """The word for a call the server itself refused, or for a sign-in that is gone; "" for every other failure.

    A 403 may be about one tool or one thing it was asked for, so it sends nobody to sign in again.
    """
    if (refused_there(exc) == 401 or getattr(exc, "reason", "") in
            {"connector_credential_unavailable", "connector_oauth_reauthorization_required", APP_ENDED}):
        return "lender_must_sign_in_again"
    if getattr(exc, "lender", False):   # made with an app that somebody lent, and their own sign-in is lost
        return "project_server_app_needs_its_lender"
    return "project_server_refused_it" if refused_there(exc) == 403 else ""


def why_no_list(exc: Exception) -> str:
    """The word for a server that gave no list to show, or "" when it was only away or slow."""
    return refusal_there(exc) or (exc.reason if isinstance(exc, ProjectAccountRefused) and not exc.retryable else "")


def _for_this_agent(loan: Mapping[str, Any], found: Any) -> bool:
    """A record for the lender's own agents is theirs alone; the person behind an agent is its Card's."""
    return not loan["own_agents"] or (bool(loan["lender_subject"])
                                      and found.caller_card.grantor_subject == loan["lender_subject"])


def _away(exc: Exception) -> ProjectAccountRefused:
    if reason := refusal_there(exc):
        return ProjectAccountRefused(reason)
    return ProjectAccountRefused("project_server_unavailable", retryable=True)


__all__ = ["RIGHT", "UNASKED", "ProjectServerDoor", "ServerRule", "ServiceNames", "address_for_others", "same_service", "refusal_there", "refused_there", "sign_in_in"]
