from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from connection_hub.bundle_operations import normalize_bundle_operation_result
from connection_hub.delegated_credentials.agent_launch_consent import (
    AgentLaunchConsentError,
    AgentLaunchScope,
    PostgresAgentLaunchConsent,
)
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import call_bundle_operation, current_peer_caller_bundle_id

from .project_membership import project_membership_config


_OWNER_CHECK = "project_agent_launch_owner_check"


def launch_consent_store(entrypoint: Any, tenant: str, project: str) -> PostgresAgentLaunchConsent:
    return PostgresAgentLaunchConsent(pool=entrypoint.pg_pool, tenant=tenant, project=project)


def _refused(code: str, status: int) -> dict[str, Any]:
    return {"ok": False, "error": code, "status": status}


async def agent_launch_consent(
    entrypoint: Any, data: Mapping[str, Any], *, owner: str, tenant_project: tuple[str, str],
    approval_profile: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    project_ref = str(data.get("project_ref") or "")
    action = data.get("action")
    if not project_ref.startswith("work:project:") or len(project_ref) > 256 or action not in ("read", "grant", "revoke"):
        return _refused("agent_launch_consent_request_invalid", 400)
    if entrypoint.pg_pool is None:
        return _refused("agent_launch_consent_unavailable", 503)
    store = launch_consent_store(entrypoint, *tenant_project)
    try:
        selected_profile = None
        if action in ("read", "grant"):
            scope = AgentLaunchScope.from_input(data.get("scope")) if action == "grant" else None
            provider = project_membership_config(entrypoint)
            if not provider.provider_bundle_id:
                return _refused("agent_launch_consent_provider_unavailable", 503)
            eligibility = normalize_bundle_operation_result(_OWNER_CHECK, await call_bundle_operation(
                bundle_id=provider.provider_bundle_id, operation=_OWNER_CHECK,
                data={"project_ref": project_ref, **({"machines": list(scope.machines)} if scope else {})},
            ))
            if action == "read":
                eligible = eligibility.get("ok") is True and eligibility.get("owner_subject") == owner
                return {"ok": True, "consent": await store.read(project_ref=project_ref, owner_subject=owner),
                        "eligible": eligible, "machines": eligibility.get("machines", []) if eligible else []}
            if eligibility.get("ok") is not True or eligibility.get("owner_subject") != owner:
                return _refused("agent_launch_consent_selected_owner_required", 403)
            if scope is not None and "approve" in scope.actions:
                resource = str(eligibility.get("resource") or "")
                if not resource or not callable(approval_profile):
                    return _refused("agent_launch_approval_profile_unavailable", 503)
                prepared = await approval_profile(resource)
                if prepared.get("ok") is not True:
                    return prepared
                selected_profile = {"resource": resource, "catalog_version": prepared["catalog_version"],
                                    "permissions": prepared["permissions"]}
        else:
            scope = None
        consent = await store.save(project_ref=project_ref, owner_subject=owner, scope=scope,
                                   expected_revision=data.get("expected_revision"), approval_profile=selected_profile)
    except AgentLaunchConsentError as exc:
        code = str(exc)
        return _refused(code, 409 if code == "agent_launch_consent_revision_conflict" else 400)
    except Exception:
        return _refused("agent_launch_consent_unavailable", 503)
    return {"ok": True, "consent": consent}


async def agent_launch_permission(
    entrypoint: Any, data: Mapping[str, Any], *, tenant_project: tuple[str, str],
    owner_cards: Callable[[str, str, str, list[str]], Awaitable[bool]],
    include_approval_profile: bool = False,
) -> dict[str, Any]:
    """Return one live decision to the project host for a caller it has already checked."""
    project_ref, owner, machine, runtime, account_fingerprint, action = (
        data.get(key) for key in ("project_ref", "owner_subject", "machine", "runtime", "account_fingerprint", "action")
    )
    if any(not isinstance(value, str) or not value
           for value in (project_ref, owner, machine, runtime, account_fingerprint, action)):
        return _refused("agent_launch_consent_request_invalid", 400)
    resource, required_grants = data.get("resource"), data.get("required_grants")
    if not isinstance(resource, str) or not resource or not isinstance(required_grants, list):
        return _refused("agent_launch_consent_request_invalid", 400)
    try:
        provider = project_membership_config(entrypoint)
        if not provider.provider_bundle_id or current_peer_caller_bundle_id() != provider.provider_bundle_id:
            return _refused("agent_launch_consent_project_host_required", 403)
        if entrypoint.pg_pool is None:
            return _refused("agent_launch_consent_unavailable", 503)
        if not await owner_cards(owner, project_ref, resource, required_grants):
            return _refused("agent_launch_consent_owner_card_required", 403)
        consent = await launch_consent_store(entrypoint, *tenant_project).read(
            project_ref=project_ref, owner_subject=owner, include_approval_profile=include_approval_profile,
        )
        if consent is None or consent["scope"] is None:
            return _refused("agent_launch_consent_required", 403)
        scope = AgentLaunchScope.from_input(consent["scope"])
        if not scope.permits_fingerprint(machine=machine, runtime=runtime, account_fingerprint=account_fingerprint,
                                         action=action, now=datetime.now(timezone.utc)):
            return _refused("agent_launch_consent_outside_scope", 403)
    except Exception:
        return _refused("agent_launch_consent_unavailable", 503)
    result = {"ok": True, "grant_id": consent["grant_id"], "grant_revision": consent["revision"],
              "grant_version": consent["version"], "capacity": scope.capacity,
              "expires_at": scope.expires_at.isoformat() if scope.expires_at is not None else ""}
    if include_approval_profile:
        result["approval_profile"] = consent.get("approval_profile")
    return result
