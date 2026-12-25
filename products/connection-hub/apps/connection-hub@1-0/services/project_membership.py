"""Descriptor-bound project membership adapter for Connection Hub."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from connection_hub.authorities import (
    AGENT_CARD,
    CONTROL_CARD,
    CREDENTIAL_RELEASE,
    MEMBERSHIP,
    AuthorityConfig,
    AuthorityConfigError,
    authorities_from_mapping,
)
from connection_hub.bundle_operations import (
    BundleOperationResultError,
    normalize_bundle_operation_result,
)
from connection_hub.delegated_credentials.named_service_policy import clean_text
from connection_hub.delegated_credentials.project_agent_card_access import (
    AgentCardAuthorizationError,
    AgentCardDecision,
    RefusingAgentCardAuthorizationPort,
)
from connection_hub.delegated_credentials.project_control_card_access import (
    ControlCardAuthorizationError,
    ProjectControlCardDecision,
    RefusingProjectControlCardAuthorizationPort,
)
from connection_hub.delegated_credentials.project_authorization import (
    ProjectAuthorizationDecision,
    ProjectAuthorizationError,
    ProjectAuthorizationRequest,
    ProjectMembershipConfig,
    ProjectMembershipEvidence,
    ResolverBackedProjectAuthorizationPort,
)
from connection_hub.delegated_credentials.admission import MIN_SERVICE_SECRET_BYTES
from connection_hub.project_peer_proof import (
    GITHUB_AUTHORIZE_OPERATION,
    sign_github_authorize_request,
)
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import (
    call_bundle_operation,
)


BundleOperationCaller = Callable[..., Awaitable[Mapping[str, Any]]]


def _named_authorities(entrypoint: Any) -> dict[str, AuthorityConfig] | None:
    """W374: the descriptor's named ``authorities``, or None to read the legacy block.

    A non-empty ``authorities`` block replaces ``project_membership.provider``
    entirely; the two are never mixed. An invalid block raises by name.
    """

    props = getattr(entrypoint, "bundle_props", None)
    configured = props.get("authorities") if isinstance(props, Mapping) else None
    if configured is None or (isinstance(configured, Mapping) and not configured):
        return None
    return authorities_from_mapping(configured)


def _named_authority(entrypoint: Any, name: str) -> tuple[bool, AuthorityConfig | None]:
    """(True, the authority or None) when authorities are named, (False, None) for legacy.

    Raises AuthorityConfigError for an invalid block, a kind this release cannot
    call, or a named authority missing its bundle or operation: the legacy
    default operation names apply to the legacy block only.
    """

    named = _named_authorities(entrypoint)
    if named is None:
        return False, None
    authority = named.get(name)
    if authority is not None:
        authority.require_callable()
    return True, authority


def _legacy_provider(entrypoint: Any) -> Mapping[str, Any]:
    props = getattr(entrypoint, "bundle_props", None)
    raw = props.get("project_membership") if isinstance(props, Mapping) else None
    provider = raw.get("provider") if isinstance(raw, Mapping) else None
    return provider if isinstance(provider, Mapping) else {}


def _scope_fields(scope_ref: str) -> dict[str, str]:
    """W374 (b): the authority's scope, sent both ways for one transition.

    ``scope_ref`` is the generic name and ``project_ref`` the one older hosts
    read; both carry the same value. The Hub never parses it: only the host
    knows what a scope looks like.
    """

    return {"scope_ref": scope_ref, "project_ref": scope_ref}


def _echoed_scope(answer: Mapping[str, Any]) -> Any:
    """The scope a host's answer names: ``scope_ref`` or ``project_ref``, never a choice between two.

    An answer carrying both with different values is refused as
    ``scope_ref_mismatch``; the value it names is then checked exactly against
    the one asked for, as before.
    """

    scope_ref, project_ref = answer.get("scope_ref"), answer.get("project_ref")
    if scope_ref is not None and project_ref is not None and scope_ref != project_ref:
        raise ProjectAuthorizationError("scope_ref_mismatch")
    return scope_ref if scope_ref is not None else project_ref


LOGGER = logging.getLogger("kdcube.connection_hub.project_membership")


def _log_provider_failure(reason: str, bundle_id: str, operation: str, exc: BaseException) -> None:
    """Name why a peer call failed before it becomes one opaque reason.

    Every exception of the call is converted to ``*_provider_unavailable``, and
    the platform logs none of its own refusals (a 403 or 404 from the peer route,
    an application not ready). On 2026-09-26 a second project admin could not
    open any Control Card and nothing anywhere named the cause. Only the type,
    an HTTP status and detail when the exception carries them, and the message
    are logged: never the payload, the subject or the project.
    """

    status = getattr(exc, "status_code", None)
    detail = getattr(exc, "detail", None)
    LOGGER.warning(
        "[connection-hub.project-host] %s bundle=%s operation=%s exception=%s status=%s detail=%s message=%s",
        reason,
        bundle_id,
        operation,
        type(exc).__name__,
        status if status is not None else "-",
        clean_text(detail)[:300] if detail is not None else "-",
        clean_text(str(exc))[:300] or "-",
    )


def _application_not_ready(exc: BaseException) -> bool:
    """The platform's ApplicationNotReadyError, by name: its import path is the platform's."""

    return any(cls.__name__ == "ApplicationNotReadyError" for cls in type(exc).__mro__)


def _refusal_reason(response: Mapping[str, Any]) -> str:
    error = response.get("error")
    if isinstance(error, Mapping):
        return clean_text(error.get("code") or response.get("reason"))
    return clean_text(error or response.get("reason"))


class BundleOperationProjectMembershipResolver:
    """Resolve canonical membership through one request-bound peer operation."""

    def __init__(
        self,
        *,
        bundle_id: str,
        operation: str,
        caller: BundleOperationCaller = call_bundle_operation,
    ) -> None:
        self._bundle_id = clean_text(bundle_id)
        self._operation = clean_text(operation)
        self._caller = caller

    async def resolve_project_membership(
        self,
        *,
        project_ref: str,
        subject: str,
    ) -> ProjectMembershipEvidence | None:
        try:
            response = await self._caller(
                bundle_id=self._bundle_id,
                operation=self._operation,
                data={**_scope_fields(project_ref), "subject": subject},
            )
        except Exception as exc:
            # W587 follow-up C: the host application still starting (a board
            # reload) is named, so the Card says it is restarting. A string,
            # not the package constant: this file reloads without a rebuild.
            reason = (
                "project_membership_provider_not_ready"
                if _application_not_ready(exc)
                else "project_membership_provider_unavailable"
            )
            _log_provider_failure(reason, self._bundle_id, self._operation, exc)
            raise ProjectAuthorizationError(reason) from exc
        if not isinstance(response, Mapping):
            raise ProjectAuthorizationError(
                "project_membership_provider_response_invalid"
            )
        try:
            response = normalize_bundle_operation_result(self._operation, response)
        except BundleOperationResultError as exc:
            raise ProjectAuthorizationError(exc.reason) from exc
        if response.get("ok") is not True:
            reason = _refusal_reason(response)
            raise ProjectAuthorizationError(
                reason or "project_membership_provider_refused"
            )
        membership = response.get("membership")
        if membership is None:
            return None
        if not isinstance(membership, Mapping):
            raise ProjectAuthorizationError(
                "project_membership_provider_response_invalid"
            )
        return ProjectMembershipEvidence.build(
            project_ref=_echoed_scope(membership),
            subject=membership.get("subject"),
            role=membership.get("role"),
            delegable_grants=membership.get("delegable_grants", ()),
            evidence=(
                membership.get("evidence")
                if isinstance(membership.get("evidence"), Mapping)
                else {}
            ),
            # W502: the host's exact project Control Card, if it has one.
            project_control=membership.get("project_control"),
        )


DEFAULT_AGENT_CARD_OPERATION = "project_agent_card_authorize"


class BundleOperationAgentCardAuthorizer:
    """Ask the project host whether this person may open or change an agent's Card (W319).

    Request-bound like the membership question: the host answers for the
    person whose session made the Connection Hub call.
    """

    def __init__(
        self,
        *,
        bundle_id: str,
        operation: str = DEFAULT_AGENT_CARD_OPERATION,
        caller: BundleOperationCaller = call_bundle_operation,
    ) -> None:
        self._bundle_id = clean_text(bundle_id)
        self._operation = clean_text(operation) or DEFAULT_AGENT_CARD_OPERATION
        self._caller = caller

    async def authorize_agent_card(
        self, *, access_id: str, project_ref: str, action: str
    ) -> AgentCardDecision:
        try:
            response = await self._caller(
                bundle_id=self._bundle_id,
                operation=self._operation,
                data={"access_id": access_id, **_scope_fields(project_ref), "action": action},
            )
        except Exception as exc:
            _log_provider_failure(
                "project_agent_card_provider_unavailable", self._bundle_id, self._operation, exc
            )
            raise AgentCardAuthorizationError("project_agent_card_provider_unavailable") from exc
        if not isinstance(response, Mapping):
            raise AgentCardAuthorizationError("project_agent_card_provider_response_invalid")
        try:
            response = normalize_bundle_operation_result(self._operation, response)
        except BundleOperationResultError as exc:
            raise AgentCardAuthorizationError(exc.reason) from exc
        if response.get("ok") is not True:
            reason = _refusal_reason(response) or "project_agent_card_provider_refused"
            return AgentCardDecision(
                allowed=False, reason=reason, access_id=access_id, project_ref=project_ref, action=action
            )
        return AgentCardDecision.from_mapping(response.get("decision"))


def descriptor_agent_card_port(
    entrypoint: Any,
    *,
    caller: BundleOperationCaller = call_bundle_operation,
) -> BundleOperationAgentCardAuthorizer | RefusingAgentCardAuthorizationPort:
    """The agent Card question goes to the ``agent_card`` authority (W374).

    Without named authorities, ``project_membership.provider.agent_card_operation``
    names the operation as before; without a bundle it fails closed.
    """

    try:
        named, authority = _named_authority(entrypoint, AGENT_CARD)
    except AuthorityConfigError as exc:
        return RefusingAgentCardAuthorizationPort(exc.reason)
    if named:
        bundle_id = authority.bundle_id if authority is not None else ""
        operation = authority.operation if authority is not None else ""
    else:
        provider = _legacy_provider(entrypoint)
        bundle_id = clean_text(provider.get("bundle_id"))
        operation = clean_text(provider.get("agent_card_operation"))
    if not bundle_id:
        return RefusingAgentCardAuthorizationPort("project_agent_card_provider_not_configured")
    return BundleOperationAgentCardAuthorizer(
        bundle_id=bundle_id,
        operation=operation or DEFAULT_AGENT_CARD_OPERATION,
        caller=caller,
    )


DEFAULT_CONTROL_CARD_OPERATION = "project_control_card_authorize"


class BundleOperationControlCardAuthorizer:
    """Ask the project host whether this person may read or change the project's Control Card (W260).

    Request-bound like the membership question: the host answers for the
    person whose session made the Connection Hub call, and names the Card's
    creator, under whose key the Card is stored.
    """

    def __init__(
        self,
        *,
        bundle_id: str,
        operation: str = DEFAULT_CONTROL_CARD_OPERATION,
        caller: BundleOperationCaller = call_bundle_operation,
    ) -> None:
        self._bundle_id = clean_text(bundle_id)
        self._operation = clean_text(operation) or DEFAULT_CONTROL_CARD_OPERATION
        self._caller = caller

    async def authorize_project_control_card(
        self, *, control_id: str, project_ref: str, action: str, access_id: str = ""
    ) -> ProjectControlCardDecision:
        data = {"control_id": control_id, **_scope_fields(project_ref), "action": action}
        if clean_text(access_id):
            # The agent Card an attach or detach binds (owner linking vias).
            data["access_id"] = clean_text(access_id)
        try:
            response = await self._caller(
                bundle_id=self._bundle_id,
                operation=self._operation,
                data=data,
            )
        except Exception as exc:
            _log_provider_failure(
                "project_control_card_provider_unavailable", self._bundle_id, self._operation, exc
            )
            raise ControlCardAuthorizationError("project_control_card_provider_unavailable") from exc
        if not isinstance(response, Mapping):
            raise ControlCardAuthorizationError("project_control_card_provider_response_invalid")
        try:
            response = normalize_bundle_operation_result(self._operation, response)
        except BundleOperationResultError as exc:
            raise ControlCardAuthorizationError(exc.reason) from exc
        if response.get("ok") is not True:
            reason = _refusal_reason(response) or "project_control_card_provider_refused"
            return ProjectControlCardDecision(
                allowed=False, reason=reason, control_id=control_id, project_ref=project_ref, action=action
            )
        return ProjectControlCardDecision.from_mapping(response.get("decision"))


def descriptor_control_card_port(
    entrypoint: Any,
    *,
    caller: BundleOperationCaller = call_bundle_operation,
) -> BundleOperationControlCardAuthorizer | RefusingProjectControlCardAuthorizationPort:
    """The Control Card question goes to the ``control_card`` authority (W374).

    Without named authorities, ``project_membership.provider.control_card_operation``
    names the operation as before; without a bundle it fails closed.
    """

    try:
        named, authority = _named_authority(entrypoint, CONTROL_CARD)
    except AuthorityConfigError as exc:
        return RefusingProjectControlCardAuthorizationPort(exc.reason)
    if named:
        bundle_id = authority.bundle_id if authority is not None else ""
        operation = authority.operation if authority is not None else ""
    else:
        provider = _legacy_provider(entrypoint)
        bundle_id = clean_text(provider.get("bundle_id"))
        operation = clean_text(provider.get("control_card_operation"))
    if not bundle_id:
        return RefusingProjectControlCardAuthorizationPort("project_control_card_provider_not_configured")
    return BundleOperationControlCardAuthorizer(
        bundle_id=bundle_id,
        operation=operation or DEFAULT_CONTROL_CARD_OPERATION,
        caller=caller,
    )


class RefusingProjectAuthorizationPort:
    """Fail closed by a descriptor/configuration reason."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    async def authorize_project_person_control(
        self,
        request: ProjectAuthorizationRequest,
    ) -> ProjectAuthorizationDecision:
        return ProjectAuthorizationDecision.deny(request, reason=self._reason)


