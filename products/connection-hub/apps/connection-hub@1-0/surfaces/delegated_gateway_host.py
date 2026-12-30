"""Production adapters for the hosted delegated MCP Gateway.

The portable Gateway owns routing and enforcement order. This module binds one
authenticated KDCube request to the exact live Card, durable invocation-policy
storage, the existing external connector service, and KDCube's trusted local
MCP bridge.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any
from urllib.parse import quote, urlencode

from connection_hub.delegated_credentials.cards.read_model import (
    CardResourceView,
)
from connection_hub.delegated_credentials.catalog.descriptors import accepted_from_server
from connection_hub.delegated_credentials.catalog.server_tools import read_server_tool
from connection_hub.delegated_credentials.credential_view import (
    DelegatedCredentialView,
)
from connection_hub.delegated_gateway.models import RESOURCE_ACTIVE, GatewayCallResult, canonical_digest
from connection_hub.delegated_gateway.service import DEFAULT_MAX_TOOLS, accepted_route_index
from connection_hub.delegated_gateway import (
    ACCESS_DESCRIBE_TOOL,
    DISCOVER_REQUESTABLE,
    DelegatedCardView,
    DelegatedGatewayError,
    DelegatedMCPGateway,
    DelegatedMCPProviderRegistry,
    GatewayAuditEvent,
    GatewayCaller,
    GatewayInvocationDecision,
    GatewayInvocationRequest,
    GatewayProviderContext,
    GatewayResourceMetadata,
    InvocationPolicyView,
    ProviderCallAdmission,
    ProviderCallResult,
    ProviderDescriptor,
    ProviderTool,
    RecoveryLink,
    RequestableResource,
    adapt_card_view,
    caller_profile_id_for_card,
)
from connection_hub.delegated_gateway.providers import (
    ExternalRemoteMCPProvider,
    ManagedKDCubeMCPProvider,
)
from connection_hub.invocation_policy import (
    SURFACE_OUTER,
    InvocationAuthority,
)
from connection_hub.delegated_gateway.providers.external_a2a import ExternalRemoteA2AProvider
from connection_hub.remote_a2a import connector_id_from_resource as a2a_connector_id_from_resource
from connection_hub.delegated_credentials.controls.project_mcp_family import ProjectFamilyPolicy
from connection_hub.delegated_gateway.models import RESOURCE_DISABLED
from connection_hub.remote_mcp import connector_id_from_resource

from ..services.outside_limits import WithinA2ALimits
from ..services.project_account_use import project_of
from ..services.project_servers import ProjectServersConfig
from ..services.upload_act_execution import UPLOAD_PHASE_TOOL


LOGGER = logging.getLogger("connection_hub.delegated_gateway.host")

_MANAGED_MCP_RESOURCE = re.compile(
    r"/api/integrations/bundles/[^/]+/[^/]+/"
    r"(?P<bundle>[^/]+)/(?P<route>public|operations)/mcp/"
    r"(?P<alias>[^/*?]+)"
)
_POLICY_REASON_MAP = {
    "delegated_invocation_outcome_pending": "delegated_invocation_in_progress",
    "delegated_invocation_policy_changing": "invocation_policy_denied",
    "delegated_invocation_policy_required": "invocation_policy_missing",
    "delegated_request_policy_required": "invocation_policy_missing",
}

ManagedDispatch = Callable[..., Awaitable[Any]]

#: A connector on the Card of a project's agent, where the application declared ``project_servers.agents_use_only_these``.
ONLY_THE_PROJECTS = "connector_not_allowed_in_project"
ONLY_THE_PROJECTS_SAYS = ("This connector must be allowed in the project before its agents can use it. Nothing was sent. "
                           "Its owner or an admin of the project can allow it there.")


@dataclass(frozen=True)
class ManagedSurfaceLocator:
    bundle_id: str
    endpoint_alias: str
    route: str


@dataclass(frozen=True)
class HostedGatewayBinding:
    gateway: DelegatedMCPGateway
    caller: GatewayCaller

    def resolve_caller(self, _request: Any) -> GatewayCaller:
        return self.caller


def managed_surface_locator(resource: str) -> ManagedSurfaceLocator | None:
    match = _MANAGED_MCP_RESOURCE.search(str(resource or ""))
    if match is None:
        return None
    return ManagedSurfaceLocator(
        bundle_id=match.group("bundle"),
        endpoint_alias=match.group("alias"),
        route=match.group("route"),
    )


def _card_settings_path(
    *, tenant: str, project: str, access_id: str, resource: str
) -> str:
    query = urlencode(
        {
            "tab": "delegated_by_kdcube",
            "manual_access_id": access_id,
            "resource": resource,
        }
    )
    return (
        "/api/integrations/bundles/"
        f"{quote(tenant, safe='')}/{quote(project, safe='')}/"
        f"connection-hub%401-0/widgets/connections_settings?{query}"
    )


def gateway_resource_metadata(
    resource: CardResourceView,
    *,
    tenant: str,
    project: str,
    access_id: str,
    left_to_the_project: bool = False,
) -> GatewayResourceMetadata:
    """Add non-secret routing facts that intentionally do not live on Card."""

    recovery_path = _card_settings_path(
        tenant=tenant,
        project=project,
        access_id=access_id,
        resource=resource.resource,
    )
    recovery = tuple(
        RecoveryLink(code=code, href=recovery_path)
        for code in (
            "delegated_invocation_limit_exhausted",
            "invocation_policy_missing",
            "operation_descriptor_changed",
            "resource_disabled",
        )
    )
    a2a_connector_id = a2a_connector_id_from_resource(resource.resource)
    if a2a_connector_id:
        return GatewayResourceMetadata(
            endpoint_relation="connection_hub_remote_a2a",
            recovery=recovery,
            provider_metadata={"gateway_compatible": True, "connector_id": a2a_connector_id},
        )
    connector_id = connector_id_from_resource(resource.resource)
    if connector_id:
        return GatewayResourceMetadata(
            endpoint_relation="connection_hub_remote_mcp_proxy",
            recovery=recovery,
            provider_metadata={
                "gateway_compatible": True,
                "connector_id": connector_id,
                "left_to_the_project": left_to_the_project,
            },
        )

    locator = managed_surface_locator(resource.resource)
    if locator is None:
        return GatewayResourceMetadata(
            endpoint_relation="not_mcp_compatible",
            recovery=recovery,
            provider_metadata={"gateway_compatible": False},
        )
    return GatewayResourceMetadata(
        endpoint_relation=(
            f"same_kdcube:{locator.bundle_id}:{locator.route}:mcp:"
            f"{locator.endpoint_alias}"
        ),
        recovery=recovery,
        provider_metadata={
            "gateway_compatible": True,
            "bundle_id": locator.bundle_id,
            "endpoint_alias": locator.endpoint_alias,
            "route": locator.route,
            "tools_from_server": resource.tools_from_server,
            "current_revision": resource.current_revision,
            "current_digest": resource.current_digest,
            "current_operation_digests": {
                operation.name: operation.current_digest
                for operation in resource.operations
                if operation.current_digest
            },
        },
    )


class HostedCardReader:
    def __init__(
        self,
        *,
        access_service: Any,
        grantor_subject: str,
        access_id: str,
        tenant: str,
        project: str,
        capabilities: Sequence[str] = (),
        project_accounts: Any = None,
        project_servers: Any = None,
        a2a_limits: WithinA2ALimits | None = None,
        only_the_projects: Callable[[str], bool] = lambda _project_ref: False,
    ) -> None:
        """``only_the_projects``: whether agents of this project use only the connectors it allows."""
        self._only_the_projects = only_the_projects
        self._project_accounts = project_accounts
        self._project_servers = project_servers
        self._a2a_limits = a2a_limits
        self._access_service = access_service
        self._grantor_subject = grantor_subject
        self._access_id = access_id
        self._tenant = tenant
        self._project = project
        self._capabilities = tuple(capabilities)

    async def read_current(self, caller: GatewayCaller) -> DelegatedCardView | None:
        if caller.access_id != self._access_id:
            return None
        card = await self._access_service.effective_card_for_access_id(
            grantor_subject=self._grantor_subject,
            access_id=self._access_id,
        )
        if card is None:
            return None
        if self._a2a_limits is not None:
            self._a2a_limits.project_ref = project_of(card)
        left_to_the_project = self._only_the_projects(project_of(card))
        view = adapt_card_view(
            card,
            metadata_for=lambda resource: gateway_resource_metadata(
                resource,
                tenant=self._tenant,
                project=self._project,
                access_id=self._access_id,
                left_to_the_project=left_to_the_project,
            ),
            capabilities=self._capabilities,
        )
        # The accounts its project may use stand on no Card: an entry of their own, decided at each call.
        # Can't that be read now, the agent keeps all its other tools; the door refuses these by itself.
        entry = None
        if self._project_accounts is not None:
            try:
                entry = await self._project_accounts.entry_for(card)
            except Exception as exc:  # noqa: BLE001 - only this entry is left out; its kind is logged
                LOGGER.warning("[delegated-gateway] the project's accounts can't be read: %s", type(exc).__name__)
        added = () if entry is None else (entry,)
        if self._project_servers is not None:   # the same for the outside servers its project may use, one entry each
            try:
                taken = sum(len(one.operations) for one in (*view.resources, *added) if one.state == RESOURCE_ACTIVE)
                added += await self._project_servers.entries_for(card, room=DEFAULT_MAX_TOOLS - 1 - taken)   # one describes the access
            except Exception as exc:  # noqa: BLE001 - only these entries are left out; its kind is logged
                LOGGER.warning("[delegated-gateway] the project's servers can't be read: %s", type(exc).__name__)
        return replace(view, resources=(*view.resources, *added)) if added else view


def _public_policy(policy: Any) -> InvocationPolicyView | None:
    if policy is None:
        return None
    return InvocationPolicyView(
        mode=str(policy.mode),
        state=str(policy.state),
        revision=int(policy.revision),
        remaining=policy.remaining,
    )


def _stored_provider_result(value: Any, *, is_error: bool) -> ProviderCallResult:
    if isinstance(value, Mapping) and {
        "structured_content",
        "content",
        "is_error",
    }.issubset(value):
        content = value.get("content")
        return ProviderCallResult(
            structured_content=value.get("structured_content"),
            content=tuple(content) if isinstance(content, list) else (),
            is_error=bool(value.get("is_error")),
        )
    return ProviderCallResult(structured_content=value, is_error=is_error)


WAITING_CALLS_TOOL = "connection_hub_waiting_calls"
PERMIT_REPORT_TOOL = "connection_hub_permit_report"
PERMIT_CALLS_REPORT_TOOL = "connection_hub_permit_calls_report"
#: A name of its own: an older version of this app knows no such tool and refuses, so a call without its arguments never goes out.
CALL_PERMIT_TOOL = "connection_hub_call_permit"


def _only_the_projects(connections: Mapping[str, Any]) -> Callable[[str], bool]:
    """Declared by the application whose projects these are; off without that. No other application's Card is touched."""
    declared = ProjectServersConfig.read(connections).agents_use_only_these
    prefix = ProjectFamilyPolicy.from_connections(connections).project_reference_prefix
    return lambda project_ref: declared and len(project_ref) > len(prefix) and project_ref.startswith(prefix)


