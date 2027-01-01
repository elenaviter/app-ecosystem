# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Current-catalog authorization for governed delegated calls.

Effective authority is the stored card selection intersected with the active
catalog. The card side is checked by the surface that owns it; this module owns
the catalog side and produces the structured denial when a stored capability is
no longer offered.

Inputs are explicit: a capability path is never inferred from a tool name.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from connection_hub.delegated_credentials.cards.model import CardAuthority
from connection_hub.delegated_credentials.catalog.check_view import CheckCatalog
from connection_hub.delegated_credentials.catalog.models import (
    CatalogDocument,
)
from connection_hub.delegated_credentials.controls.attribution import (
    CARD_ROLE_CALLER,
    CARD_ROLE_CONTROL,
    CardBoundaryAttribution,
    ResolvedCardComposition,
    attribute_card_boundary,
)
from connection_hub.delegated_credentials.named_service_policy import (
    boundary_permits_operation,
    configured_named_service_operations,
)
from connection_hub.delegated_credentials.oauth.config import (
    oauth_delegated_config_from_connections,
)
from connection_hub.delegated_credentials.resource_operations import (
    operations_for_resource,
    resource_matches,
)

CAPABILITY_RESOURCE = "resource"
CAPABILITY_RESOURCE_CLAIM = "resource_claim"
CAPABILITY_OUTER_OPERATION = "outer_operation"
CAPABILITY_NAMED_SERVICE_NAMESPACE = "named_service_namespace"
CAPABILITY_NAMED_SERVICE_OPERATION = "named_service_operation"

CAPABILITY_KINDS = (
    CAPABILITY_RESOURCE,
    CAPABILITY_RESOURCE_CLAIM,
    CAPABILITY_OUTER_OPERATION,
    CAPABILITY_NAMED_SERVICE_NAMESPACE,
    CAPABILITY_NAMED_SERVICE_OPERATION,
)

DENIAL_CODE = "delegated_capability_no_longer_available"
DENIAL_REASON = "current_catalog_excludes_requested_capability"
DENIAL_WHERE = "delegated_catalog.authorization"
NOT_GRANTED_CODE = "delegated_capability_not_granted"
NOT_GRANTED_REASON = "card_does_not_cover_requested_capability"
NOT_GRANTED_WHERE = "delegated_card.authorization"
UNAVAILABLE_CODE = "temporarily_unavailable"
UNAVAILABLE_WHERE = "delegated_catalog.resolution"

# The two sides of the same contract. A removal is addressed to whoever
# configures the deployment; a card that never covered the capability is
# addressed to its grantor, who can widen it. Saying which one it is, in words,
# is the point: a reasoning consumer that reads "not available" for both
# advises revoking a working card to recover something no consent can restore.
_MESSAGES = {
    CAPABILITY_RESOURCE: "This deployment no longer offers the requested resource. Granting more access cannot restore it.",
    CAPABILITY_RESOURCE_CLAIM: "This deployment no longer offers the requested resource claim. Granting more access cannot restore it.",
    CAPABILITY_OUTER_OPERATION: "This deployment no longer offers the requested operation. Granting more access cannot restore it.",
    CAPABILITY_NAMED_SERVICE_NAMESPACE: "This deployment no longer offers the requested named-service namespace. Granting more access cannot restore it.",
    CAPABILITY_NAMED_SERVICE_OPERATION: "This deployment no longer offers the requested named-service operation. Granting more access cannot restore it.",
}

_NOT_GRANTED_MESSAGES = {
    CAPABILITY_RESOURCE: "The delegated access card does not cover the requested resource. Its grantor can add it in Connection Hub.",
    CAPABILITY_RESOURCE_CLAIM: "The delegated access card does not carry the requested resource claim. Its grantor can add it in Connection Hub.",
    CAPABILITY_OUTER_OPERATION: "The delegated access card does not cover the requested operation. Its grantor can add it in Connection Hub.",
    CAPABILITY_NAMED_SERVICE_NAMESPACE: "The delegated access card does not cover the requested named-service namespace. Its grantor can add it in Connection Hub.",
    CAPABILITY_NAMED_SERVICE_OPERATION: "The delegated access card does not cover the requested named-service operation. Its grantor can add it in Connection Hub, under this card's named-service operations.",
}

