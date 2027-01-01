"""The gateway's entry for the accounts a project may use: one provider beside outside servers and local services.

An agent's Card doesn't name these accounts, so the gateway adds the entry itself, for a Card of a project whose owner
has not switched them off. The list of tools allows nothing: each call is decided anew and written down by the door
(``project_account_use``) before an account is opened. What a call does with an account is a tool of its own.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Protocol

from connection_hub.delegated_gateway import (
    AcceptedDescriptor, DelegatedResourceEntry, GatewayProviderContext, ProviderCallAdmission, ProviderCallResult,
    ProviderDescriptor, ProviderTool,
)
from connection_hub.delegated_credentials.cards.model import CARD_KIND_AUTOMATION
from connection_hub.delegated_gateway.models import canonical_digest

from . import call_fields
from .project_account_loan import call_name
from .project_account_use import MAIL_READ, ProjectAccountDoor, ProjectAccountRefused, project_of, switched_on

LOGGER = logging.getLogger("kdcube.connection_hub.project_account_tools")

KIND = "project_accounts"
RESOURCE = "connection-hub:project-accounts"
REVISION = "1"
LIST = "list_project_accounts"
_LIST_FIELDS = {"type": "object", "properties": {}, "additionalProperties": False}
CALL_SECONDS = 25.0   # for one whole call
#: A project that never allowed an account has no such right yet: for an agent that asks for the list that is "none", not a no.
NONE_YET = "project_does_not_allow_this"
HIDDEN_FROM_LIST = {"agent_card_is_limited", "project_account_asks_each_time", "project_account_right_not_offered"}

_SAY = {
    "project_account_went_over": "The project has this as a service of its own now. Read your list of tools again. If it isn't there, "
                                 "the project shares another account or has switched it off.",
    "project_account_choose": "The project has several accounts for this. Name one of them.",
    "project_account_none": "No account of this project may do this. An owner or admin of the project can allow one.",
    "project_accounts_off_for_this_agent": "The owner of this agent has switched the project's accounts off for it.",
    "agent_card_is_limited": "The owner of this agent has limited what it may do at this service.",
    "agent_suspended": "This agent's person has suspended it. Nothing was done. It works again once they restore it.",
    "project_account_paused": "This account rests until the time named.",
    "lender_must_sign_in_again": "The person this account belongs to has to sign in to it again.",
    "lender_must_allow_again": "The person this account belongs to connected it anew and has to allow it here again.",
    "lender_must_allow_at_the_provider": "The person this account belongs to has to allow this at the provider.",
}


class ToolRefused(Exception):
    """A tool's own no: a word for the agent, never the provider's message."""

    def __init__(self, reason: str, message: str = "", *, retryable: bool = False) -> None:
        super().__init__(reason)
        self.reason, self.message, self.retryable = reason, message, retryable


class ProjectAccountTool(Protocol):
    """One thing a call may do. It takes ``account`` beside the arguments of its own ``schema``."""

    name: str
    title: str
    description: str
    schema: Mapping[str, Any]
    provider_ids: frozenset[str]
    right: str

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
                      "what they may be used for.", _LIST_FIELDS),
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
        except call_fields.FieldsWrong as exc:
            return replace(_refused(exc.reason, message=exc.said), own_refusal=exc.details)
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
            call_fields.check(_LIST_FIELDS, arguments, strict=True)
            return {"accounts": await self._accounts(who, self._tools.values(), listing=True)}
        tool = self._tools[operation]
        # A call without an account isn't wrong: below it hears which accounts there are.
        call_fields.check({**tool.schema, "required": [name for name in tool.schema.get("required") or () if name != "account"]},
                          arguments, strict=True)
        account = arguments.pop("account", "")
        needed = set(tool.schema.get("required") or ())
        if any(not isinstance(value, str) for value in (account, *arguments.values())):   # a tool may leave a kind open; none takes more than text
            raise ToolRefused("project_account_call_invalid")
        if not account or ("account" in needed and not account.strip()):
            choices = await self._accounts(who, (tool,))
            if not choices:
                raise ToolRefused("project_account_none", _SAY["project_account_none"])
            if "account" in needed or len(choices) > 1:
                raise ToolRefused("project_account_choose", "Name an account. Accounts available for this call: " + ", ".join(
                    f"{one['account']} ({one['address']})" for one in choices))
            account = choices[0]["account"]
        return {"account": account, **await tool.run(**who, account=account, arguments=arguments)}

    async def _accounts(self, who: Mapping[str, str], tools: Any, *, listing: bool = False) -> list[dict[str, Any]]:
        """Only this Card's own project's records: service, address and rights. Nothing else of the person's."""
        found: dict[str, tuple[dict[str, Any], list[str]]] = {}
        providers_by_right: dict[str, set[str]] = {}
        for tool in tools:
            providers_by_right.setdefault(tool.right, set()).update(tool.provider_ids)
        partial_list = listing and MAIL_READ in providers_by_right
        refused = None
        for right, providers in providers_by_right.items():
            try:
                loans = await self._door.choices(**who, right=right)
            except ProjectAccountRefused as exc:
                if exc.reason == NONE_YET:
                    continue
                if partial_list and exc.reason in HIDDEN_FROM_LIST:
                    refused = refused or exc
                    continue
                raise
            for loan in loans:
                if loan["provider_id"] in providers:
                    found.setdefault(loan["loan_id"], (loan, []))[1].append(right)
        if not found and refused is not None:
            raise refused
        shown = []
        for loan, rights in found.values():
            account = await self._accounts_of(loan["lender_subject"]).get_account(loan["account_id"])
            mail = {"mail_access": "Personal", "mail_permissions": ["search", "read"]} if MAIL_READ in rights else {}
            shown.append({"account": call_name(loan["loan_id"]), "service": loan["provider_id"],
                          "address": (account.email or account.workspace or "") if account is not None else "",
                          "may": sorted(set(rights)),
                          "state": "active" if account is not None and account.connected else "sign_in_needed", **mail})
        return shown


#: The gateway's own name for a refusal (``delegated_gateway.models``). This app refuses here, no provider: a client that
#: hides what a provider says shows the reason then, so an agent can tell its person what to do.
GATEWAY_DENIED = "delegated_mcp_gateway_denied"


def _refused(reason: str, *, message: str = "", retryable: bool = False, **details: Any) -> ProviderCallResult:
    said = message or _SAY.get(reason, "")
    return ProviderCallResult(structured_content={
        "ok": False, "error": GATEWAY_DENIED, "code": reason, "reason": reason, "retryable": retryable,
        **({"message": said} if said else {}), **details}, is_error=True)


__all__ = ["KIND", "LIST", "RESOURCE", "ProjectAccountTool", "ProjectAccountTools", "ToolRefused"]