async def why_left_to_the_project(*, view: DelegatedCredentialView, access_service: Any, connections: Mapping[str, Any]) -> str:
    """For the other door to the connectors on a Card (``remote_mcp_proxy``): why this caller uses none there now, or "".
    Where nothing is declared the Card isn't read. One that can't be read uses none, since it may be a project's."""
    if not ProjectServersConfig.read(connections).agents_use_only_these:
        return ""
    try:
        card = await access_service.effective_card_for_access_id(
            grantor_subject=view.grantor_user_id, access_id=view.registry_access_id)
    except Exception as exc:  # noqa: BLE001 - its kind only
        LOGGER.warning("[delegated-gateway] whose agent asks can't be read: %s", type(exc).__name__)
        card = None
    if card is None or card.client_id != view.client_id:
        return "card_authority_unavailable"
    return ONLY_THE_PROJECTS if _only_the_projects(connections)(project_of(card)) else ""


class OwnConnectors(ExternalRemoteMCPProvider):
    """The connectors on the Card itself. Those left to the project are unavailable, and their service isn't asked anything."""

    async def current_descriptor(self, context: GatewayProviderContext) -> ProviderDescriptor:
        if not context.resource.provider_metadata.get("left_to_the_project"):
            return await super().current_descriptor(context)
        accepted = context.resource.accepted_descriptor
        return ProviderDescriptor(resource_id=context.resource.resource_id, revision=accepted.revision, digest=accepted.digest,
                                  operation_digests={}, state=RESOURCE_DISABLED, unavailable_reason=ONLY_THE_PROJECTS)

    async def list_tools(self, context: GatewayProviderContext) -> Sequence[ProviderTool]:
        return () if context.resource.provider_metadata.get("left_to_the_project") else await super().list_tools(context)


