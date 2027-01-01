from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from connection_hub.bundle_operations import normalize_bundle_operation_result
from connection_hub.delegated_credentials.agent_launch_consent import (
    AgentLaunchConsentError,
    AgentLaunchScope,
    PostgresAgentLaunchConsent,
)
from connection_hub.delegated_credentials import agent_launch_consent as consent_package
try:
    from connection_hub.delegated_credentials.card_succession import PostgresCardSuccession
except ImportError:   # the package under this app is older: nobody takes over from another agent yet
    PostgresCardSuccession = None
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import call_bundle_operation, current_peer_caller_bundle_id

from .project_membership import project_membership_config


_OWNER_CHECK = "project_agent_launch_owner_check"
# This app can be reloaded before the package under it is rebuilt: with one that has no such action it is never offered.
HAND_OVER = getattr(consent_package, "HAND_OVER", "")
ROTATE_SHARED = getattr(consent_package, "ROTATE_SHARED", "")
# The actions that give a new agent its Card. Both rest on the worker profile the person saw when they allowed it.
_GIVES_CARD = {"approve", ROTATE_SHARED} - {""}


class OwnerCardsUnavailable(RuntimeError):
    """The person's Cards can't be read now: neither a yes nor a no."""


def launch_consent_store(entrypoint: Any, tenant: str, project: str) -> PostgresAgentLaunchConsent:
    return PostgresAgentLaunchConsent(pool=entrypoint.pg_pool, tenant=tenant, project=project)


def _card_succession_store(entrypoint: Any, tenant: str, project: str) -> Any:
    return PostgresCardSuccession(pool=entrypoint.pg_pool, tenant=tenant, project=project)


card_succession_store = _card_succession_store if PostgresCardSuccession is not None else None


def _refused(code: str, status: int) -> dict[str, Any]:
    return {"ok": False, "error": code, "status": status}


def _unanswered(eligibility: Mapping[str, Any], action: str) -> bool:
    """The project host could not say: neither a yes nor a no. Shown as a no, it would look like nothing is there."""
    if eligibility.get("ok") is True:   # a yes without its person, or without the list that is shown, isn't whole
        owner = eligibility.get("owner_subject")
        return not isinstance(owner, str) or not owner or (action == "read" and not isinstance(eligibility.get("machines"), list))
    status = eligibility.get("status")
    return type(status) is not int or not 400 <= status < 500 or status in (401, 408, 429)   # signed out, too slow, too many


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
            if _unanswered(eligibility, action):
                return _refused("agent_launch_consent_unavailable", 503)
            if action == "read":
                eligible = eligibility.get("ok") is True and eligibility.get("owner_subject") == owner
                # The board names the agents that hold the launch places now, shown beside the number
                in_use = eligibility.get("in_use") if eligible and isinstance(eligibility.get("in_use"), list) else None
                return {"ok": True, "consent": await store.read(project_ref=project_ref, owner_subject=owner),
                        "eligible": eligible, "machines": eligibility.get("machines", []) if eligible else [],
                        **({"in_use": in_use} if in_use is not None else {}),
                        # The project host says whether this person may move the coordinator role; silence is a no.
                        "may_hand_over": bool(HAND_OVER) and eligible and eligibility.get("may_hand_over") is True,
                        # The project host says it can replace an agent of several projects; silence is a no.
                        "may_rotate_shared": bool(ROTATE_SHARED) and card_succession_store is not None and eligible
                        and eligibility.get("may_rotate_shared") is True}
            if eligibility.get("ok") is not True or eligibility.get("owner_subject") != owner:
                return _refused("agent_launch_consent_selected_owner_required", 403)
            if HAND_OVER in scope.actions and eligibility.get("may_hand_over") is not True:
                return _refused("agent_launch_consent_hand_over_not_allowed", 403)
            if scope is not None and _GIVES_CARD.intersection(scope.actions):
                resource = str(eligibility.get("resource") or "")
                if not resource or not callable(approval_profile):
                    return _refused("agent_launch_approval_profile_unavailable", 503)
                prepared = await approval_profile(resource)
                if prepared.get("ok") is not True:
                    return prepared
                selected_profile = {"resource": resource, "catalog_version": prepared["catalog_version"],
                                    "permissions": prepared["permissions"],
                                    # which profile it is for, and how the device is compared (``person_device_approval``)
                                    **{key: prepared[key] for key in ("profile", "match") if key in prepared}}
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
    owner_cards: Callable[..., Awaitable[bool]],
    include_approval_profile: bool = False,
) -> dict[str, Any]:
    """Return one live decision to the project host for a caller it has already checked.

    With ``owner_operation`` the host asks something narrower: do this person's live Cards carry this one operation?
    The answer says ``allowed`` and names the operation; what the person lent for launches is not read, and nothing starts.
    """
    if "owner_operation" in data:
        return await _owner_operation(entrypoint, data, owner_cards=owner_cards)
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


