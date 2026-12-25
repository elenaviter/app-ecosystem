# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The gateway's entries for the outside MCP servers a project may use: one for each server, with the tools allowed there.

An agent's Card names none of them, so the gateway adds them itself, as it does for accounts (``project_account_tools``).
A tool stands in the list only while the server has it in exactly the version the lender allowed. The list allows
nothing: the door (``project_server_use``) decides each call anew.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from connection_hub.delegated_gateway import (
    AcceptedDescriptor, DelegatedGatewayError, DelegatedResourceEntry, GatewayProviderContext, ProviderCallAdmission,
    ProviderCallResult, ProviderDescriptor, ProviderTool,
)
from connection_hub.delegated_gateway.models import canonical_digest

from .project_account_use import ProjectAccountRefused, project_of
from .project_server_use import RIGHT, ProjectServerDoor, sign_in_ended

LOGGER = logging.getLogger("kdcube.connection_hub.project_server_tools")

KIND = "project_servers"
RESOURCE = "connection-hub:project-server:"
LIST_SECONDS = 6.0    # for one server's tools: a slow one is left out of the list, the others stay
CALL_SECONDS = 25.0   # for one whole call

_SAY = {
    "project_accounts_off_for_this_agent": "The owner of this agent has switched the project's accounts off for it.",
    "project_accounts_off": "Outside servers aren't switched on for this project.",
    "project_does_not_allow_this": "The project has switched outside servers off.",
    "project_account_loan_ended": "This server is no longer used in the project.",
    "project_server_tool_not_given": "An owner or admin of the project hasn't allowed this tool.",
    "project_server_tool_changed": "The server has changed this tool. The person it belongs to has to look at it first.",
    "project_server_switched_off": "The person this server belongs to has switched it off.",
    "project_server_answer_holds_the_sign_in": "The answer held a sign-in, so it isn't passed on.",
    "project_account_paused": "This server rests until the time named.",
    "lender_must_sign_in_again": "The person this server belongs to has to sign in to it again.",
    "lender_must_allow_again": "The person this server belongs to signed in to it anew and has to allow it here again.",
    "lender_no_longer_admin": "The person this server belongs to is no longer owner or admin of the project.",
}


