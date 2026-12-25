# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""One call to an outside MCP server a project may use: decided anew each time, and written down before it is made.

What holds for an account of the project holds here (``project_account_use``): the agent's Card belongs to the project,
its owner has not switched the project's accounts off, and the application says the lender is an owner or admin in the
same term as at their yes. Beside that the project's own switch for outside MCP servers is on, the record names exactly
this tool in exactly this version, and the server is one that may be lent (``ServerRule``).

The server is called with the lender's sign-in. An answer that holds that sign-in is not passed on.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

from connection_hub.delegated_credentials.controls.effective import control_has_union
from connection_hub.delegated_credentials.controls.external_mcp_switch import EXTERNAL_MCP_FAMILY_PROPERTY, FAMILY_ON
from connection_hub.remote_mcp import AUTH_OAUTH, RemoteMCPOAuthCredential
from connection_hub.remote_mcp.models import AUTH_NONE, CONNECTOR_ACTIVE

from .project_account_loan import END_ACCOUNT
from .project_account_use import LenderRole, ProjectAccountDoor, ProjectAccountRefused, _answer
from .project_server_loan import incarnation_of

LOGGER = logging.getLogger("kdcube.connection_hub.project_server_use")

RIGHT = "outside_server_tool"   # the name of the right in the trace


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


def _sign_in_addresses(credential: Any) -> list[str]:
    signed_in = _oauth(credential)
    if signed_in is None:
        return []
    return [address for address in (signed_in.authorization_server, signed_in.token_endpoint, signed_in.revocation_endpoint,
                                    signed_in.resource) if address]


