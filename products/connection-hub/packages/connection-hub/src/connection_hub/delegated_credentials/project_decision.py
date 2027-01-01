# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Catalog rows each project decides about: a tool there needs the project's own yes.

A project's rule for joining Cards can let an agent's own Card count beside the project's ("either one").
For a row marked ``project_decides`` that isn't enough: the project's own Card must name exactly this
row and this tool, with the rights the tool needs, and the tool must be one a project can allow at all. The address that is called finds the row, never the
Card's own line, so a wider line on a Card changes nothing. Whatever can't be read refuses.

Some tools a project allows only through its own door: that one checks to whom a message goes and counts it, and this address
can't. Here they are refused to every caller under a project, also when its Card names them. The Card that such a door itself
calls with stands under no project.

Two marks come before all of this, for every caller and every row: a tool that works only where its account's owner is asked first
(``asked_only``) and one that answers only the door that asks (``for_host``). Only the Card of that door opens them. An operation inside a named service that says
so isn't offered there at all (``without_asked_only``).

A row that leaves its tools to the server (``tools_from_server``) lists none. There the endpoint's declaration says what
a tool needs, read the same way; a tool that isn't declared is refused.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from connection_hub.delegated_credentials.controls.attribution import ResolvedCardComposition
from connection_hub.delegated_credentials.named_service_policy import (
    INSIDE_A_PROJECT, PROJECT_ISSUER_KIND, is_loan_client, named_service_denial, under_project,
)

PROJECT_DOES_NOT_ALLOW = "project_does_not_allow"
PROJECT_DOOR_ONLY = "project_door_only"
ASKED_ONLY = "asked_only"


def from_own_door(composition: ResolvedCardComposition | None) -> bool:
    """Whether the call comes from the door that has asked: from its own Card, never one that only stands above it."""
    return is_loan_client(getattr(getattr(composition, "caller_card", None), "client_id", ""))


def project_refusal(catalog: Any, composition: ResolvedCardComposition | None, *, request_resource: str,
                    operation: str, declared: Mapping[str, Any] | None = None) -> str:
    """Why the project above the caller, if there is one, refuses this operation at the called address; "" when it doesn't.

    ``declared`` are the endpoint's own tool policies."""
    rows, said = catalog.decided_by_project(request_resource), declared or {}
    if not from_own_door(composition):
        named = (said.get(operation), *catalog.tools_called(request_resource, operation))
        if any(getattr(one, "asked_only", False) for one in named):
            return ASKED_ONLY
        if any(getattr(one, "for_host", False) for one in named):
            return PROJECT_DOOR_ONLY
    if composition is None and rows:   # an old sign-in without a Card can't say whether a project stands above it
        return PROJECT_DOES_NOT_ALLOW
    if composition is None or not under_project(composition):
        return ""
    if not all(_named(composition.project_control, row, operation, said) for row in rows):
        return PROJECT_DOES_NOT_ALLOW
    return PROJECT_DOOR_ONLY if any(getattr(_tool(row, operation, said), "project_door_only", True) for row in rows) else ""


def _tool(row: Any, operation: str, declared: Mapping[str, Any]) -> Any:
    if row.tools_from_server:
        return declared.get(operation)
    return next((one for one in row.tools if one.name == operation), None)


def _named(control: Any, row: Any, operation: str, declared: Mapping[str, Any]) -> bool:
    tool = _tool(row, operation, declared)
    # Operations inside a named service are decided elsewhere, so such a row can't be judged here.
    if control is None or tool is None or any(row.named_services.values()):
        return False
    if tool.project_needs is not None:
        rights = tool.project_needs[0]
    elif tool.project_door_only and tool.grants:   # refused in any case; the project's yes only decides which reason is said
        rights = tuple(tool.grants)
    else:
        return False
    return (operation in tuple((control.resource_operations or {}).get(row.resource) or ())
            and set(rights) <= set((control.resource_grants or {}).get(row.resource) or ()))


__all__ = ["named_service_denial", "ASKED_ONLY", "PROJECT_DOES_NOT_ALLOW", "PROJECT_DOOR_ONLY", "PROJECT_ISSUER_KIND", "from_own_door", "project_refusal", "under_project"]