class ProjectServerTools:
    """Made for one request: what a server said about its tools is asked once in it."""

    provider_id = KIND
    resource_kinds = frozenset({KIND})

    def __init__(self, *, door: ProjectServerDoor, list_seconds: float = LIST_SECONDS,
                 call_seconds: float = CALL_SECONDS) -> None:
        self._door, self._list_seconds, self._call_seconds = door, list_seconds, call_seconds
        self._loans: dict[str, Mapping[str, Any]] = {}
        self._asked: dict[str, asyncio.Task[Any]] = {}

    async def entries_for(self, card: Any) -> tuple[DelegatedResourceEntry, ...]:
        project_ref = project_of(card)
        if not project_ref:
            return ()
        try:
            loans = await self._door.open_servers(access_id=card.access_id, client_id=card.client_id,
                                                  project_ref=project_ref)
        except ProjectAccountRefused as refusal:
            if refusal.retryable:
                raise
            return ()
        self._loans = {f"{RESOURCE}{loan['loan_id']}": loan for loan in loans}
        return tuple(self._entry(name, loan, card) for name, loan in self._loans.items())

    @staticmethod
    def _entry(name: str, loan: Mapping[str, Any], card: Any) -> DelegatedResourceEntry:
        return DelegatedResourceEntry(
            resource_id=name, kind=KIND, provider_id=KIND, display_label="Server of the project",
            endpoint_relation="connection_hub_project_server", grants=(RIGHT,), operations=tuple(loan["tools"]),
            accepted_descriptor=AcceptedDescriptor(revision=str(loan["revision"]), digest=canonical_digest(loan["tools"]),
                                                   operation_digests=dict(loan["tools"])),
            identity_scope=card.identity_scope)

    async def current_descriptor(self, context: GatewayProviderContext) -> ProviderDescriptor:
        """Asked before every call. A refusal that lasts keeps its reason; any other error is "try again" to the gateway."""
        try:
            _label, found = await self._offered(context.resource.resource_id)
        except ProjectAccountRefused as refusal:
            if refusal.retryable:
                raise
            raise DelegatedGatewayError(refusal.reason, resource_id=context.resource.resource_id) from None
        return ProviderDescriptor(
            resource_id=context.resource.resource_id, revision="live", digest=found.descriptor_digest,
            operation_digests={tool.name: tool.descriptor_digest for tool in found.tools})

    async def list_tools(self, context: GatewayProviderContext) -> Sequence[ProviderTool]:
        label, found = await self._offered(context.resource.resource_id)
        # Of the server's own words only those the fingerprint covers are shown: another could change without anybody
        # looking. The title is the name its owner gave the server; the list passes it on (``surfaces``).
        return tuple(ProviderTool(operation=tool.name, title=label, description=tool.description,
                                  input_schema=tool.input_schema, output_schema=tool.output_schema,
                                  descriptor_digest=tool.descriptor_digest)
                     for tool in found.tools if tool.name in context.resource.operations)

    async def admit_call(self, context: GatewayProviderContext, *, operation: str, arguments: Mapping[str, Any],
                         invocation_id: str) -> ProviderCallAdmission:
        """The door decides when the call is made: a refusal must name its reason and stand in the trace."""
        return ProviderCallAdmission(allowed=operation in context.resource.operations)

    async def call_tool(self, context: GatewayProviderContext, *, operation: str, arguments: Mapping[str, Any],
                        invocation_id: str) -> ProviderCallResult:
        name = context.resource.resource_id
        try:
            async with asyncio.timeout(self._call_seconds):
                _label, found = await self._offered(name)
                digest = next((tool.descriptor_digest for tool in found.tools if tool.name == operation), "")
                return ProviderCallResult.from_value(await self._door.call(
                    access_id=context.card.access_id, client_id=context.caller.client_id,
                    loan_id=name.removeprefix(RESOURCE), tool=operation, digest=digest, arguments=arguments))
        except ProjectAccountRefused as exc:
            return _refused(exc.reason, retryable=exc.retryable,
                            **({"paused_until": exc.paused_until} if exc.paused_until else {}))
        except TimeoutError:
            # not "try again": what the server did with the call is not known
            return _refused("project_server_too_slow", message="The server took too long. It may have done it all the same.")
        except Exception as exc:  # noqa: BLE001 - the cause may hold an address or a key, so only its kind is logged
            LOGGER.warning("[connection-hub.project-server-tools] a call failed: %s", type(exc).__name__)
            if sign_in_ended(exc):
                return _refused("lender_must_sign_in_again")
            return _refused("project_server_unavailable",
                            message="The server gave no answer that can be used. It may have done it all the same.")

    async def _offered(self, name: str) -> tuple[str, Any]:
        """The server's name and what it offers now. When a second one is asked for, it is a list: the rest is asked at once."""
        if name not in self._asked:
            for one in (self._loans if self._asked else (name,)):
                if one not in self._asked:
                    self._asked[one] = asyncio.create_task(self._ask(one))
        found = await asyncio.shield(self._asked[name])
        if isinstance(found, ProjectAccountRefused):
            raise found
        return found

    async def _ask(self, name: str) -> Any:
        """The server's tools or the refusal, never an error: nobody may be waiting for it any more."""
        try:
            async with asyncio.timeout(self._list_seconds):
                return await self._door.tools_of(self._loans[name])
        except ProjectAccountRefused as refusal:
            return refusal
        except Exception as exc:  # noqa: BLE001 - its kind only
            LOGGER.warning("[connection-hub.project-server-tools] a server's tools can't be read: %s", type(exc).__name__)
            if sign_in_ended(exc):
                return ProjectAccountRefused("lender_must_sign_in_again")
            return ProjectAccountRefused("project_server_unavailable", retryable=True)


# Not marked as the gateway's own refusal, as an account's is: the server's own answer stands in the same place and could copy
# the mark, so no client may learn to trust it here.
def _refused(reason: str, *, message: str = "", retryable: bool = False, **details: Any) -> ProviderCallResult:
    said = message or _SAY.get(reason, "")
    return ProviderCallResult(structured_content={
        "ok": False, "error": reason, "reason": reason, "retryable": retryable,
        **({"message": said} if said else {}), **details}, is_error=True)


__all__ = ["KIND", "RESOURCE", "ProjectServerTools"]
