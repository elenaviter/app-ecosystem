"""Bounded transient inputs sent through the SDK's exact Card route.

Server admission supplies the route; the SDK owns current route, credential
and holding-replica validation. This adapter does not enroll a caller.
"""
from __future__ import annotations

import json
from typing import Any, Callable

RESIDENT_VIEW_INPUT_EVENT = "project.resident.view.input.v1"
RESIDENT_VIEW_INPUT_MAX_BYTES = 16 * 1024


def _require_json_value(value: Any) -> None:
    """Reject coercions such as integer object keys and tuple-to-array conversion."""
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError("A resident input must contain JSON data.")
            _require_json_value(child)
    elif type(value) is list:
        for child in value:
            _require_json_value(child)
    elif type(value) not in (str, int, float, bool, type(None)):
        raise ValueError("A resident input must contain JSON data.")


class ResidentRouteUnavailable(RuntimeError):
    code = "work_resident_route_unavailable"

    def __init__(self) -> None:
        super().__init__("The enrolled machine is not connected on its current authenticated route.")


class ResidentViewPush:
    """Queue an input for one exact route, without a durable payload record."""

    def __init__(
        self,
        *,
        redis: Any,
        tenant: str,
        project: str,
        bundle_id: str,
        relay: Any | None = None,
        publisher_factory: Callable[..., Any] | None = None,
    ) -> None:
        if not all(isinstance(value, str) and value.strip() for value in (tenant, project, bundle_id)):
            raise ValueError("A resident push needs its runtime scope.")
        self.scope = (tenant, project, bundle_id)
        if publisher_factory is None:
            # Server-only composition; the native client has no SDK dependency.
            from kdcube_ai_app.apps.chat.sdk.runtime.data_bus import DataBusLiveSessionPublisher

            publisher_factory = DataBusLiveSessionPublisher
        self.publisher = publisher_factory(
            redis=redis, tenant=tenant, project=project, bundle_id=bundle_id, relay=relay,
        )

    async def notify_input(
        self,
        route: Any,
        *,
        project_ref: str,
        enrollment_id: str,
        generation: int,
        request_id: str,
        payload: dict[str, Any],
    ) -> int:
        if self.scope != tuple(getattr(route, field, None) for field in ("tenant", "project", "bundle_id")):
            raise ResidentRouteUnavailable()
        if (type(generation) is not int or not 1 <= generation <= 2**63 - 1
                or not all(isinstance(value, str) and value.strip() and len(value) <= 512
                           and all(ord(c) >= 32 for c in value)
                           for value in (project_ref, enrollment_id, request_id))):
            raise ValueError("A resident input requires a bounded enrollment and request binding.")
        if type(payload) is not dict:
            raise ValueError("A resident input payload must be an object.")
        # Snapshot before the SDK awaits authority. A caller cannot change the
        # measured input while its recipient is being validated.
        try:
            _require_json_value(payload)
            encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False,
                                 allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise ValueError("A resident input must contain JSON data.") from None
        if len(encoded) > RESIDENT_VIEW_INPUT_MAX_BYTES:
            raise ValueError("A resident input is larger than the live push carries.")
        body = json.loads(encoded)
        try:
            await self.publisher.publish_exact(
                route=route, event_type=RESIDENT_VIEW_INPUT_EVENT,
                data={"schema": RESIDENT_VIEW_INPUT_EVENT, "kind": "view.input",
                      "refs": {"project_ref": project_ref, "enrollment_id": enrollment_id,
                               "generation": str(generation), "request_id": request_id},
                      "payload": body},
            )
        except Exception:
            # Transport/authority errors may contain provider text. Cancellation
            # propagates; ordinary failures expose only the fixed public code.
            raise ResidentRouteUnavailable() from None
        return 1  # Queued, not a delivery acknowledgement.


__all__ = ["RESIDENT_VIEW_INPUT_EVENT", "RESIDENT_VIEW_INPUT_MAX_BYTES",
           "ResidentRouteUnavailable", "ResidentViewPush"]