def project_membership_config(entrypoint: Any) -> ProjectMembershipConfig:
    """The ``membership`` named authority, else the legacy block read exactly as before.

    Raises ProjectAuthorizationError by name for an invalid configuration.
    """

    try:
        named = _named_authorities(entrypoint)
    except AuthorityConfigError as exc:
        raise ProjectAuthorizationError(exc.reason) from None
    if named is not None:
        return ProjectMembershipConfig.from_authority(named.get(MEMBERSHIP))
    props = getattr(entrypoint, "bundle_props", None)
    raw = props.get("project_membership") if isinstance(props, Mapping) else None
    return ProjectMembershipConfig.from_mapping(raw)


def descriptor_project_authorization_port(
    entrypoint: Any,
    *,
    caller: BundleOperationCaller = call_bundle_operation,
) -> ResolverBackedProjectAuthorizationPort | RefusingProjectAuthorizationPort:
    """Build the live port from the current Connection Hub descriptor."""

    try:
        config = project_membership_config(entrypoint)
    except ProjectAuthorizationError as exc:
        return RefusingProjectAuthorizationPort(exc.reason)
    resolver = (
        BundleOperationProjectMembershipResolver(
            bundle_id=config.provider_bundle_id,
            operation=config.provider_operation,
            caller=caller,
        )
        if config.provider_configured
        else None
    )
    return ResolverBackedProjectAuthorizationPort(
        resolver=resolver,
        administrative_roles=config.administrative_roles,
    )


