from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Mapping

from fastapi.responses import JSONResponse

from connection_hub.delegated_credentials.admission import (
    MIN_SERVICE_SECRET_BYTES,
    AdmissionConfig,
    AdmissionRequest,
    ServiceProof,
    admission_allow,
    admission_denial,
    authorize_account_scope,
    pairwise_service_client_id,
    pairwise_service_subject,
    verify_admission_request,
)
from connection_hub.delegated_credentials.admission_replay import (
    AdmissionReplayClaimStore,
)
from connection_hub.delegated_credentials.credential_view import DelegatedCredentialView
from connection_hub.delegated_credentials.resource_operations import resource_matches
from connection_hub.delegated_credentials.controls.attribution import (
    CARD_ROLE_CALLER,
    CARD_ROLE_CONTROL,
    CardBoundaryAttribution,
    attribute_card_boundary,
)
from connection_hub.delegated_credentials.request_approval import (
    RequestApprovalTicket,
    issue_request_approval_ticket,
)
from connection_hub.delegated_credentials.secret_resources import (
    SECRET_RESOURCE_PREFIX,
)
from connection_hub.invocation_policy import (
    SURFACE_OUTER,
    InvocationAuthority,
    InvocationPolicyService,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.surface_guard import (
    evaluate_delegated_rest_admission,
)


LOGGER = logging.getLogger("kdcube.connection_hub.admission")
SecretResolver = Callable[[str, str], Awaitable[str]]
RequestConfigBinder = Callable[[Any], Any]
InvocationRecoveryURLBuilder = Callable[
    [DelegatedCredentialView, AdmissionRequest], str
]
RequestPermitRecoveryURLBuilder = Callable[
    [DelegatedCredentialView, AdmissionRequest, int, str, int, str], str
]
OperationGrantURLBuilder = Callable[
    [DelegatedCredentialView, AdmissionRequest, str], str
]


@dataclass(frozen=True)
class AdmissionHostContext:
    """KDCube capabilities supplied to the Connection Hub host adapter."""

    connections: Mapping[str, Any]
    redis: Any
    tenant: str
    project: str
    resolve_secret: SecretResolver
    bind_delegated_request: RequestConfigBinder
    invocation_policies: InvocationPolicyService | None = None
    invocation_recovery_url_builder: InvocationRecoveryURLBuilder | None = None
    request_permit_recovery_url_builder: RequestPermitRecoveryURLBuilder | None = None
    operation_grant_url_builder: OperationGrantURLBuilder | None = None
    replay_claims: AdmissionReplayClaimStore | None = None


def _request_bearer(request: Any) -> str:
    headers = getattr(request, "headers", None) or {}
    authorization = str(headers.get("authorization") or "").strip()
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


async def _claim_nonce(
    context: AdmissionHostContext,
    *,
    service_id: str,
    nonce: str,
    ttl_seconds: int,
) -> bool:
    return await claim_admission_nonce(
        replay_claims=context.replay_claims, redis=context.redis, tenant=context.tenant,
        project=context.project, service_id=service_id, nonce=nonce, ttl_seconds=ttl_seconds,
    )


async def claim_admission_nonce(
    *, replay_claims: AdmissionReplayClaimStore | None, redis: Any, tenant: str, project: str,
    service_id: str, nonce: str, ttl_seconds: int,
) -> bool:
    if replay_claims is not None:
        claimed = await replay_claims.claim(
            service_id=service_id,
            nonce=nonce,
            ttl_seconds=ttl_seconds,
        )
        try:
            purge_expired = getattr(replay_claims, "purge_expired", None)
            if purge_expired is not None:
                await purge_expired(limit=32)
        except Exception:
            LOGGER.warning(
                "admission replay cleanup is temporarily unavailable",
                exc_info=True,
            )
        return claimed
    digest = hashlib.sha256(f"{service_id}\n{nonce}".encode("utf-8")).hexdigest()
    key = f"connection-hub:admission:{tenant}:{project}:nonce:{digest}"
    claimed = await redis.set(
        key,
        "1",
        ex=max(1, int(ttl_seconds)),
        nx=True,
    )
    return bool(claimed)


def _guard_denial_facts(response: Any) -> tuple[str, str, dict[str, Any]]:
    payload: Dict[str, Any] = {}
    try:
        raw = getattr(response, "body", b"")
        parsed = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        payload = dict(parsed) if isinstance(parsed, Mapping) else {}
    except Exception:
        payload = {}

    error = payload.get("error")
    error_node = error if isinstance(error, Mapping) else {}
    ret = payload.get("ret")
    ret_node = ret if isinstance(ret, Mapping) else {}
    code = str(
        ret_node.get("reason")
        or error_node.get("code")
        or (error if isinstance(error, str) else "")
        or "delegated_admission_denied"
    ).strip()
    message = str(
        error_node.get("message")
        or payload.get("error_description")
        or payload.get("message")
        or "The delegated operation was denied."
    ).strip()
    return code, message, payload


# The guard's resource-boundary refusals (connection_hub ... oauth/surface_policy.authorize_credential_boundary),
# which KDCube renders with no structured reason. Any other refusal (principal, authority) keeps its own code:
# no grant can fix it.
_RESOURCE_BOUNDARY_REFUSALS = frozenset({
    "delegated credential resource mismatch",
    "delegated credential resource is missing",
    "delegated credential is bound to another entry",  # resource_outside_entry
})


def _resource_not_held(result: Any, resource: str) -> bool:
    """Whether the caller's live Card holds no resource matching ``resource`` (a boundary refusal)."""
    envelope = getattr(result, "envelope", None)
    if envelope is None or not str(resource or "").strip():
        return False
    try:
        view = DelegatedCredentialView.from_envelope(envelope, getattr(result, "grant_record", None))
    except Exception:
        return False
    if not (view.client_id and view.registry_access_id):
        return False
    return not any(resource_matches(held, resource) for held in view.resources)


def _policy_missing_grants(policy_denial: Any) -> list[str]:
    direct = getattr(policy_denial, "missing_grants", None)
    if isinstance(direct, (list, tuple, set, frozenset)):
        values = {str(item).strip() for item in direct if str(item).strip()}
        if values:
            return sorted(values)
    payload = getattr(policy_denial, "payload", None)
    payload = payload if isinstance(payload, Mapping) else {}
    ret = payload.get("ret")
    ret = ret if isinstance(ret, Mapping) else {}
    raw = ret.get("missing_grants")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return []
    return sorted({str(item).strip() for item in raw if str(item).strip()})


def _guard_card_attribution(payload: Mapping[str, Any]) -> dict[str, Any]:
    ret = payload.get("ret")
    ret = ret if isinstance(ret, Mapping) else {}
    authority = ret.get("authority_composition")
    return dict(authority) if isinstance(authority, Mapping) else {}


def _blocking_card_roles(authority: Mapping[str, Any]) -> set[str]:
    cards = authority.get("blocking_cards")
    if not isinstance(cards, list):
        return set()
    return {
        str(card.get("role") or "").strip()
        for card in cards
        if isinstance(card, Mapping) and str(card.get("role") or "").strip()
    }


def _account_card_attribution(result: Any, account: Any) -> CardBoundaryAttribution | None:
    composition = getattr(result, "card_composition", None)
    if composition is None:
        return None

    def _permits(card: Any) -> bool:
        view = DelegatedCredentialView(
            account_scope=card.account_scope,
            present=True,
        )
        return authorize_account_scope(view, account).allowed

    return attribute_card_boundary(composition, permits=_permits)


def _denial_response(
    *,
    status_code: int,
    code: str,
    message: str,
    decision_id: str,
    retryable: bool = False,
    details: Mapping[str, Any] | None = None,
    consent: Mapping[str, Any] | None = None,
) -> JSONResponse:
    content = admission_denial(
        code=code,
        message=message,
        retryable=retryable,
        decision_id=decision_id,
        details=details,
    )
    if isinstance(consent, Mapping) and consent:
        content["consent"] = dict(consent)
    return JSONResponse(
        status_code=status_code,
        content=content,
    )


def _card_grant_consent(
    *,
    view: DelegatedCredentialView,
    request: Any,
    code: str,
    claims: list[str],
    change_id: str,
    recovery_url: str,
) -> dict[str, Any]:
    """The Card-grant consent: choose Once or Always for this exact operation on the caller's Card."""
    return {
        "kind": "delegated_agent_grant",
        "reason": code,
        "agent_client_id": view.client_id,
        "access_id": view.registry_access_id,
        "resource": request.resource,
        "claims": claims,
        "tool_name": request.operation,
        "outer_operation": request.operation,
        "connection_hub_url": recovery_url,
        "invocation_policy": "choose",
        "invocation_change_id": change_id,
        "available_choices": ["allow_once", "allow_always"],
        "grant": {
            "operation": "delegated_agent_grant_create",
            "payload": {
                "client_id": view.client_id,
                "access_id": view.registry_access_id,
                "resource": request.resource,
                "claims": claims,
                "resource_operations": {request.resource: [request.operation]},
                "invocation_change_id": change_id,
            },
        },
    }


def _provider_invocation_policy(policy: Any) -> dict[str, Any]:
    """Project invocation state without the owner's card coordinates."""

    public = policy.to_public_dict()
    return {
        key: public[key]
        for key in ("mode", "revision", "state", "remaining", "updated_at")
        if key in public
    }


def _request_approval_ticket(
    *,
    service_id: str,
    service_secret: str,
    view: DelegatedCredentialView,
    request: AdmissionRequest,
    authority_revision: str,
    ttl_seconds: int,
) -> tuple[str, RequestApprovalTicket]:
    moment = int(time.time())
    ticket = RequestApprovalTicket(
        service_id=service_id,
        client_id=view.client_id,
        access_id=view.registry_access_id,
        resource=request.resource,
        operation=request.operation,
        invocation_id=request.invocation_id,
        request_digest=request.request_digest,
        card_revision=view.card_revision,
        authority_revision=authority_revision,
        issued_at=moment,
        expires_at=moment + max(1, int(ttl_seconds)),
        approval_context=request.approval_context,
    )
    return issue_request_approval_ticket(ticket, secret=service_secret), ticket


async def handle_delegated_admission(
    *,
    context: AdmissionHostContext,
    payload: Mapping[str, Any],
    request: Any,
) -> JSONResponse:
    """Evaluate one protected-service request against current authority."""

    decision_id = uuid.uuid4().hex
    config = AdmissionConfig.from_connections(context.connections)
    if not config.enabled:
        return _denial_response(
            status_code=404,
            code="delegated_admission_disabled",
            message="Direct protected-service admission is not enabled.",
            decision_id=decision_id,
        )
    if request is None:
        return _denial_response(
            status_code=400,
            code="request_context_missing",
            message="The protected-service request context is required.",
            decision_id=decision_id,
        )

    admission_request = AdmissionRequest.from_mapping(payload)
    validation_error = admission_request.validation_error()
    if validation_error:
        return _denial_response(
            status_code=400,
            code=validation_error,
            message="The admission request must name a resource and operation.",
            decision_id=decision_id,
        )

    proof = ServiceProof.from_headers(getattr(request, "headers", None))
    service = config.service(proof.service_id)
    if service is None:
        LOGGER.warning(
            "denied decision_id=%s reason=service_authentication_failed service_id=%s",
            decision_id,
            proof.service_id or "-",
        )
        return _denial_response(
            status_code=401,
            code="service_authentication_failed",
            message="The protected service could not be authenticated.",
            decision_id=decision_id,
        )
    if not service.allows_resource(admission_request.resource):
        LOGGER.warning(
            "denied decision_id=%s reason=service_resource_not_registered service_id=%s resource=%s",
            decision_id,
            service.service_id,
            admission_request.resource,
        )
        return _denial_response(
            status_code=403,
            code="service_resource_not_registered",
            message="The protected service is not registered for this resource.",
            decision_id=decision_id,
        )
    request_bound = service.requires_request_permit(admission_request.operation)
    if not service.secret_ref:
        LOGGER.error(
            "unavailable decision_id=%s reason=service_secret_ref_missing service_id=%s",
            decision_id,
            service.service_id,
        )
        return _denial_response(
            status_code=503,
            code="service_authentication_unavailable",
            message="Protected-service authentication is unavailable.",
            decision_id=decision_id,
            retryable=True,
        )

    try:
        service_secret = await context.resolve_secret(
            service.secret_ref,
            f"delegated_admission.service.{service.service_id}",
        )
    except Exception:
        LOGGER.exception(
            "unavailable decision_id=%s reason=service_secret_unavailable service_id=%s",
            decision_id,
            service.service_id,
        )
        return _denial_response(
            status_code=503,
            code="service_authentication_unavailable",
            message="Protected-service authentication is unavailable.",
            decision_id=decision_id,
            retryable=True,
        )
    if len(service_secret.encode("utf-8")) < MIN_SERVICE_SECRET_BYTES:
        LOGGER.error(
            "unavailable decision_id=%s reason=service_secret_invalid service_id=%s",
            decision_id,
            service.service_id,
        )
        return _denial_response(
            status_code=503,
            code="service_authentication_unavailable",
            message="Protected-service authentication is unavailable.",
            decision_id=decision_id,
            retryable=True,
        )
    delegated_token = _request_bearer(request)
    proof_decision = verify_admission_request(
        secret=service_secret,
        proof=proof,
        delegated_token=delegated_token,
        request=admission_request,
        max_clock_skew_seconds=config.max_clock_skew_seconds,
    )
    if not proof_decision.allowed:
        LOGGER.warning(
            "denied decision_id=%s reason=%s service_id=%s resource=%s operation=%s",
            decision_id,
            proof_decision.reason,
            service.service_id,
            admission_request.resource,
            admission_request.operation,
        )
        return _denial_response(
            status_code=401,
            code="service_authentication_failed",
            message="The protected-service request proof is invalid.",
            decision_id=decision_id,
        )

    try:
        nonce_claimed = await _claim_nonce(
            context,
            service_id=service.service_id,
            nonce=proof.nonce,
            ttl_seconds=config.nonce_ttl_seconds,
        )
    except Exception:
        LOGGER.exception(
            "unavailable decision_id=%s reason=nonce_store_unavailable service_id=%s",
            decision_id,
            service.service_id,
        )
        return _denial_response(
            status_code=503,
            code="admission_replay_guard_unavailable",
            message="The admission replay guard is unavailable.",
            decision_id=decision_id,
            retryable=True,
        )
    if not nonce_claimed:
        LOGGER.warning(
            "denied decision_id=%s reason=request_replayed service_id=%s",
            decision_id,
            service.service_id,
        )
        return _denial_response(
            status_code=409,
            code="admission_request_replayed",
            message="This protected-service request was already evaluated.",
            decision_id=decision_id,
        )

    try:
        context.bind_delegated_request(request)
        result = await evaluate_delegated_rest_admission(
            request=request,
            auth={
                "mode": "managed",
                "authority_id": "delegated_client",
                "selected_operation_grants": True,
            },
            operation=admission_request.operation,
            method="POST",
            token=delegated_token,
            request_resource=admission_request.resource,
            log_identity_details=False,
        )
    except Exception:
        LOGGER.exception(
            "unavailable decision_id=%s reason=authority_resolution_unavailable service_id=%s",
            decision_id,
            service.service_id,
        )
        return _denial_response(
            status_code=503,
            code="delegated_authority_unavailable",
            message="The delegated authority could not be resolved.",
            decision_id=decision_id,
            retryable=True,
        )
    if result.denial is not None:
        code, message, guard_payload = _guard_denial_facts(result.denial)
        policy_denial = getattr(
            getattr(result, "decision", None),
            "denial",
            None,
        )
        policy_reason = str(
            getattr(policy_denial, "reason", "") or ""
        ).strip()
        policy_description = str(
            getattr(policy_denial, "description", "") or ""
        ).strip()
        if policy_reason:
            code = policy_reason
        if policy_description:
            message = policy_description
        missing_grants = _policy_missing_grants(policy_denial)
        status_code = int(getattr(result.denial, "status_code", 403) or 403)
        LOGGER.info(
            "denied decision_id=%s reason=%s service_id=%s resource=%s operation=%s",
            decision_id,
            code,
            service.service_id,
            admission_request.resource,
            admission_request.operation,
        )
        details: dict[str, Any] = {
            "resource": admission_request.resource,
            "operation": admission_request.operation,
        }
        guard_ret = guard_payload.get("ret")
        guard_ret = guard_ret if isinstance(guard_ret, Mapping) else {}
        authority_attribution = _guard_card_attribution(guard_payload)
        blocking_roles = _blocking_card_roles(authority_attribution)
        if authority_attribution:
            details["authority_composition"] = authority_attribution
        blocking_card = guard_ret.get("blocking_card")
        if isinstance(blocking_card, Mapping):
            details["blocking_card"] = dict(blocking_card)
        guard_recovery = guard_ret.get("recovery")
        if isinstance(guard_recovery, Mapping):
            details["recovery"] = dict(guard_recovery)
        consent: dict[str, Any] = {}
        requested = (
            guard_payload.get("ret", {}).get("requested_capability", {})
            if isinstance(guard_payload.get("ret"), Mapping)
            else {}
        )
        recoverable_outer_operation = code == "operation_not_consented" or (
            code == "delegated_capability_not_granted"
            and isinstance(requested, Mapping)
            and str(requested.get("kind") or "") == "outer_operation"
        )
        # A caller's Card that does not yet hold this registered resource is refused at the resource
        # boundary, before any operation check, so the consent that adds it was never offered (the Connection
        # Hub CLI authorizes the deployment resource only, and its first secret request ended in a bare 403).
        # The service registers the resource (allows_resource passed above): the same consent link extends the
        # live Card with it, and the identical request is retried.
        resource_extension = (
            str(guard_payload.get("error_description") or "").strip() in _RESOURCE_BOUNDARY_REFUSALS
            and _resource_not_held(result, admission_request.resource)
        )
        if resource_extension:
            code = "resource_not_consented"
            message = ("This connection's Card does not hold the requested resource. Grant it on the Card in "
                       "Connection Hub (Delegated by KDCube; Once or Always), then retry the same request.")
        caller_card_recovery = not blocking_roles or blocking_roles == {
            CARD_ROLE_CALLER
        }
        if (recoverable_outer_operation or resource_extension) and caller_card_recovery:
            view = DelegatedCredentialView.from_envelope(
                result.envelope,
                result.grant_record,
            )
            change_id = (
                admission_request.invocation_id
                or f"admission-{decision_id}"
            )
            catalog_version = str(
                getattr(result.catalog, "version", "") or ""
            ).strip()
            # A resource extension is a plain grant first; a request-bound operation then gets its own
            # request permit on the retry, with the Card's catalog version.
            permit_now = request_bound and not resource_extension
            if (
                permit_now
                and context.request_permit_recovery_url_builder is not None
            ):
                approval_ticket, approval = _request_approval_ticket(
                    service_id=service.service_id,
                    service_secret=service_secret,
                    view=view,
                    request=admission_request,
                    authority_revision=catalog_version,
                    ttl_seconds=service.request_permit_ttl_seconds,
                )
                recovery_url = context.request_permit_recovery_url_builder(
                    view,
                    admission_request,
                    view.card_revision,
                    catalog_version,
                    service.request_permit_ttl_seconds,
                    approval_ticket,
                )
            elif permit_now:
                return _denial_response(
                    status_code=503,
                    code="delegated_request_approval_unavailable",
                    message="Request-bound approval is unavailable.",
                    decision_id=decision_id,
                    retryable=True,
                )
            elif context.operation_grant_url_builder is not None:
                recovery_url = context.operation_grant_url_builder(
                    view,
                    admission_request,
                    change_id,
                )
            else:
                recovery_url = ""
            if view.client_id and view.registry_access_id:
                consent = _card_grant_consent(
                    view=view,
                    request=admission_request,
                    code=code,
                    claims=missing_grants,
                    change_id=change_id,
                    recovery_url=recovery_url,
                )
                grant_payload = consent["grant"]["payload"]
                if permit_now:
                    grant_payload.update(
                        {
                            "request_bound": True,
                            "request_digest": admission_request.request_digest,
                            "request_card_revision": view.card_revision,
                            "request_authority_revision": catalog_version,
                            "approval_context": dict(
                                admission_request.approval_context
                            ),
                        }
                    )
                if permit_now:
                    consent.update(
                        {
                            "kind": "delegated_request_permit",
                            "invocation_id": admission_request.invocation_id,
                            "request_digest": admission_request.request_digest,
                            "card_revision": view.card_revision,
                            "catalog_version": catalog_version,
                            "expires_at": approval.expires_at,
                            "approval_context": dict(
                                admission_request.approval_context
                            ),
                        }
                    )
                details.update(
                    {
                        "access_id": view.registry_access_id,
                        "card_revision": view.card_revision,
                        "client_id": view.client_id,
                        "available_choices": ["allow_once", "allow_always"],
                        "recovery": consent,
                    }
                )
        return _denial_response(
            status_code=status_code,
            code=code,
            message=message,
            decision_id=decision_id,
            retryable=status_code >= 500,
            details=details,
            consent=consent,
        )

    view = DelegatedCredentialView.from_envelope(
        result.envelope,
        result.grant_record,
    )
    account_decision = authorize_account_scope(view, admission_request.account)
    if not account_decision.allowed:
        attribution = _account_card_attribution(result, admission_request.account)
        details: dict[str, Any] = {}
        message = (
            "The delegated card does not cover the requested connected "
            "account scope."
        )
        if attribution is not None and attribution.reliable:
            public = attribution.to_public_dict()
            if attribution.blocking_cards:
                details["authority_composition"] = public
            blocker = attribution.single_blocker
            if blocker is not None:
                details["blocking_card"] = blocker.to_public_dict()
            if attribution.control_is_single_blocker:
                message = (
                    "The linked Control Card excludes the requested connected "
                    "account scope."
                )
                details["recovery"] = {
                    "action": "review_blocking_control_card",
                    "request_user_consent": False,
                    "edit_route_available": False,
                }
            elif {card.role for card in attribution.blocking_cards} == {
                CARD_ROLE_CALLER,
                CARD_ROLE_CONTROL,
            }:
                message = (
                    "The Caller Card and linked Control Card both exclude the "
                    "requested connected account scope."
                )
                details["recovery"] = {
                    "action": "review_blocking_cards",
                    "request_user_consent": False,
                    "edit_route_available": False,
                }
        LOGGER.info(
            "denied decision_id=%s reason=%s service_id=%s resource=%s operation=%s",
            decision_id,
            account_decision.reason,
            service.service_id,
            admission_request.resource,
            admission_request.operation,
        )
        return _denial_response(
            status_code=403,
            code=account_decision.reason,
            message=message,
            decision_id=decision_id,
            details=details,
        )

    try:
        projection_secret = await context.resolve_secret(
            config.identity_projection_secret_ref,
            "delegated_admission.identity_projection",
        )
    except Exception:
        LOGGER.exception(
            "unavailable decision_id=%s reason=identity_projection_secret_unavailable service_id=%s",
            decision_id,
            service.service_id,
        )
        projection_secret = ""
    grantor_user_id = str(
        (result.runtime or {}).get("grantor_user_id") or ""
    ).strip()
    if (
        len(projection_secret.encode("utf-8")) < MIN_SERVICE_SECRET_BYTES
        or not grantor_user_id
        or result.decision is None
        or result.catalog is None
    ):
        LOGGER.error(
            "unavailable decision_id=%s reason=identity_projection_unavailable service_id=%s",
            decision_id,
            service.service_id,
        )
        return _denial_response(
            status_code=503,
            code="identity_projection_unavailable",
            message="The delegated principal projection is unavailable.",
            decision_id=decision_id,
            retryable=True,
        )

    subject = pairwise_service_subject(
        secret=projection_secret,
        service_id=service.service_id,
        grantor_user_id=grantor_user_id,
    )
    client_id = pairwise_service_client_id(
        secret=projection_secret,
        service_id=service.service_id,
        grantor_user_id=grantor_user_id,
        client_id=view.client_id,
    )
    grant_record = result.grant_record or {}
    try:
        expires_at = int(grant_record.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    response = admission_allow(
        decision_id=decision_id,
        service_id=service.service_id,
        subject=subject,
        client_id=client_id,
        view=view,
        request=admission_request,
        available_grants=result.decision.available_grants,
        account_claims=account_decision.claims,
        expires_at=expires_at,
        active_catalog_version=result.catalog.version,
    )
    if request_bound and context.invocation_policies is None:
        return _denial_response(
            status_code=503,
            code="delegated_invocation_policy_unavailable",
            message="Request-bound invocation policy is unavailable.",
            decision_id=decision_id,
            retryable=True,
        )
    if context.invocation_policies is not None:
        authority = InvocationAuthority(
            access_id=view.registry_access_id,
            resource=admission_request.resource,
            surface=SURFACE_OUTER,
            operation=admission_request.operation,
            provider_id=admission_request.account.provider_id,
            account_id=admission_request.account.account_id,
        )
        policy_authority = InvocationAuthority(
            access_id=view.registry_access_id,
            resource=result.decision.matched_resource,
            surface=SURFACE_OUTER,
            operation=admission_request.operation,
            provider_id=admission_request.account.provider_id,
            account_id=admission_request.account.account_id,
        )
        try:
            invocation_decision = await context.invocation_policies.begin(
                owner_subject=grantor_user_id,
                authority=authority,
                invocation_id=admission_request.invocation_id,
                request_digest=admission_request.request_digest,
                card_revision=view.card_revision,
                authority_revision=result.catalog.version,
                require_request_permit=request_bound,
                require_explicit_policy=admission_request.resource.startswith(
                    SECRET_RESOURCE_PREFIX
                ),
                policy_authority=policy_authority,
            )
        except Exception:
            LOGGER.exception(
                "unavailable decision_id=%s reason=invocation_policy_unavailable "
                "service_id=%s resource=%s operation=%s",
                decision_id,
                service.service_id,
                admission_request.resource,
                admission_request.operation,
            )
            return _denial_response(
                status_code=503,
                code="delegated_invocation_policy_unavailable",
                message="The invocation policy could not be resolved.",
                decision_id=decision_id,
                retryable=True,
                details={
                    "access_id": view.registry_access_id,
                    "resource": admission_request.resource,
                    "surface": SURFACE_OUTER,
                    "operation": admission_request.operation,
                },
            )
        if not invocation_decision.dispatch:
            if (
                invocation_decision.replay
                and invocation_decision.invocation is not None
                and invocation_decision.invocation.state == "completed"
                and isinstance(invocation_decision.result, Mapping)
                and not invocation_decision.result_is_error
            ):
                replayed = dict(invocation_decision.result)
                replayed["replay"] = True
                replayed["invocation_id"] = admission_request.invocation_id
                return JSONResponse(replayed)
            details = {
                "access_id": view.registry_access_id,
                "card_revision": view.card_revision,
                "resource": admission_request.resource,
                "surface": SURFACE_OUTER,
                "operation": admission_request.operation,
                "invocation_id": admission_request.invocation_id,
                "available_choices": ["allow_once", "allow_always"],
                **invocation_decision.to_dict(),
            }
            if request_bound:
                details["request_bound"] = True
                if admission_request.approval_context:
                    details["approval_context"] = dict(
                        admission_request.approval_context
                    )
            recovery_url = ""
            if (
                request_bound
                and context.request_permit_recovery_url_builder is not None
            ):
                approval_ticket, approval = _request_approval_ticket(
                    service_id=service.service_id,
                    service_secret=service_secret,
                    view=view,
                    request=admission_request,
                    authority_revision=result.catalog.version,
                    ttl_seconds=service.request_permit_ttl_seconds,
                )
                recovery_url = context.request_permit_recovery_url_builder(
                    view,
                    admission_request,
                    view.card_revision,
                    result.catalog.version,
                    service.request_permit_ttl_seconds,
                    approval_ticket,
                )
            elif request_bound:
                return _denial_response(
                    status_code=503,
                    code="delegated_request_approval_unavailable",
                    message="Request-bound approval is unavailable.",
                    decision_id=decision_id,
                    retryable=True,
                )
            elif (
                invocation_decision.reason == "delegated_invocation_limit_exhausted"
                and view.client_id
                and view.registry_access_id
                and context.operation_grant_url_builder is not None
            ):
                # A used-up Once offers the same Once/Always choice as a first request, through the same
                # Card-grant consent the CLI and chat already follow; approving it commits the policy again
                # (the operation stays on the Card), and the identical request is retried.
                change_id = admission_request.invocation_id or f"admission-{decision_id}"
                recovery_url = context.operation_grant_url_builder(
                    view,
                    admission_request,
                    change_id,
                )
                if recovery_url:
                    consent = _card_grant_consent(
                        view=view,
                        request=admission_request,
                        code=invocation_decision.reason,
                        claims=[],
                        change_id=change_id,
                        recovery_url=recovery_url,
                    )
                    details["access_id"] = view.registry_access_id
                    details["client_id"] = view.client_id
                    details["recovery"] = consent
                    return _denial_response(
                        status_code=403,
                        code=invocation_decision.reason,
                        message=(
                            "This operation was allowed once and that use is spent. Choose Once or Always on the "
                            "Card in Connection Hub, then retry the same request."
                        ),
                        decision_id=decision_id,
                        retryable=invocation_decision.retryable,
                        details=details,
                        consent=consent,
                    )
            elif context.invocation_recovery_url_builder is not None:
                recovery_url = context.invocation_recovery_url_builder(
                    view,
                    admission_request,
                )
            consent: dict[str, Any] = {}
            if recovery_url:
                if request_bound:
                    consent = {
                        "kind": "delegated_request_permit",
                        "reason": invocation_decision.reason,
                        "connection_hub_url": recovery_url,
                        "access_id": view.registry_access_id,
                        "resource": admission_request.resource,
                        "outer_operation": admission_request.operation,
                        "invocation_id": admission_request.invocation_id,
                        "request_digest": admission_request.request_digest,
                        "card_revision": view.card_revision,
                        "catalog_version": result.catalog.version,
                        "expires_at": approval.expires_at,
                        "approval_context": dict(
                            admission_request.approval_context
                        ),
                        "available_choices": ["allow_once", "allow_always"],
                    }
                else:
                    consent = {
                        "kind": "delegated_invocation_policy",
                        "connection_hub_url": recovery_url,
                        "access_id": view.registry_access_id,
                        "resource": admission_request.resource,
                        "outer_operation": admission_request.operation,
                        "available_choices": ["allow_once", "allow_always"],
                    }
                details["recovery"] = consent
            return _denial_response(
                status_code=(409 if invocation_decision.replay else 403),
                code=invocation_decision.reason,
                message="The delegated invocation policy denied this operation.",
                decision_id=decision_id,
                retryable=invocation_decision.retryable,
                details=details,
                consent=consent,
            )
        if invocation_decision.policy is not None:
            response["invocation_policy"] = _provider_invocation_policy(
                invocation_decision.policy
            )
            response["provenance"]["invocation_policy_revision"] = (
                invocation_decision.policy.revision
            )
        if invocation_decision.request_permit is not None:
            response["request_permit"] = {
                key: value
                for key, value in invocation_decision.request_permit.to_public_dict().items()
                if key
                in {
                    "revision",
                    "state",
                    "issued_at",
                    "expires_at",
                    "consumed_at",
                }
            }
            response["provenance"]["request_permit_revision"] = (
                invocation_decision.request_permit.revision
            )
        if admission_request.invocation_id:
            response["invocation_id"] = admission_request.invocation_id
            response["replay"] = False
        if invocation_decision.invocation is not None:
            try:
                await context.invocation_policies.complete(
                    owner_subject=grantor_user_id,
                    authority=authority,
                    invocation_id=admission_request.invocation_id,
                    request_digest=admission_request.request_digest,
                    result=response,
                )
            except Exception:
                LOGGER.exception(
                    "unavailable decision_id=%s reason=invocation_record_unavailable "
                    "service_id=%s resource=%s operation=%s",
                    decision_id,
                    service.service_id,
                    admission_request.resource,
                    admission_request.operation,
                )
                return _denial_response(
                    status_code=503,
                    code="delegated_invocation_record_unavailable",
                    message="The invocation decision could not be recorded.",
                    decision_id=decision_id,
                    retryable=True,
                    details={
                        "access_id": view.registry_access_id,
                        "resource": admission_request.resource,
                        "surface": SURFACE_OUTER,
                        "operation": admission_request.operation,
                        "invocation_id": admission_request.invocation_id,
                    },
                )
    LOGGER.info(
        "allowed decision_id=%s service_id=%s client_id=%s resource=%s operation=%s card_revision=%s catalog_version=%s",
        decision_id,
        service.service_id,
        view.client_id,
        admission_request.resource,
        admission_request.operation,
        view.card_revision,
        result.catalog.version,
    )
    return JSONResponse(response)


__all__ = [
    "AdmissionHostContext",
    "InvocationRecoveryURLBuilder",
    "RequestPermitRecoveryURLBuilder",
    "OperationGrantURLBuilder",
    "handle_delegated_admission",
]