def sign_in_in(value: Any, credentials: Iterable[Any]) -> bool:
    """Whether an answer holds one of these sign-ins, as it is or in one of the usual codings.

    Whoever takes it apart first gets it through: this stops a server that echoes what it was sent, not a hostile one,
    which has the sign-in anyway.
    """
    needles: set[str] = set()
    for credential in credentials:
        if credential.mode == AUTH_NONE:
            continue
        signed_in = _oauth(credential)
        held = (signed_in.access_token, signed_in.refresh_token, signed_in.client_secret) if signed_in else (credential.value,)
        for secret in filter(None, (str(one).strip() for one in held)):
            bare = secret.split(" ", 1)[1] if secret.lower().startswith(("bearer ", "basic ")) else secret
            raw = bare.encode()
            needles.update((bare, quote(bare, safe=""), json.dumps(bare)[1:-1], base64.b64encode(raw).decode().rstrip("="),
                            base64.urlsafe_b64encode(raw).decode().rstrip("=")))
    if not needles:
        return False
    return any(needle in text for text in _texts(value) for needle in needles)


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

    def __init__(self, *, loans: Any, trace: Any, composition: Callable[[str, str], Awaitable[Any]],
                 lender_role: Callable[[str, str, str], Awaitable[LenderRole]],
                 chosen: Callable[[Any], Awaitable[bool | None]], asks_each_time: Callable[[Any], Awaitable[bool]],
                 servers: Any, rule: ServerRule, counts_for: Callable[[str], bool]) -> None:
        async def no_account(*_: Any) -> None:
            return None

        async def asks(found: Any, _right: str) -> bool:
            return await asks_each_time(found)
        super().__init__(loans=loans, trace=trace, composition=composition, lender_role=lender_role, account=no_account,
                         claim_of=lambda *_: "", chosen=chosen, asks_each_time=asks, counts_for=counts_for,
                         offered=frozenset())
        self._servers, self._rule = servers, rule

    async def open_servers(self, *, access_id: str, client_id: str, project_ref: str) -> list[dict[str, Any]]:
        """The records an agent of this project finds in its list. It opens none of them: ``call`` decides."""
        if not self._counts_for(project_ref):
            return []
        loans = await _answer(self._loans.open_in_project(project_ref), "project_server_unavailable")
        if not any(loan["tools"] for loan in loans):
            return []   # most projects have none: nothing more is read for them
        found, own_project = await self._agent(access_id, client_id)
        if own_project != project_ref:
            return []
        await self._owner_left_it_on(found.caller_card)
        await self._project_lets_servers(found)
        return [loan for loan in loans if loan["tools"]]

    async def server(self, loan: Mapping[str, Any]) -> Any:
        """The lender's server as it was chosen, or a refusal. It isn't called.

        One that isn't found ends nothing: a store that is away for a moment says the same. When its owner removes a
        server, its loans end before it does.
        """
        try:
            connector = await self._servers.get(owner_subject=loan["lender_subject"], connector_id=loan["connector_id"])
        except Exception as exc:  # noqa: BLE001 - its kind only
            raise _away(exc) from None
        if incarnation_of(connector) != loan["incarnation"]:
            await self._end(loan, END_ACCOUNT)
            raise ProjectAccountRefused("project_account_loan_ended")
        if connector.state != CONNECTOR_ACTIVE:
            raise ProjectAccountRefused("project_server_switched_off")
        self._rule.check(connector, await self._credential(loan))
        return connector

    async def tools_of(self, loan: Mapping[str, Any]) -> tuple[str, Any]:
        """The server's name as its owner wrote it, and what it offers at this moment."""
        async with self._sign_in_watched(loan):
            connector = await self.server(loan)
            return connector.label, await self._servers.observe(connector)

    @asynccontextmanager
    async def _sign_in_watched(self, loan: Mapping[str, Any]) -> AsyncIterator[None]:
        """Keeps on the record when the server stops taking the sign-in, and when it takes it again, for the project's page.

        Only the server's own 401 counts. A 403 may be about one tool, and a sign-in that couldn't be renewed may be a
        sign-in server that is busy: neither sends a person to sign in for nothing.
        """
        try:
            yield
        except Exception as exc:
            if _refused_there(exc) == 401:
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
                   arguments: Mapping[str, Any]) -> Any:
        """The server's answer, or ``ProjectAccountRefused``. ``digest`` is the tool's version the server has now."""
        found, project_ref = await self._agent(access_id, client_id)
        loan = await _answer(self._loans.read(project_ref=project_ref, loan_id=loan_id), "project_server_unavailable")
        if loan is None:   # also a record of another project: the caller learns nothing about it
            raise ProjectAccountRefused("project_account_loan_not_found")
        connector, refusal = None, None
        try:
            connector = await self._decide_server(found, loan, tool, digest)
        except ProjectAccountRefused as exc:
            refusal = exc
        # Written first. A call nobody could look up later is not made.
        await _answer(self._trace.write(loan=loan, access_id=access_id, client_id=client_id, right=RIGHT, operation=tool,
                                        refused=refusal.reason if refusal is not None else ""),
                      "project_account_trace_unavailable")
        if refusal is not None:
            raise refusal
        used = [await self._credential(loan)]
        async with self._sign_in_watched(loan):
            answer = await self._servers.call_tool(connector=connector, tool_name=tool, arguments=dict(arguments))
        used.append(await self._credential(loan))   # the call may have renewed it
        if sign_in_in(answer, used):
            raise ProjectAccountRefused("project_server_answer_holds_the_sign_in")
        return answer

    async def _decide_server(self, found: Any, loan: Mapping[str, Any], tool: str, digest: str) -> Any:
        if loan["ended_at"] is not None:
            raise ProjectAccountRefused("project_account_loan_ended")
        await self._owner_left_it_on(found.caller_card)
        await self._project_lets_servers(found)
        if tool not in loan["tools"]:
            raise ProjectAccountRefused("project_server_tool_not_given")
        if not digest or loan["tools"][tool] != digest:
            raise ProjectAccountRefused("project_server_tool_changed")
        await self._lender_still_may(loan, str(found.caller_card.grantor_subject or ""))
        return await self.server(loan)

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


def _refused_there(exc: Exception) -> int:
    """401 or 403 when the server itself refused, else 0. The connection leaves the status on its error."""
    status = getattr(exc, "status_code", None)
    return status if status in {401, 403} else 0


def sign_in_ended(exc: Exception) -> bool:
    """Whether the server doesn't take the lender's sign-in any more: it is gone, can't be renewed, or was refused there."""
    return (getattr(exc, "reason", "") in {"connector_credential_unavailable", "connector_oauth_reauthorization_required"}
            or _refused_there(exc) != 0)


def _away(exc: Exception) -> ProjectAccountRefused:
    if sign_in_ended(exc):
        return ProjectAccountRefused("lender_must_sign_in_again")
    return ProjectAccountRefused("project_server_unavailable", retryable=True)


__all__ = ["RIGHT", "ProjectServerDoor", "ServerRule", "sign_in_ended", "sign_in_in"]