SecretResolver = Callable[[str], Awaitable[str]]


class BundleOperationGitHubAuthorizer:
    """Ask the project host whether an agent may use GitHub for one repository (W371).

    Not request-bound: the question is asked for an agent whose Card bearer
    Connection Hub authenticated, so there is no person session to forward.
    Connection Hub signs it instead (project_peer_proof.py) with the secret
    at ``project_membership.provider.peer_proof_secret_ref``, and the host
    answers only a valid proof. Without the secret, it refuses by name.
    """

    def __init__(
        self,
        *,
        bundle_id: str,
        secret_ref: str,
        resolve_secret: SecretResolver,
        operation: str = GITHUB_AUTHORIZE_OPERATION,
        caller: BundleOperationCaller = call_bundle_operation,
        config_error: str = "",
    ) -> None:
        self._config_error = clean_text(config_error)
        self._bundle_id = clean_text(bundle_id)
        self._secret_ref = clean_text(secret_ref)
        self._resolve_secret = resolve_secret
        self._operation = clean_text(operation) or GITHUB_AUTHORIZE_OPERATION
        self._caller = caller

    async def __call__(
        self, *, access_id: str, grantor_subject: str, project_ref: str, repository: str
    ) -> dict[str, Any]:
        not_configured = {
            "ok": False,
            "error": "project_github_peer_proof_not_configured",
            "message": "GitHub access waits for the board peer proof.",
        }
        if self._config_error:
            # W374: an invalid authorities block refuses by its own name.
            return {"ok": False, "error": self._config_error,
                    "message": "GitHub access waits for a valid credential_release authority."}
        if not self._bundle_id or not self._secret_ref:
            return not_configured
        secret = clean_text(await self._resolve_secret(self._secret_ref))
        if len(secret.encode("utf-8")) < MIN_SERVICE_SECRET_BYTES:
            return not_configured
        body = sign_github_authorize_request(
            secret=secret,
            board_bundle_id=self._bundle_id,
            access_id=access_id,
            grantor_subject=grantor_subject,
            project_ref=project_ref,
            repository=repository,
        )
        try:
            response = await self._caller(
                bundle_id=self._bundle_id,
                operation=self._operation,
                data=body,
                route="public",
                http_method="POST",
            )
        except Exception as exc:
            if "does not support operation" in str(exc):
                # A board released before W371 has no such operation.
                return {
                    "ok": False,
                    "error": "project_github_board_update_required",
                    "message": "GitHub access waits for a board update.",
                }
            _log_provider_failure(
                "project_github_provider_unavailable", self._bundle_id, self._operation, exc
            )
            raise
        if not isinstance(response, Mapping):
            # A platform guard in front of the host answers with a response
            # object, not the operation's result: name what it said.
            denied = _guard_denial(response)
            if denied:
                return {
                    "ok": False,
                    "error": f"project_github_provider_denied: {denied}",
                    "message": "The platform refused the question to the project host before it ran.",
                }
            return {"ok": False, "error": "project_github_provider_response_invalid"}
        try:
            response = normalize_bundle_operation_result(self._operation, response)
        except BundleOperationResultError as exc:
            return {"ok": False, "error": exc.reason}
        return dict(response)