_CONTROL_NOT_GRANTED_MESSAGES = {
    CAPABILITY_RESOURCE: "The linked Control Card excludes the requested resource.",
    CAPABILITY_RESOURCE_CLAIM: "The linked Control Card excludes the requested resource claim.",
    CAPABILITY_OUTER_OPERATION: "The linked Control Card excludes the requested operation.",
    CAPABILITY_NAMED_SERVICE_NAMESPACE: "The linked Control Card excludes the requested named-service namespace.",
    CAPABILITY_NAMED_SERVICE_OPERATION: "The linked Control Card excludes the requested named-service operation.",
}

# What an agent tells its user when the Control blocks a request. The
# owner's consent cannot lift it, so the agent must not offer that.
_CONTROL_BLOCKED_NEXT_STEP = (
    "This is limited by the agent's Control (set by its administrator or its "
    "app's descriptor), not by a missing user permission. The user cannot grant "
    "it here; tell them an administrator of this app can allow it."
)

_COMPOSED_NOT_GRANTED_MESSAGES = {
    CAPABILITY_RESOURCE: "The Caller Card and linked Control Card both exclude the requested resource.",
    CAPABILITY_RESOURCE_CLAIM: "The Caller Card and linked Control Card both exclude the requested resource claim.",
    CAPABILITY_OUTER_OPERATION: "The Caller Card and linked Control Card both exclude the requested operation.",
    CAPABILITY_NAMED_SERVICE_NAMESPACE: "The Caller Card and linked Control Card both exclude the requested named-service namespace.",
    CAPABILITY_NAMED_SERVICE_OPERATION: "The Caller Card and linked Control Card both exclude the requested named-service operation.",
}

# Fields each kind must carry, so a denial is actionable on its own.
_REQUIRED_PATH = {
    CAPABILITY_RESOURCE: ("resource",),
    CAPABILITY_RESOURCE_CLAIM: ("resource", "claim"),
    CAPABILITY_OUTER_OPERATION: ("resource", "surface", "outer_operation"),
    CAPABILITY_NAMED_SERVICE_NAMESPACE: ("resource", "surface", "namespace"),
    CAPABILITY_NAMED_SERVICE_OPERATION: ("resource", "surface", "namespace", "operation"),
}

# Carried in addition when the surface knows them.
_OPTIONAL_PATH = {
    CAPABILITY_NAMED_SERVICE_NAMESPACE: ("outer_operation",),
    CAPABILITY_NAMED_SERVICE_OPERATION: ("outer_operation",),
}


def _clean(value: Any) -> str:
    return str(value or "").strip()


@dataclass(frozen=True)
class CardProvenance:
    """Non-secret card identity carried into a denial."""

    access_id: str = ""
    card_revision: int = 0
    catalog_version: str = ""


@dataclass(frozen=True)
class CapabilityRequest:
    """One capability path, as the calling surface parsed it.

    ``resource`` is the configured selector that matched; ``request_resource``
    is the concrete URL the caller targeted.
    """

    kind: str
    resource: str = ""
    request_resource: str = ""
    surface: str = ""
    outer_operation: str = ""
    claim: str = ""
    namespace: str = ""
    operation: str = ""

    def path(self) -> dict[str, Any]:
        fields = {
            "kind": self.kind,
            "resource": _clean(self.resource),
            "request_resource": _clean(self.request_resource),
            "surface": _clean(self.surface),
            "outer_operation": _clean(self.outer_operation),
            "claim": _clean(self.claim),
            "namespace": _clean(self.namespace),
            "operation": _clean(self.operation),
        }
        carried = {
            "kind",
            "request_resource",
            *_REQUIRED_PATH.get(self.kind, ()),
            *_OPTIONAL_PATH.get(self.kind, ()),
        }
        return {key: value for key, value in fields.items() if value and key in carried}


