"""The gateway's entry for the accounts a project may use: one provider beside outside servers and local services.

An agent's Card doesn't name these accounts, so the gateway adds the entry itself, for a Card of a project whose owner
has not switched them off. The list of tools allows nothing: each call is decided anew and written down by the door
(``project_account_use``) before an account is opened. What a call does with an account is a tool of its own.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol

from connection_hub.delegated_gateway import (
    AcceptedDescriptor, DelegatedResourceEntry, GatewayProviderContext, ProviderCallAdmission, ProviderCallResult,
    ProviderDescriptor, ProviderTool,
)
from connection_hub.delegated_credentials.cards.model import CARD_KIND_AUTOMATION
from connection_hub.delegated_gateway.models import canonical_digest

from .project_account_loan import call_name
from .project_account_use import ProjectAccountDoor, ProjectAccountRefused, project_of, switched_on

LOGGER = logging.getLogger("kdcube.connection_hub.project_account_tools")

KIND = "project_accounts"
RESOURCE = "connection-hub:project-accounts"
REVISION = "1"
LIST = "list_project_accounts"
CALL_SECONDS = 25.0   # for one whole call, however many accounts it tries
MOST_TRIED = 5
# A no about this one account, not about the agent, the document or the moment: another account may still open it.
_NEXT = frozenset({
    "document_not_found", "document_not_allowed", "lender_must_sign_in_again", "lender_must_allow_at_the_provider",
    "lender_no_longer_admin", "project_account_loan_ended", "project_account_paused", "project_account_unavailable"})

_SAY = {
    "project_account_choose": "The project has several accounts for this. Name one of them.",
    "project_account_none": "No account of this project may do this. An owner or admin of the project can allow one.",
    "project_accounts_off_for_this_agent": "The owner of this agent has switched the project's accounts off for it.",
    "agent_card_is_limited": "The owner of this agent has limited what it may do at this service.",
    "project_account_paused": "This account rests until the time named.",
    "lender_must_sign_in_again": "The person this account belongs to has to sign in to it again.",
    "lender_must_allow_at_the_provider": "The person this account belongs to has to allow this at the provider.",
}


class ToolRefused(Exception):
    """A tool's own no: a word for the agent, never the provider's message."""

    def __init__(self, reason: str, message: str = "", *, retryable: bool = False) -> None:
        super().__init__(reason)
        self.reason, self.message, self.retryable = reason, message, retryable


class ProjectAccountTool(Protocol):
    """One thing a call may do. It takes ``account`` beside the arguments of its own ``schema``.

    ``any_account``: without a name, each account is tried until one opens what was asked for. Only for reading a thing
    that is the same through whichever account; anything else needs the name.
    """

    name: str
    title: str
    description: str
    schema: Mapping[str, Any]
    provider_id: str
    right: str
    any_account: bool

    async def run(self, *, access_id: str, client_id: str, account: str, arguments: Mapping[str, Any]) -> dict[str, Any]: ...


class ProjectAccountTools:
    provider_id = KIND
    resource_kinds = frozenset({KIND})

    def __init__(self, *, door: ProjectAccountDoor, chosen: Callable[[Any], Awaitable[bool | None]],
                 accounts_of: Callable[[str], Any], tools: Sequence[ProjectAccountTool], counts_for: Callable[[str], bool],
                 seconds: float = CALL_SECONDS) -> None:
        self._door, self._chosen, self._accounts_of, self._seconds = door, chosen, accounts_of, seconds
        self._counts_for = counts_for
        self._tools = {tool.name: tool for tool in tools}
        described = [(LIST, "List the project's accounts",
                      "The accounts this project may use: the name for a call (account), the service, the address and "
                      "what they may be used for.", {"type": "object", "properties": {}, "additionalProperties": False}),
                     *((tool.name, tool.title, tool.description, dict(tool.schema)) for tool in tools)]
        self._listed = tuple(
            ProviderTool(operation=name, title=title, description=text, input_schema=schema,
                         descriptor_digest=canonical_digest({"title": title, "description": text, "input": schema}))
            for name, title, text, schema in described)
        self._digests = {tool.operation: tool.descriptor_digest for tool in self._listed}
        self._digest = canonical_digest(self._digests)

    async def entry_for(self, card: Any) -> DelegatedResourceEntry | None:
        # This view of a Card names no kind; the door, which knows it, decides again at each call.
        if not self._counts_for(project_of(card)) or not switched_on(card_kind=CARD_KIND_AUTOMATION, source=card.source,
                                                                   chosen=await self._chosen(card)):
            return None
        return DelegatedResourceEntry(
            resource_id=RESOURCE, kind=KIND, provider_id=KIND, display_label="Accounts of the project",
            endpoint_relation="connection_hub_project_accounts",
            grants=tuple(sorted({tool.right for tool in self._tools.values()})), operations=tuple(self._digests),
            accepted_descriptor=AcceptedDescriptor(revision=REVISION, digest=self._digest,
                                                   operation_digests=self._digests),
            identity_scope=card.identity_scope)

    async def current_descriptor(self, context: GatewayProviderContext) -> ProviderDescriptor:
        return ProviderDescriptor(resource_id=context.resource.resource_id, revision=REVISION, digest=self._digest,
                                  operation_digests=self._digests)

    async def list_tools(self, context: GatewayProviderContext) -> Sequence[ProviderTool]:
        return self._listed

    async def admit_call(self, context: GatewayProviderContext, *, operation: str, arguments: Mapping[str, Any],
                         invocation_id: str) -> ProviderCallAdmission:
        """The door decides when the call is made: a refusal must name its reason and stand in the trace."""
        return ProviderCallAdmission(allowed=operation in self._digests)

    async def call_tool(self, context: GatewayProviderContext, *, operation: str, arguments: Mapping[str, Any],
                        invocation_id: str) -> ProviderCallResult:
        who = {"access_id": context.card.access_id, "client_id": context.caller.client_id}
        try:
            async with asyncio.timeout(self._seconds):
                return ProviderCallResult.from_value({"ok": True, **await self._call(who, operation, dict(arguments))})
        except ProjectAccountRefused as exc:
            return _refused(exc.reason, retryable=exc.retryable,
                            **({"paused_until": exc.paused_until} if exc.paused_until else {}))
        except ToolRefused as exc:
            return _refused(exc.reason, message=exc.message, retryable=exc.retryable)
        except TimeoutError:
            return _refused("project_account_too_slow", message="The provider took too long.", retryable=True)
        except Exception as exc:  # noqa: BLE001 - the cause may hold an address or a key, so only its kind is logged
            LOGGER.warning("[connection-hub.project-account-tools] not available: %s", type(exc).__name__)
            return _refused("project_accounts_unavailable", retryable=True)

    async def _call(self, who: Mapping[str, str], operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if operation == LIST:
            if arguments:
                raise ToolRefused("project_account_call_invalid")
            return {"accounts": await self._accounts(who, self._tools.values())}
        tool = self._tools[operation]
        account = arguments.pop("account", "")
        known, needed = set(tool.schema["properties"]) - {"account"}, set(tool.schema.get("required") or ())
        if (not isinstance(account, str) or not needed <= set(arguments) <= known
                or any(not isinstance(value, str) for value in arguments.values())):
            raise ToolRefused("project_account_call_invalid")
        if not account:
            choices = await self._accounts(who, (tool,))
            if not choices:
                raise ToolRefused("project_account_none", _SAY["project_account_none"])
            if len(choices) > 1:
                if tool.any_account:
                    return await self._first_that_opens(who, tool, choices, arguments)
                raise ToolRefused("project_account_choose", _SAY["project_account_choose"] + " " + _named(choices))
            account = choices[0]["account"]
        return {"account": account, **await tool.run(**who, account=account, arguments=arguments)}

    async def _first_that_opens(self, who: Mapping[str, str], tool: ProjectAccountTool, choices: list[dict[str, Any]],
                                arguments: dict[str, Any]) -> dict[str, Any]:
        """One account after another, each decided and written down as a call of its own."""
        choices = sorted(choices, key=lambda one: one["state"] != "active")
        again = False
        for one in choices[:MOST_TRIED]:
            try:
                return {"account": one["account"], **await tool.run(**who, account=one["account"], arguments=dict(arguments))}
            except (ProjectAccountRefused, ToolRefused) as refusal:
                if refusal.reason not in _NEXT:
                    raise
                again = again or refusal.retryable
        if len(choices) > MOST_TRIED:
            raise ToolRefused("project_account_choose", f"The first {MOST_TRIED} accounts don't open it. Name one of the "
                                                        "others: " + _named(choices[MOST_TRIED:]))
        raise ToolRefused("document_not_found", "No account of this project opens it. It can be shared with one of them: "
                          + _named(choices), retryable=again)

    async def _accounts(self, who: Mapping[str, str], tools: Any) -> list[dict[str, Any]]:
        """Only this Card's own project's records: service, address and rights. Nothing else of the person's."""
        found: dict[str, tuple[dict[str, Any], list[str]]] = {}
        for tool in tools:
            for loan in await self._door.choices(**who, right=tool.right):
                if loan["provider_id"] == tool.provider_id:
                    found.setdefault(loan["loan_id"], (loan, []))[1].append(tool.right)
        shown = []
        for loan, rights in found.values():
            account = await self._accounts_of(loan["lender_subject"]).get_account(loan["account_id"])
            shown.append({"account": call_name(loan["loan_id"]), "service": loan["provider_id"],
                          "address": (account.email or account.workspace or "") if account is not None else "",
                          "may": sorted(set(rights)),
                          "state": "active" if account is not None and account.connected else "sign_in_needed"})
        return shown


def _named(choices: Sequence[Mapping[str, Any]]) -> str:
    return ", ".join(f"{one['account']} ({one['address']})" for one in choices)


def _refused(reason: str, *, message: str = "", retryable: bool = False, **details: Any) -> ProviderCallResult:
    said = message or _SAY.get(reason, "")
    return ProviderCallResult(structured_content={
        "ok": False, "error": reason, "reason": reason, "retryable": retryable,
        **({"message": said} if said else {}), **details}, is_error=True)


__all__ = ["KIND", "LIST", "RESOURCE", "ProjectAccountTool", "ProjectAccountTools", "ToolRefused"]