def _guard_denial(response: Any) -> str:
    """The reason in a guard's refusal response (status and JSON body), else empty."""

    status = getattr(response, "status_code", None)
    if not isinstance(status, int) or status < 400:
        return ""
    body: Any = getattr(response, "body", b"")
    try:
        parsed = json.loads(bytes(body).decode("utf-8")) if body else {}
    except (TypeError, ValueError):
        parsed = {}
    parsed = parsed if isinstance(parsed, Mapping) else {}
    reason = clean_text(parsed.get("reason") or parsed.get("error") or parsed.get("error_description"))
    return reason or f"http_{status}"


def credential_release_authority(entrypoint: Any) -> tuple[str, str]:
    """The application Connection Hub asks with its own signature, and where their shared secret stands."""
    named, authority = _named_authority(entrypoint, CREDENTIAL_RELEASE)
    if named:
        return (authority.bundle_id, authority.peer_proof_secret_ref) if authority is not None else ("", "")
    provider = _legacy_provider(entrypoint)
    return clean_text(provider.get("bundle_id")), clean_text(provider.get("peer_proof_secret_ref"))


def descriptor_github_authorizer(
    entrypoint: Any,
    *,
    resolve_secret: SecretResolver,
    caller: BundleOperationCaller = call_bundle_operation,
) -> BundleOperationGitHubAuthorizer:
    """The GitHub question goes to the ``credential_release`` authority (W374).

    Without named authorities, ``project_membership.provider`` names the
    operation (``github_authorize_operation``) and ``peer_proof_secret_ref``
    the shared secret, as before; without either it refuses by name.
    """

    try:
        named, authority = _named_authority(entrypoint, CREDENTIAL_RELEASE)
    except AuthorityConfigError as exc:
        return BundleOperationGitHubAuthorizer(
            bundle_id="", secret_ref="", resolve_secret=resolve_secret, caller=caller,
            config_error=exc.reason,
        )
    if named:
        bundle_id = authority.bundle_id if authority is not None else ""
        secret_ref = authority.peer_proof_secret_ref if authority is not None else ""
        operation = authority.operation if authority is not None else ""
    else:
        provider = _legacy_provider(entrypoint)
        bundle_id = clean_text(provider.get("bundle_id"))
        secret_ref = clean_text(provider.get("peer_proof_secret_ref"))
        operation = clean_text(provider.get("github_authorize_operation"))
    return BundleOperationGitHubAuthorizer(
        bundle_id=bundle_id,
        secret_ref=secret_ref,
        resolve_secret=resolve_secret,
        operation=operation or GITHUB_AUTHORIZE_OPERATION,
        caller=caller,
    )


__all__ = [
    "BundleOperationGitHubAuthorizer",
    "BundleOperationProjectMembershipResolver",
    "RefusingProjectAuthorizationPort",
    "credential_release_authority",
    "descriptor_github_authorizer",
    "descriptor_project_authorization_port",
    "project_membership_config",
]