def card_permits_capability(
    card: CardAuthority,
    request: CapabilityRequest,
) -> bool:
    """Read one raw Card using the same dimensions as effective admission."""

    request_resource = _clean(request.request_resource or request.resource)
    if request.kind == CAPABILITY_RESOURCE:
        return any(
            resource_matches(resource, request_resource)
            for resource in card.resource_grants
        )
    if request.kind == CAPABILITY_RESOURCE_CLAIM:
        held = {
            _clean(claim)
            for resource, claims in card.resource_grants.items()
            if resource_matches(resource, request_resource)
            for claim in claims
            if _clean(claim)
        }
        return _clean(request.claim) in held
    if request.kind == CAPABILITY_OUTER_OPERATION:
        selected = operations_for_resource(
            card.resource_operations,
            request_resource,
            matched_resource=_clean(request.resource),
        )
        return _clean(request.outer_operation) in set(selected)

    named_services = configured_named_service_operations(card.named_services)
    namespace = _clean(request.namespace).lower().rstrip(":")
    if request.kind == CAPABILITY_NAMED_SERVICE_NAMESPACE:
        return namespace in named_services
    if request.kind == CAPABILITY_NAMED_SERVICE_OPERATION:
        return boundary_permits_operation(
            card.named_services,
            namespace=namespace,
            operation=_clean(request.operation),
        ) and card.named_service_operations.selects(
            resource=request_resource, namespace=namespace, operation=_clean(request.operation))
    return False


def _card_boundary_attribution(
    composition: ResolvedCardComposition | None,
    request: CapabilityRequest,
) -> CardBoundaryAttribution | None:
    if composition is None:
        return None
    return attribute_card_boundary(
        composition,
        permits=lambda card: card_permits_capability(card, request),
    )


class ActiveCatalogCapabilities:
    """What the active catalog offers, read through the delegated-config reader."""

    def __init__(self, document: CatalogDocument | CheckCatalog) -> None:
        self._document = document
        self._config = (
            document.config if isinstance(document, CheckCatalog)
            else oauth_delegated_config_from_connections(document.connections)
        )

    @property
    def version(self) -> str:
        return self._document.version

    def resource_config(self, request: CapabilityRequest) -> Any:
        # The card's own selector selects the row, falling back to the request
        # URL only when the caller supplies no selector. Judging a card by the
        # URL lets the all-resource admin row answer for a door the deployment
        # withdrew, which would leave the bearer holding authority nobody can
        # take away through the catalog.
        row = self._config.card_selector_config(
            _clean(request.resource),
            request_resource=_clean(request.request_resource),
        )
        if isinstance(self._document, CheckCatalog):
            self._document.require_read(row)
        return row

    def entry_bound(self, *, resource: str, request_resource: str = "") -> bool:
        """Whether an entry-bound row governs this Card key or request, in any row order."""
        from connection_hub.delegated_credentials.entry_binding import entry_bound_row

        return entry_bound_row(
            getattr(self._config, "resources", ()) or (),
            resource=_clean(resource),
            request_resource=_clean(request_resource),
        )

    def decided_by_project(self, request_resource: str) -> tuple[Any, ...]:
        """The rows each project decides about that serve this called address, in any row order."""
        rows = tuple(row for row in self._config.resources
                     if row.project_decides and resource_matches(row.resource, request_resource))
        if isinstance(self._document, CheckCatalog):
            for row in rows:
                self._document.require_read(row)
        return rows

    def tools_called(self, request_resource: str, operation: str) -> tuple[Any, ...]:
        """What every row that serves this called address says of the tool, in any row order. The short form (``check_view``) keeps
        the tools with a mark of the own door for each row, so here also a row counts that wasn't read whole."""
        return tuple(tool for row in self._config.resources if resource_matches(row.resource, request_resource)
                     for tool in row.tools or () if tool.name == operation)

    def resource_claims(self, request: CapabilityRequest) -> frozenset[str]:
        """The claim ceiling the active catalog still allows for this resource."""
        resource_cfg = self.resource_config(request)
        if resource_cfg is None:
            return frozenset()
        return frozenset(_clean(grant) for grant in (resource_cfg.grants or ()) if _clean(grant))

    def offered_claims(self, request: CapabilityRequest, held: Iterable[str]) -> frozenset[str]:
        """Those of the ``held`` claims that the active catalog still allows for this resource."""
        held = frozenset(_clean(grant) for grant in held or () if _clean(grant))
        resource_cfg = self.resource_config(request)
        if resource_cfg is not None and not getattr(resource_cfg, "bounds_claims", True):
            return held
        return held & self.resource_claims(request)

    def permits(self, request: CapabilityRequest) -> bool:
        """Whether the active catalog still offers this capability.

        Each dimension is read as the code reads it, not as a general rule:

        - claims: bounded by the row's ``grants``, which the parser derives from
          its tools and namespaces when they are not written. A row that
          publishes no claim publishes none, and ``resource_claims`` — the other
          reader of this ceiling, which the guard reduces stored claims through
          — must agree with this branch;
        - outer operations: the all-resource row ``*`` carries no ceiling,
          because its operations come from endpoint policy rather than the
          catalog. The same holds for a row whose server says its tools itself
          (``tools_from_server``): the Card's own ticks bound it, and a tool the
          server doesn't have is refused by the server. Every other row is
          bounded by the tools it publishes, and a block that was emptied or
          deleted publishes none;
        - named services: bounded by the published namespaces always. An absent
          or empty block publishes nothing; unlike outer tools there is no
          second source for an inner operation.
        """
        resource_cfg = self.resource_config(request)
        if resource_cfg is None:
            return False
        if request.kind == CAPABILITY_RESOURCE:
            return True
        if request.kind == CAPABILITY_RESOURCE_CLAIM:
            if not getattr(resource_cfg, "bounds_claims", True):
                return bool(_clean(request.claim))
            configured = {_clean(grant) for grant in (resource_cfg.grants or ())}
            return _clean(request.claim) in configured
        if request.kind == CAPABILITY_OUTER_OPERATION:
            if _clean(getattr(resource_cfg, "resource", "")).rstrip("/") == "*":
                return True
            if getattr(resource_cfg, "tools_from_server", False):
                return bool(_clean(request.outer_operation))
            configured = {
                _clean(getattr(tool, "name", "")) for tool in (resource_cfg.tools or ())
            }
            return _clean(request.outer_operation) in configured
        namespaces = configured_named_service_operations(resource_cfg.named_services)
        namespace = _clean(request.namespace).lower().rstrip(":")
        if request.kind == CAPABILITY_NAMED_SERVICE_NAMESPACE:
            return bool(namespace) and namespace in namespaces
        if request.kind == CAPABILITY_NAMED_SERVICE_OPERATION:
            operation = _clean(request.operation)
            return bool(operation) and operation in namespaces.get(namespace, set())
        return False