class HostedGateway(DelegatedMCPGateway):
    """The gateway, whose description of the caller's access also names the services its project uses."""

    def __init__(self, *, project_servers: Any = None, one_call: Any = None,
                 a2a_limits: WithinA2ALimits | None = None, **parts: Any) -> None:
        """``one_call``: runs a whole call under one place (``services.outside_limits``), if it goes to a person's outside service."""
        super().__init__(**parts)
        self._project_servers, self._one_call = project_servers, one_call
        self._a2a_limits = a2a_limits

    @staticmethod
    def _denial(reason: str, *where: Any, **more: Any) -> DelegatedGatewayError:
        refusal = DelegatedMCPGateway._denial(reason, *where, **more)
        if reason == ONLY_THE_PROJECTS:
            refusal.recovery = {"message": ONLY_THE_PROJECTS_SAYS}
        return refusal

    async def _with_services(self, access: Any) -> Any:
        if self._project_servers is None:
            return access
        try:
            services = await self._project_servers.services()
        except Exception as exc:  # noqa: BLE001 - only this part is left out; its kind is logged
            LOGGER.warning("[delegated-gateway] the project's services can't be named: %s", type(exc).__name__)
            services = None
        return access if services is None else {**access, "project_services": services}

    async def describe_access(self, caller: GatewayCaller, *, include_requestable: bool = False) -> dict[str, Any]:
        return await self._with_services(await super().describe_access(caller, include_requestable=include_requestable))

    async def list_tools_for_call(self, caller: GatewayCaller) -> Any:
        """Register project tool names from their accepted descriptors. Dispatch checks them live."""
        if self._project_servers is None:
            return await self.list_tools(caller)
        self._project_servers.preparing_call = True
        try:
            return await self.list_tools(caller)
        finally:
            self._project_servers.preparing_call = False

    def keep(self, *, keeps: bool, candidate: str, waiting_id: str, beside: Any = None) -> None:
        """Beside the call this gateway was made for: what its caller keeps of it, and whose yes it brings."""
        if self._project_servers is not None:
            self._project_servers.kept = replace(self._project_servers.kept, keeps=keeps, candidate=candidate, waiting_id=waiting_id,
                                                 beside=beside)

    def machine_calls(self, route: Any) -> bool:
        return self._project_servers is not None and route.resource_kind == "project_servers" and self._project_servers.machine_calls(route.resource_id)

    @property
    def machine_call_capabilities(self) -> tuple[str, ...]:
        return getattr(self._project_servers, "machine_call_capabilities", ())

    async def _permit_asked(self, caller: GatewayCaller, arguments: Any) -> dict[str, Any] | None:
        """The call for which the agent's program wants a permit, judged from here on like the call itself. None: this server makes
        such calls, or it isn't one the caller has; it is told so before anything goes anywhere."""
        if not isinstance(arguments, Mapping) or not {"name", "call"} <= set(arguments) <= {"name", "call", "arguments", "client_capabilities"}:
            return None
        card = await self._current_card(caller, require_active=True)
        route = accepted_route_index(card, self._providers).resolve(str(arguments["name"] or "").strip())
        if route is None or route.resource_kind != "project_servers" or not self._project_servers.makes(arguments):
            return None
        return {"tool_name": str(arguments["name"]).strip(), "arguments": arguments.get("arguments", {})}

    async def _for_its_program(self, tool: str, caller: GatewayCaller, arguments: Any) -> GatewayCallResult:
        """Neither is in an agent's list of tools: its program asks, for the calls it keeps or made itself."""
        arguments = arguments if isinstance(arguments, Mapping) else {}
        try:
            card = await self._current_card(caller, require_active=True)
        except DelegatedGatewayError as refusal:
            if tool == UPLOAD_PHASE_TOOL and refusal.reason in ("card_revoked", "card_not_found"):
                try:
                    await self._project_servers.close_withdrawn_upload(
                        access_id=caller.access_id, client_id=caller.client_id, arguments=arguments)
                except Exception as exc:  # noqa: BLE001 - never replace the refusal or log request values
                    LOGGER.warning("[delegated-gateway] withdrawn upload cleanup: %s", type(exc).__name__)
            raise
        if tool == UPLOAD_PHASE_TOOL:
            result = await self._project_servers.upload_phase(card=card, client_id=caller.client_id, arguments=arguments,
                                                              routes=accepted_route_index(card, self._providers))
        else:
            method = {
                WAITING_CALLS_TOOL: "waiting_calls",
                PERMIT_REPORT_TOOL: "permit_report",
                PERMIT_CALLS_REPORT_TOOL: "permit_calls_report",
            }[tool]
            report = getattr(self._project_servers, method)
            result = await report(access_id=card.access_id, client_id=caller.client_id, arguments=arguments)
        return GatewayCallResult(
            result=result,
            access_id=card.access_id, card_revision=card.card_revision, resource_id="connection-hub:caller-self",
            resource_kind="gateway_meta", operation=tool, tool_name=tool, invocation_id="",
            provider_id="gateway", descriptor_revision="gateway-v1", descriptor_digest=canonical_digest(tool))

    async def call_tool(self, caller: GatewayCaller, *, tool_name: str, **asked: Any) -> Any:
        if self._project_servers is not None and (own := str(tool_name or "").strip()) in (
            WAITING_CALLS_TOOL, PERMIT_REPORT_TOOL, PERMIT_CALLS_REPORT_TOOL, UPLOAD_PHASE_TOOL,
        ):
            return await self._for_its_program(own, caller, asked.get("arguments"))
        if self._project_servers is not None and own == CALL_PERMIT_TOOL:
            if (wanted := await self._permit_asked(caller, asked.get("arguments"))) is None:
                raise DelegatedGatewayError("project_call_permit_invalid", tool_name=CALL_PERMIT_TOOL)
            tool_name, asked = wanted["tool_name"], {**asked, "arguments": wanted["arguments"]}

        def work() -> Any:
            return super(HostedGateway, self).call_tool(caller, tool_name=tool_name, **asked)

        def busy(code: str, message: str) -> Exception:
            return DelegatedGatewayError(code, tool_name=tool_name, retryable=True, recovery={"message": message})

        async def limited() -> Any:
            return await (work() if self._one_call is None else self._one_call(work, busy))

        async def run() -> Any:
            return await (limited() if self._a2a_limits is None else self._a2a_limits.one_call(limited, busy))

        if self._project_servers is not None and str(tool_name or "").strip() != ACCESS_DESCRIBE_TOOL:
            async with self._project_servers.hold_call_place(lambda: tuple(self._background)):
                try:
                    answer = await run()
                except DelegatedGatewayError as denied:
                    if denied.reason in ("tool_not_in_current_card", "operation_descriptor_changed"):
                        message = await self._project_servers.explain_upload_refusal(
                            denied.access_id, caller.client_id, denied.tool_name, asked.get("arguments"))
                        if message:
                            raise DelegatedGatewayError(
                                "project_server_tool_changed", resource_id=denied.resource_id, operation=denied.operation,
                                tool_name=denied.tool_name, access_id=denied.access_id, card_revision=denied.card_revision,
                                invocation_id=denied.invocation_id, recovery={**denied.recovery, "message": message},
                            ) from None
                    raise
        else:
            answer = await run()
        if (answer.operation != ACCESS_DESCRIBE_TOOL or answer.resource_kind != "gateway_meta"
                or (isinstance(asked.get("arguments"), Mapping) and "for_tool" in asked["arguments"])):
            return answer
        return replace(answer, result=ProviderCallResult.from_value(
            await self._with_services(answer.result.structured_content)))