async def _owner_operation(
    entrypoint: Any, data: Mapping[str, Any], *, owner_cards: Callable[..., Awaitable[bool]],
) -> dict[str, Any]:
    asked = {key: data.get(key) for key in ("project_ref", "owner_subject", "resource", "owner_operation")}
    grants = data.get("required_grants")
    if (any(not isinstance(value, str) or not value.strip() or len(value) > 512 for value in asked.values())
            or not isinstance(grants, list) or any(not isinstance(grant, str) or not grant for grant in grants)):
        return _refused("agent_launch_consent_request_invalid", 400)
    operation = asked["owner_operation"]
    try:
        provider = project_membership_config(entrypoint)
        if not provider.provider_bundle_id or current_peer_caller_bundle_id() != provider.provider_bundle_id:
            return _refused("agent_launch_consent_project_host_required", 403)
        allowed = await owner_cards(asked["owner_subject"], asked["project_ref"], asked["resource"], grants,
                                    operation=operation)
    except Exception:
        return _refused("agent_launch_consent_unavailable", 503)
    return {"ok": True, "owner_operation": operation, "allowed": allowed is True}


MAX_POOL = 200


async def agent_launch_pool(
    entrypoint: Any, data: Mapping[str, Any], *, tenant_project: tuple[str, str],
) -> dict[str, Any]:
    """The launch consents in force for the people the project host names, for that host only.

    It carries account names, which the host needs to queue a start and never shows to anyone but their owner. It
    decides nothing: each start still asks ``agent_launch_permission`` for its own machine, account and action.
    """
    project_ref, owners = data.get("project_ref"), data.get("owner_subjects")
    if (not isinstance(project_ref, str) or not project_ref.startswith("work:project:") or len(project_ref) > 256
            or not isinstance(owners, list) or len(owners) > MAX_POOL
            or any(not isinstance(owner, str) or not owner for owner in owners)):
        return _refused("agent_launch_consent_request_invalid", 400)
    try:
        provider = project_membership_config(entrypoint)
        if not provider.provider_bundle_id or current_peer_caller_bundle_id() != provider.provider_bundle_id:
            return _refused("agent_launch_consent_project_host_required", 403)
        if entrypoint.pg_pool is None:
            return _refused("agent_launch_consent_unavailable", 503)
        live = await launch_consent_store(entrypoint, *tenant_project).read_live(
            project_ref=project_ref, owner_subjects=owners) if owners else {}
    except Exception:
        return _refused("agent_launch_consent_unavailable", 503)
    # Beside each consent, whether it could also allow replacing an agent of several projects: the host asks a person for it
    # only then.
    can_rotate = {"may_rotate_shared": True} if ROTATE_SHARED and card_succession_store is not None else {}
    return {"ok": True, "consents": [
        {"owner_subject": owner, "grant_id": consent["grant_id"], "grant_version": consent["version"], **can_rotate,
         **consent["scope"]}
        for owner, consent in sorted(live.items())]}


# What a launch consent's approval profile actually grants, without prose.
WORKER_PROFILE = "worker"