def capability_denial(
    *,
    catalog: ActiveCatalogCapabilities,
    provenance: CardProvenance,
    request: CapabilityRequest,
) -> dict[str, Any]:
    """The structured 403 body for a capability the catalog no longer offers."""
    return {
        "ok": False,
        "error": {
            "code": DENIAL_CODE,
            "message": _MESSAGES.get(request.kind, _MESSAGES[CAPABILITY_RESOURCE]),
            "where": DENIAL_WHERE,
            "retryable": False,
        },
        "ret": {
            "reason": DENIAL_REASON,
            "access_id": _clean(provenance.access_id),
            "card_revision": int(provenance.card_revision or 0),
            "requested_capability": request.path(),
            "card_catalog_version": _clean(provenance.catalog_version),
            "active_catalog_version": catalog.version,
            "recovery": {
                "action": "refresh_discovery_or_review_delegated_access",
                "retry_same_request": False,
                # The design's retry meaning, machine-readable: "Do not blindly
                # retry and do not request more user consent."
                "request_user_consent": False,
            },
        },
    }


def card_boundary_denial(
    *,
    provenance: CardProvenance,
    request: CapabilityRequest,
    delegable: bool = True,
    card_composition: ResolvedCardComposition | None = None,
) -> dict[str, Any]:
    """The structured 403 body for a capability the CARD does not cover.

    The mirror of ``capability_denial``: the active catalog still offers this,
    so a remedy exists and the grantor owns it. ``delegable=False`` says the
    deployment does not allow this capability to be asked for here, which
    changes the answer from "ask for it" to "nobody here can grant it".
    """
    message = _NOT_GRANTED_MESSAGES.get(
        request.kind, _NOT_GRANTED_MESSAGES[CAPABILITY_RESOURCE]
    )
    recovery: dict[str, Any] = {
        "action": (
            "grant_capability_in_delegated_access"
            if delegable
            else "capability_not_delegable_here"
        ),
        "retry_same_request": False,
        "request_user_consent": bool(delegable),
    }
    attribution = _card_boundary_attribution(card_composition, request)
    public_attribution: dict[str, object] | None = None
    if attribution is not None and attribution.reliable and attribution.blocking_cards:
        public_attribution = attribution.to_public_dict()
        roles = {card.role for card in attribution.blocking_cards}
        if roles == {CARD_ROLE_CONTROL}:
            message = _CONTROL_NOT_GRANTED_MESSAGES.get(
                request.kind,
                _CONTROL_NOT_GRANTED_MESSAGES[CAPABILITY_RESOURCE],
            )
            recovery = {
                "action": "review_blocking_control_card",
                "retry_same_request": False,
                "request_user_consent": False,
                "edit_route_available": False,
                "next_step": _CONTROL_BLOCKED_NEXT_STEP,
            }
            blocker = attribution.single_blocker
            if blocker is not None:
                recovery["target_card_role"] = CARD_ROLE_CONTROL
                recovery["target_access_id"] = blocker.access_id
        elif roles != {CARD_ROLE_CALLER}:
            message = _COMPOSED_NOT_GRANTED_MESSAGES.get(
                request.kind,
                _COMPOSED_NOT_GRANTED_MESSAGES[CAPABILITY_RESOURCE],
            )
            recovery = {
                "action": "review_blocking_cards",
                "retry_same_request": False,
                "request_user_consent": False,
                "edit_route_available": False,
                "next_step": _CONTROL_BLOCKED_NEXT_STEP,
            }
    elif card_composition is not None:
        # A disagreement between the raw participants and the effective result
        # is not a basis for sending a person to either editor.
        recovery = {
            "action": "review_composed_delegated_access",
            "retry_same_request": False,
            "request_user_consent": False,
            "edit_route_available": False,
        }

    ret: dict[str, Any] = {
        "reason": NOT_GRANTED_REASON,
        "access_id": _clean(provenance.access_id),
        "card_revision": int(provenance.card_revision or 0),
        "requested_capability": request.path(),
        "card_catalog_version": _clean(provenance.catalog_version),
        "recovery": recovery,
    }
    if public_attribution is not None:
        ret["authority_composition"] = public_attribution
        blocker = attribution.single_blocker if attribution is not None else None
        if blocker is not None:
            ret["blocking_card"] = blocker.to_public_dict()

    return {
        "ok": False,
        "error": {
            "code": NOT_GRANTED_CODE,
            "message": message,
            "where": NOT_GRANTED_WHERE,
            "retryable": False,
        },
        "ret": ret,
    }