class HostedInvocationPolicy:
    def __init__(self, service: Any, *, decided_by_provider: Sequence[str] = ()) -> None:
        self._service = service
        self._decided_by_provider = frozenset(decided_by_provider)   # these kinds keep no policy on the Card

    @staticmethod
    def _authority(request: GatewayInvocationRequest) -> InvocationAuthority:
        return InvocationAuthority(
            access_id=request.card.access_id,
            resource=request.resource.resource_id,
            surface=SURFACE_OUTER,
            operation=request.operation,
        )

    async def begin(
        self, request: GatewayInvocationRequest
    ) -> GatewayInvocationDecision:
        if request.resource.kind in self._decided_by_provider:
            return GatewayInvocationDecision(dispatch=True)
        expected = request.resource.invocation_policies.get(request.operation)
        if expected is None:
            return GatewayInvocationDecision(
                dispatch=False,
                reason="invocation_policy_missing",
            )
        authority = self._authority(request)
        current = await self._service.get(
            owner_subject=request.card.grantor_subject,
            authority=authority,
        )
        if current is None:
            return GatewayInvocationDecision(
                dispatch=False,
                reason="invocation_policy_missing",
            )
        decision = await self._service.begin(
            owner_subject=request.card.grantor_subject,
            authority=authority,
            invocation_id=request.invocation_id,
            request_digest=request.request_digest,
            card_revision=request.card.card_revision,
            authority_revision=request.authority_revision,
        )
        result = None
        if decision.replay and decision.invocation is not None:
            result = _stored_provider_result(
                decision.result,
                is_error=decision.result_is_error,
            )
        reason = _POLICY_REASON_MAP.get(decision.reason, decision.reason)
        return GatewayInvocationDecision(
            dispatch=bool(decision.dispatch),
            replay=bool(decision.replay),
            result=result,
            reason=reason,
            retryable=bool(decision.retryable),
            public_policy=_public_policy(decision.policy or current),
        )

    async def complete(
        self,
        request: GatewayInvocationRequest,
        *,
        result: ProviderCallResult,
    ) -> None:
        if request.resource.kind in self._decided_by_provider:
            return
        await self._service.complete(
            owner_subject=request.card.grantor_subject,
            authority=self._authority(request),
            invocation_id=request.invocation_id,
            request_digest=request.request_digest,
            result=result.to_public_dict(),
            result_is_error=result.is_error,
        )