# Fields that only say how a row is shown; every other field of a resource row, of its tools and profiles, and of the
# capabilities its grants name decides admission, so it is compared (fail closed: a new field counts until listed here).
_PRESENTATION_FIELDS = frozenset({
    "label", "description", "group", "person_card", "operation_groups",
    "person_card_operations", "person_member_operations", "person_agent_operations",
})


def _without_presentation(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _without_presentation(item) for key, item in value.items()
                if str(key) not in _PRESENTATION_FIELDS}
    if isinstance(value, (list, tuple)):
        return [_without_presentation(item) for item in value]
    return value


def worker_profile_projection(connections: Any, resource: str, profile: str = WORKER_PROFILE) -> dict[str, Any] | None:
    """What one catalog gives ``resource`` by the profile of this name, and everything about the row that decides admission.

    ``None`` when that catalog declares no such resource or profile. Labels, descriptions and grouping are left out,
    so a wording change leaves it equal; an operation or grant added, removed or moved changes it, and so does any
    authority field of the row (``entry_bound``, ``admin_only``, ``identity_scope``, ``managed_grants``, ...) or of a
    capability its grants name.
    """
    import dataclasses

    from connection_hub.delegated_credentials.oauth.config import oauth_delegated_config_from_connections
    from connection_hub.delegated_credentials.oauth.consent import requested_card_selection
    from connection_hub.delegated_credentials.resource_operations import resolve_declared_resource

    config = oauth_delegated_config_from_connections(connections or {})
    entry, _ = resolve_declared_resource(config, resource)
    if not entry:
        return None
    definition = config.resource_config(entry)
    scope = next((item.scope for item in getattr(definition, "authorization_profiles", ()) if item.name == profile), "")
    if not scope:
        return None
    proposal = requested_card_selection([scope], config=config, resource=entry, full_catalog=False)
    grants = sorted({str(item) for item in proposal["resource_grants"].get(entry) or ()})
    operations = sorted({str(item) for item in proposal["resource_operations"].get(entry) or ()})
    row = dataclasses.asdict(definition)
    # Only what her profile selects: a tool or a profile added beside it is not something she consented to.
    row["tools"] = [tool for tool in row.get("tools") or () if str(tool.get("name")) in operations]
    # ``kind`` is a word for the page after an approval, no right: declaring it leaves her consent as it is. It is taken
    # out here, of the profile only; anywhere else in the row a ``kind`` counts.
    row["authorization_profiles"] = [{key: value for key, value in profile.items() if key != "kind"}
                                     for profile in row.get("authorization_profiles") or ()
                                     if profile.get("scope") == scope]
    capabilities = config.capability_map()
    canonical = lambda value: json.loads(json.dumps(_without_presentation(value), sort_keys=True, default=str))
    return {
        "resource": entry,
        "operations": operations,
        "grants": grants,
        "named_service_operations": canonical(proposal.get("named_service_operations") or {}),
        "row": canonical(row),
        "capabilities": canonical({grant: dataclasses.asdict(capabilities[grant]) if grant in capabilities else None
                                   for grant in grants}),
    }


def launch_profile_whole(*, active: Any, resource: str, permissions: Any, profile: str = WORKER_PROFILE) -> dict[str, Any] | None:
    """Everything the profile gives, as an upper limit: for a yes that nothing has changed under."""
    now = worker_profile_projection(active, resource, profile)
    grants = sorted(set(now["grants"]) & {str(item) for item in permissions or ()}) if now else []
    return {"resource_operations": {now["resource"]: now["operations"]}, "resource_grants": {now["resource"]: grants},
            "named_service_operations": now["named_service_operations"]} if grants and now["operations"] else None