def catalog_unavailable_denial(reason: str = "") -> dict[str, Any]:
    """The structured 503 body for a catalog that cannot be established."""
    return {
        "ok": False,
        "error": {
            "code": UNAVAILABLE_CODE,
            "message": "The current delegated-service catalog is unavailable.",
            "where": UNAVAILABLE_WHERE,
            "retryable": True,
        },
        "ret": {"reason": _clean(reason) or "catalog_unavailable"},
    }


def authorize_current_capability(
    *,
    catalog: ActiveCatalogCapabilities,
    provenance: CardProvenance,
    request: CapabilityRequest,
) -> dict[str, Any] | None:
    """``None`` when the active catalog still offers the capability."""
    if catalog.permits(request):
        return None
    return capability_denial(catalog=catalog, provenance=provenance, request=request)


def denial_is_capability_removed(payload: Mapping[str, Any] | None) -> bool:
    error = (payload or {}).get("error")
    error = error if isinstance(error, Mapping) else {}
    return str(error.get("code") or "") == DENIAL_CODE


def denial_is_capability_not_granted(payload: Mapping[str, Any] | None) -> bool:
    error = (payload or {}).get("error")
    error = error if isinstance(error, Mapping) else {}
    return str(error.get("code") or "") == NOT_GRANTED_CODE


__all__ = [
    "CAPABILITY_KINDS",
    "CAPABILITY_NAMED_SERVICE_NAMESPACE",
    "CAPABILITY_NAMED_SERVICE_OPERATION",
    "CAPABILITY_OUTER_OPERATION",
    "CAPABILITY_RESOURCE",
    "CAPABILITY_RESOURCE_CLAIM",
    "DENIAL_CODE",
    "DENIAL_REASON",
    "NOT_GRANTED_CODE",
    "NOT_GRANTED_REASON",
    "ActiveCatalogCapabilities",
    "CapabilityRequest",
    "CardProvenance",
    "authorize_current_capability",
    "capability_denial",
    "card_permits_capability",
    "card_boundary_denial",
    "catalog_unavailable_denial",
    "denial_is_capability_not_granted",
    "denial_is_capability_removed",
]