class HostedGatewayAudit:
    async def record(self, event: GatewayAuditEvent) -> None:
        try:
            LOGGER.info(
                "delegated_mcp_gateway %s",
                json.dumps(asdict(event), ensure_ascii=True, sort_keys=True),
            )
        except Exception:
            # Logging configuration is outside the authority path. The event
            # shape contains no arguments, results, or credential material.
            LOGGER.warning("delegated_mcp_gateway audit encoding failed")


class HostedRequestableResources:
    def __init__(
        self,
        *,
        access_service: Any,
        grantor_user: Mapping[str, Any],
        tenant: str,
        project: str,
    ) -> None:
        self._access_service = access_service
        self._grantor_user = dict(grantor_user)
        self._tenant = tenant
        self._project = project

    async def list_requestable(
        self, *, caller: GatewayCaller, card: DelegatedCardView
    ) -> Sequence[RequestableResource]:
        del caller
        options = await self._access_service.resource_options(self._grantor_user)
        out: list[RequestableResource] = []
        for option in options:
            resource_id = str(option.get("resource") or "").strip()
            if not resource_id:
                continue
            connector_id = connector_id_from_resource(resource_id)
            locator = managed_surface_locator(resource_id)
            if not connector_id and locator is None:
                continue
            kind = str(option.get("kind") or "").strip()
            if not kind:
                kind = "remote_mcp" if connector_id else "catalog"
            out.append(
                RequestableResource(
                    resource_id=resource_id,
                    kind=kind,
                    display_label=str(option.get("label") or resource_id),
                    identity_scope=str(option.get("identity_scope") or "grantor"),
                    owner_subject=card.grantor_subject,
                    recovery={
                        "href": _card_settings_path(
                            tenant=self._tenant,
                            project=self._project,
                            access_id=card.access_id,
                            resource=resource_id,
                        )
                    },
                )
            )
        return tuple(out)