def launch_profile_change(
    *, saved: Any, active: Any, resource: str, permissions: Any, profile: str = WORKER_PROFILE,
) -> dict[str, Any]:
    """What changed for a consent saved under ``saved`` now that ``active`` serves; ``{}`` when nothing it grants did.

    ``saved`` and ``active`` are the two catalogs' ``connections``; ``saved`` is ``None`` when that version is gone.
    ``permissions`` are the grants the person consented to. The answer names the operations and grants that differ,
    so the person is told which part changed.
    """
    if saved is None:
        return {"reason": "baseline_missing"}
    before = worker_profile_projection(saved, resource, profile)
    after = worker_profile_projection(active, resource, profile)
    if before is None or after is None:
        return {"reason": "worker_profile_missing"}
    consented = sorted({str(item) for item in permissions or ()})
    change: dict[str, Any] = {}
    for key in ("operations", "grants"):
        added = sorted(set(after[key]) - set(before[key]))
        removed = sorted(set(before[key]) - set(after[key]))
        if added or removed:
            change[key] = {"added": added, "removed": removed}
    if before["named_service_operations"] != after["named_service_operations"]:
        change["named_service_operations"] = True
    row_fields = sorted(key for key in set(before["row"]) | set(after["row"])
                        if before["row"].get(key) != after["row"].get(key))
    if row_fields:
        change["resource_fields"] = row_fields
    capability_grants = sorted(grant for grant in set(before["capabilities"]) | set(after["capabilities"])
                               if before["capabilities"].get(grant) != after["capabilities"].get(grant))
    if capability_grants:
        change["capabilities"] = capability_grants
    if before["resource"] != after["resource"]:
        change["resource"] = {"before": before["resource"], "after": after["resource"]}
    if consented != after["grants"]:
        change.setdefault("grants", {"added": sorted(set(after["grants"]) - set(consented)),
                                     "removed": sorted(set(consented) - set(after["grants"]))})
    if change:
        change["reason"] = "worker_profile_changed"
    return change


# Row fields the approved selection is compared by one by one; a change in any other field of the row changes the terms
# of everything on it, so nothing of the row can be told to be as approved (a new field counts until listed here).
_ROW_FIELDS_COMPARED_BY_RIGHT = frozenset({"grants", "tools", "authorization_profiles", "managed_grants", "named_services"})


def launch_profile_within(
    *, saved: Any, active: Any, resource: str, permissions: Any, profile: str = WORKER_PROFILE,
) -> dict[str, Any] | None:
    """What of an approval given under ``saved`` still stands under ``active``: the upper limit of a new Card.

    An operation stays when it was approved, still belongs to the profile, is defined as it was, and needs only grants
    that were approved and mean what they meant. Everything else is left out: an operation or grant that is new, one
    that is gone, and one whose definition moved, because how much more it covers cannot be told. ``None`` when nothing
    can be told or nothing remains; the caller then refuses.
    """
    before = worker_profile_projection(saved, resource, profile) if saved is not None else None
    after = worker_profile_projection(active, resource, profile)
    if before is None or after is None or before["resource"] != after["resource"]:
        return None
    old, new = before["row"], after["row"]
    if any(old.get(key) != new.get(key) for key in (set(old) | set(new)) - _ROW_FIELDS_COMPARED_BY_RIGHT):
        return None
    managed_before, managed_after = set(old.get("managed_grants") or ()), set(new.get("managed_grants") or ())
    approved = {
        grant for grant in {str(item) for item in permissions or ()} & set(before["grants"])
        if before["capabilities"].get(grant) == after["capabilities"].get(grant)
        and (grant in managed_before) == (grant in managed_after)
    }
    tools_before = {str(tool["name"]): tool for tool in old.get("tools") or ()}
    operations, grants = [], set()
    for tool in new.get("tools") or ():
        name = str(tool["name"])
        needed = set(tool.get("grants") or new.get("grants") or ())
        previous = tools_before.get(name)
        if previous is None or not needed or not needed <= approved:
            continue
        if {**previous, "grants": None} != {**tool, "grants": None}:
            continue
        operations.append(name)
        grants |= needed
    if not operations:
        return None
    named = {}
    if old.get("named_services") == new.get("named_services"):
        named = before["named_service_operations"]
    return {
        "resource_operations": {after["resource"]: sorted(operations)},
        "resource_grants": {after["resource"]: sorted(grants)},
        "named_service_operations": named,
    }
