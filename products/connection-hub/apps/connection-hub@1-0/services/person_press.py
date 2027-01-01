# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Operations a person presses in the browser take no call from another application's server.

A browser's POST to such an operation carries a one-time CSRF token. The platform asks no token of a call between
applications, so without this check any installed application could press in the name of the person who uses it. The rule
covers every operation declared with ``csrf=True``, new ones included, and the reads in ``OWN_EYES``, and is asked before
anything else. The answer to a
consent question arrives on the public OAuth path, which declares no token, and asks the same (``by_an_application``). The platform names the calling application itself; nothing in the request can.
"""

from __future__ import annotations

import functools
import inspect
import logging
from collections.abc import Callable
from typing import Any

from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import current_peer_caller_bundle_id

LOGGER = logging.getLogger("connection_hub.person_press")
REFUSED = "person_press_required"

# The application that owns the projects calls these from its server while the person uses it: it draws the page, and it
# decides on projects. Only the one this deployment names (``provider_bundle_id``) may.
PROJECT_HOST = frozenset({
    "agent_card_share", "agent_card_shares", "agent_card_unshare",
    "control_card_attach", "control_card_create", "control_card_detach", "control_card_get", "control_card_revoke",
    "control_card_update",
    "delegated_access_add_operations", "delegated_access_apply_profile", "delegated_access_revoke",
    "project_agent_card_add_operations", "project_agent_card_apply_profile",
    "project_control_card_attach", "project_control_card_detach", "project_control_card_get", "project_control_card_update",
    "project_person_control_bind_invitation", "project_person_control_create", "project_person_control_get",
    "project_person_control_revoke", "project_person_control_update", "project_person_controls_get",
    "project_person_github_key_status", "project_person_my_card_seed",
})
# No press: applications are the callers these are made for, and each brings its own proof.
ANY_APPLICATION = frozenset({"named_service", "connection_edge_challenge_claim"})
# Only read, so they carry no token, but they show what a person's own mail and files hold: for that person's browser alone.
OWN_EYES = frozenset({"waiting_calls_list", "waiting_call_look", "waiting_call_file"})


def by_an_application(what: str) -> bool:
    """Whether another application's server makes this call, which only a person's browser may."""
    caller = current_peer_caller_bundle_id()
    if caller:
        LOGGER.warning("[connection-hub.person-press] refused operation=%s caller=%s", what, caller)
    return bool(caller)


def guarded(declare: Callable[..., Any], *, project_host: Callable[[Any], str]) -> Callable[..., Any]:
    """The platform's ``api`` decorator, with the check in front of every operation it is for."""

    def api(**declared: Any) -> Callable[[Any], Any]:
        registered = declare(**declared)
        alias = str(declared.get("alias") or "")
        if not (declared.get("csrf") or alias in OWN_EYES) or alias in ANY_APPLICATION:
            return registered

        def wrap(handler: Any) -> Any:
            if not inspect.iscoroutinefunction(handler):
                raise TypeError(f"{alias}: an operation a person presses is a coroutine")

            @functools.wraps(handler)
            async def pressed(self: Any, *args: Any, **kwargs: Any) -> Any:
                caller = current_peer_caller_bundle_id()
                if caller and not (alias in PROJECT_HOST and caller == project_host(self)):
                    LOGGER.warning("[connection-hub.person-press] refused operation=%s caller=%s", alias, caller)
                    return {"ok": False, "error": REFUSED, "status": 403}
                return await handler(self, *args, **kwargs)

            return registered(pressed)

        return wrap

    return api


__all__ = ["ANY_APPLICATION", "OWN_EYES", "PROJECT_HOST", "REFUSED", "by_an_application", "guarded"]