class HostedManagedKDCubeMCPHost:
    """Translate the Gateway host port to KDCube's request-bound MCP bridge."""

    def __init__(self, *, dispatch: ManagedDispatch | None = None) -> None:
        self._dispatch = dispatch
        self._inventory: dict[
            tuple[str, int, str], tuple[ProviderTool, ...]
        ] = {}

    async def _invoke(
        self,
        context: GatewayProviderContext,
        *,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        metadata = context.resource.provider_metadata
        if not bool(metadata.get("gateway_compatible")):
            raise RuntimeError("managed_surface_not_mcp_compatible")
        bundle_id = str(metadata.get("bundle_id") or "").strip()
        endpoint_alias = str(metadata.get("endpoint_alias") or "").strip()
        route = str(metadata.get("route") or "public").strip()
        if not bundle_id or not endpoint_alias or route not in {"public", "operations"}:
            raise RuntimeError("managed_surface_locator_invalid")
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": "connection-hub-gateway",
            "method": method,
        }
        if params is not None:
            message["params"] = dict(params)
        dispatch = self._dispatch
        if dispatch is None:
            from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import (
                call_bundle_mcp_surface,
            )

            dispatch = call_bundle_mcp_surface
        response = await dispatch(
            bundle_id=bundle_id,
            endpoint_alias=endpoint_alias,
            message=message,
            route=route,
        )
        status = int(
            getattr(response, "status_code", None)
            or (response.get("status_code") if isinstance(response, Mapping) else 0)
            or 0
        )
        body = getattr(response, "body", None)
        if body is None and isinstance(response, Mapping):
            body = response.get("body")
        if isinstance(body, str):
            body = body.encode("utf-8")
        if status < 200 or status >= 300 or not isinstance(body, bytes):
            raise RuntimeError("managed_surface_unavailable")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeError("managed_surface_response_invalid") from exc
        if not isinstance(payload, Mapping):
            raise RuntimeError("managed_surface_response_invalid")
        return payload

    async def _tools(
        self, context: GatewayProviderContext
    ) -> tuple[ProviderTool, ...]:
        key = (
            context.card.access_id,
            context.card.card_revision,
            context.resource.resource_id,
        )
        cached = self._inventory.get(key)
        if cached is not None:
            return cached
        payload = await self._invoke(context, method="tools/list")
        result = payload.get("result")
        result = result if isinstance(result, Mapping) else {}
        raw_tools = result.get("tools")
        if not isinstance(raw_tools, list):
            raise RuntimeError("managed_surface_inventory_invalid")
        current_digests = context.resource.provider_metadata.get(
            "current_operation_digests"
        )
        current_digests = (
            current_digests if isinstance(current_digests, Mapping) else {}
        )
        accepted = context.resource.accepted_descriptor.operation_digests
        tools: list[ProviderTool] = []
        for raw in raw_tools:
            if not isinstance(raw, Mapping):
                continue
            operation = str(raw.get("name") or "").strip()
            if not operation or operation not in context.resource.operations:
                continue
            digest = str(
                current_digests.get(operation) or accepted.get(operation) or ""
            ).strip()
            if context.resource.provider_metadata.get("tools_from_server"):
                said = read_server_tool(raw)
                if said is None:
                    continue
                if accepted_from_server(context.resource.accepted_descriptor.revision):
                    digest = said[2]
            if not digest:
                continue
            input_schema = raw.get("inputSchema")
            output_schema = raw.get("outputSchema")
            tools.append(
                ProviderTool(
                    operation=operation,
                    descriptor_digest=digest,
                    title=str(raw.get("title") or operation),
                    description=str(raw.get("description") or ""),
                    input_schema=(
                        dict(input_schema)
                        if isinstance(input_schema, Mapping)
                        else {"type": "object"}
                    ),
                    output_schema=(
                        dict(output_schema)
                        if isinstance(output_schema, Mapping)
                        else None
                    ),
                )
            )
        resolved = tuple(tools)
        self._inventory[key] = resolved
        return resolved

    async def current_descriptor(
        self, context: GatewayProviderContext
    ) -> ProviderDescriptor:
        tools = await self._tools(context)
        metadata = context.resource.provider_metadata
        return ProviderDescriptor(
            resource_id=context.resource.resource_id,
            revision=str(
                metadata.get("current_revision")
                or context.resource.accepted_descriptor.revision
            ),
            digest=str(
                metadata.get("current_digest")
                or context.resource.accepted_descriptor.digest
            ),
            operation_digests={
                tool.operation: tool.descriptor_digest for tool in tools
            },
        )

    async def list_tools(
        self, context: GatewayProviderContext
    ) -> Sequence[ProviderTool]:
        return await self._tools(context)

    async def admit_call(
        self,
        context: GatewayProviderContext,
        *,
        operation: str,
        arguments: Mapping[str, Any],
        invocation_id: str,
    ) -> ProviderCallAdmission:
        del arguments, invocation_id
        if operation not in {tool.operation for tool in await self._tools(context)}:
            return ProviderCallAdmission(
                allowed=False,
                reason="managed_surface_denied",
            )
        return ProviderCallAdmission(allowed=True)

    async def call_tool(
        self,
        context: GatewayProviderContext,
        *,
        operation: str,
        arguments: Mapping[str, Any],
        invocation_id: str,
    ) -> ProviderCallResult:
        payload = await self._invoke(
            context,
            method="tools/call",
            params={
                "name": operation,
                "arguments": dict(arguments),
                "_meta": {"connection_hub/invocation_id": invocation_id},
            },
        )
        error = payload.get("error")
        if error is not None:
            return ProviderCallResult(
                structured_content={
                    "ok": False,
                    "error": "managed_surface_denied",
                    "reason": "managed_surface_denied",
                    "retryable": False,
                },
                is_error=True,
            )
        result = payload.get("result")
        if not isinstance(result, Mapping):
            raise RuntimeError("managed_surface_result_invalid")
        content = result.get("content")
        return ProviderCallResult(
            structured_content=result.get("structuredContent"),
            content=tuple(content) if isinstance(content, list) else (),
            is_error=bool(result.get("isError", False)),
        )


def _discovery_caller_types(connections: Mapping[str, Any]) -> set[str]:
    delegated = connections.get("delegated_credentials")
    delegated = delegated if isinstance(delegated, Mapping) else {}
    gateway = delegated.get("gateway")
    gateway = gateway if isinstance(gateway, Mapping) else {}
    discovery = gateway.get("requestable_discovery")
    discovery = discovery if isinstance(discovery, Mapping) else {}
    raw = discovery.get("caller_types")
    if isinstance(raw, str):
        raw = raw.replace(",", " ").split()
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(item or "").strip().lower() for item in raw if str(item or "").strip()}


async def build_hosted_gateway_binding(
    *,
    request: Any,
    access_service: Any,
    remote_mcp_service: Any,
    invocation_policy_service: Any,
    remote_a2a_service: Any = None,
    tenant: str,
    project: str,
    connections: Mapping[str, Any],
    managed_dispatch: ManagedDispatch | None = None,
    project_accounts: Any = None,
    project_servers: Any = None,
    one_call: Any = None,
    a2a_limits: WithinA2ALimits | None = None,
) -> HostedGatewayBinding:
    view = DelegatedCredentialView.from_request(request)
    if (
        not view.present
        or not view.grantor_user_id
        or not view.registry_access_id
        or not view.client_id
    ):
        raise DelegatedGatewayError("gateway_caller_credential_missing")
    try:
        card = await access_service.effective_card_for_access_id(
            grantor_subject=view.grantor_user_id,
            access_id=view.registry_access_id,
        )
    except DelegatedGatewayError:
        raise
    except Exception:  # noqa: BLE001 - an unresolvable Control or Card store: one fixed code
        raise DelegatedGatewayError(
            "card_authority_unavailable",
            access_id=view.registry_access_id,
            retryable=True,
        ) from None
    if card is None:
        raise DelegatedGatewayError(
            "card_not_found", access_id=view.registry_access_id
        )
    if card.client_id != view.client_id:
        raise DelegatedGatewayError(
            "card_caller_mismatch", access_id=view.registry_access_id
        )
    capabilities: tuple[str, ...] = ()
    if card.caller_kind in _discovery_caller_types(connections):
        capabilities = (DISCOVER_REQUESTABLE,)
    caller = GatewayCaller(
        caller_type=card.caller_kind,
        access_id=card.access_id,
        caller_profile_id=caller_profile_id_for_card(card),
        client_id=card.client_id,
        capabilities=capabilities,
    )
    cards = HostedCardReader(
        access_service=access_service,
        grantor_subject=view.grantor_user_id,
        access_id=view.registry_access_id,
        tenant=tenant,
        project=project,
        capabilities=capabilities,
        project_accounts=project_accounts,
        project_servers=project_servers,
        a2a_limits=a2a_limits,
        only_the_projects=_only_the_projects(connections),
    )
    managed_host = HostedManagedKDCubeMCPHost(dispatch=managed_dispatch)
    providers = DelegatedMCPProviderRegistry(
        (
            OwnConnectors(remote_mcp_service),
            *((ExternalRemoteA2AProvider(remote_a2a_service),) if remote_a2a_service is not None else ()),
            *(one for one in (project_accounts, project_servers) if one is not None),
            ManagedKDCubeMCPProvider(
                managed_host,
                resource_kinds=("catalog", "managed_kdcube_mcp"),
            ),
        )
    )
    from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.current_grantor import (
        current_grantor_authority,
    )

    cast = current_grantor_authority(request)
    if (
        cast is None or cast.subject != view.grantor_user_id
        or cast.edge_id != view.registry_access_id
        or cast.edge_revision != view.card_revision
        or cast.edge_revision != card.card_revision
    ):
        raise DelegatedGatewayError("target_authority_identity_unresolved")
    requestable = HostedRequestableResources(
        access_service=access_service,
        grantor_user={
            "user_id": view.grantor_user_id,
            "roles": list(cast.roles),
            "permissions": list(cast.permissions),
        },
        tenant=tenant,
        project=project,
    )
    return HostedGatewayBinding(
        gateway=HostedGateway(
            project_servers=project_servers, one_call=one_call, a2a_limits=a2a_limits,
            cards=cards,
            providers=providers,
            invocation_policy=HostedInvocationPolicy(
                invocation_policy_service,
                decided_by_provider=tuple(kind for one in (project_accounts, project_servers) if one is not None
                                          for kind in one.resource_kinds),
            ),
            audit=HostedGatewayAudit(),
            requestable=requestable,
        ),
        caller=caller,
    )


__all__ = [
    "HostedCardReader",
    "HostedGatewayAudit",
    "HostedGatewayBinding",
    "HostedInvocationPolicy",
    "HostedManagedKDCubeMCPHost",
    "HostedRequestableResources",
    "ManagedSurfaceLocator",
    "build_hosted_gateway_binding",
    "gateway_resource_metadata",
    "managed_surface_locator",
]
