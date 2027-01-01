# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A catalog row together with what its server says about its tools.

An entry marked ``tools_from_server`` names the server and lists no tool. Whoever
shows or saves a Card asks the server (``tools/list``) and reads the answer here;
from then on the row is like any other: it lists its tools, each with its rights,
and one digest of the access each tool said. A new tool of the server is in it
without a line anywhere else, and unselected until somebody selects it.

What the server says is a wish. This module writes nothing on a Card, and a tool
is left out when it says no access, says it in a form nobody knows, or asks for a
right beyond the ones written on the entry.

The rights come from the server too (``server_rights``): one that the settings don't
declare can be given by the roles the entry names, for that server's tools alone. It
opens nobody's account: the project and the account's person still say yes.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from connection_hub.delegated_credentials.catalog.descriptors import (
    SERVER_TOOLS_REVISION,
    server_row_digest,
    server_tool_digest,
)
from connection_hub.delegated_credentials.named_service_policy import only_through_the_project, project_tool_needs, said_beside_the_tick
from connection_hub.delegated_credentials.oauth.config import (
    OAuthDelegatedCapabilityConfig,
    OAuthDelegatedClientConfig,
    OAuthDelegatedResourceConfig,
    OAuthDelegatedToolConfig,
)
from connection_hub.mcp_tool_access import ToolAccess, read_tool_access
from connection_hub.operation_groups import parse_operation_groups


@dataclass(frozen=True)
class ServerToolsRow(OAuthDelegatedResourceConfig):
    descriptor_revision: str = ""
    descriptor_digest: str = ""
    operation_digests: Mapping[str, str] = field(default_factory=dict)
    access: Mapping[str, ToolAccess] = field(default_factory=dict)


def tool_access_digest(name: str, access: ToolAccess, *, read_only: bool) -> str:
    """What a person's yes to this tool is bound to: its access, not its wording."""
    return server_tool_digest(
        name=name, service_id=access.service_id, grants=access.grants, read_only=read_only,
        stricter_way=access.stricter_way, accounts=[item.to_dict() for item in access.accounts], marks=access.marks())


def says_read_only(tool: Mapping[str, Any]) -> bool:
    """Only a tool that says so reads; everything else counts as writing."""
    annotations = tool.get("annotations")
    return isinstance(annotations, Mapping) and annotations.get("readOnlyHint") is True


def read_server_tool(tool: Any) -> tuple[str, ToolAccess, str] | None:
    """``(name, access, digest)`` of one tool as ``tools/list`` gives it, or ``None``."""
    if not isinstance(tool, Mapping):
        return None
    name = tool.get("name")
    access = read_tool_access(tool)
    if not isinstance(name, str) or not name.strip() or name != name.strip() or access is None:
        return None
    return name, access, tool_access_digest(name, access, read_only=says_read_only(tool))


def row_with_server_tools(
    row: OAuthDelegatedResourceConfig, tools: Iterable[Any]
) -> OAuthDelegatedResourceConfig:
    """``row`` with the tools its server just said. A row without the mark is returned as it is."""
    if not row.tools_from_server:
        return row
    ceiling = set(row.grants)
    said: dict[str, OAuthDelegatedToolConfig] = {}
    accesses: dict[str, ToolAccess] = {}
    digests: dict[str, str] = {}
    twice: set[str] = set()
    for tool in tools or ():
        read = read_server_tool(tool)
        if read is None:
            continue
        name, access, digest = read
        if name in said:
            twice.add(name)
        if ceiling and not set(access.grants) <= ceiling:
            continue
        said[name] = OAuthDelegatedToolConfig(
            name=name,
            label=str(tool.get("title") or name),
            description=said_beside_the_tick(tool.get("description"), access.asked_only),
            grants=access.grants,
            group=access.service_id,
            project_needs=project_tool_needs(access.to_dict()),
            project_door_only=only_through_the_project(access.to_dict()),
            asked_only=access.asked_only,
            for_host=access.for_host,
        )
        accesses[name], digests[name] = access, digest
    for name in twice:  # two answers for one name are none
        said.pop(name, None), accesses.pop(name, None), digests.pop(name, None)
    grants = row.grants or tuple(sorted({grant for tool in said.values() for grant in tool.grants}))
    digest = server_row_digest(
        resource=row.resource, grants=grants, identity_scope=row.identity_scope, operations=digests)
    values = {item.name: getattr(row, item.name) for item in dataclasses.fields(OAuthDelegatedResourceConfig)}
    values.update(grants=grants, tools=tuple(said.values()), tools_from_server=False,
                  operation_groups=parse_operation_groups(said_services(accesses[name] for name in said)))
    return ServerToolsRow(
        **values,
        descriptor_revision=f"{SERVER_TOOLS_REVISION}{digest[:16]}",
        descriptor_digest=digest,
        operation_digests=digests,
        access=accesses,
    )


def rights_of_servers(declared: Iterable[str], entries: Iterable[tuple[bool, Iterable[str]]]) -> frozenset[str]:
    """The rights that count because a server says them. ``entries``: for each entry whether its server's word counts, and the
    rights of its tools. A declared one keeps its own rule. A name that any other entry uses, a role of the platform
    (``kdcube…``) and a pattern never come from a server."""
    said: set[str] = set()
    others = set(declared)
    for counts, rights in entries:
        (said if counts else others).update(rights)
    return frozenset(right for right in said - others if "*" not in right and not right.lower().startswith("kdcube"))


def server_rights(config: OAuthDelegatedClientConfig) -> OAuthDelegatedClientConfig:
    """``config``, whose rows hold what their servers said, with the rights only they name."""
    def by_server(row: OAuthDelegatedResourceConfig) -> bool:
        return isinstance(row, ServerToolsRow) and bool(row.delegable_roles)

    counting = rights_of_servers((item.grant for item in config.capabilities), (
        (by_server(row), {*(() if by_server(row) else row.grants), *(grant for tool in row.tools for grant in tool.grants)})
        for row in config.resources))
    found: dict[str, tuple[set[str], list[str]]] = {}
    for row in config.resources:
        for tool in row.tools:
            for right in counting.intersection(tool.grants):
                roles, names = found.setdefault(right, (set(row.delegable_roles), []))
                roles.intersection_update(row.delegable_roles)   # two servers with one name: who may give both
                names.append(tool.label)
    if not found:
        return config
    return dataclasses.replace(config, capabilities=(*config.capabilities, *(
        OAuthDelegatedCapabilityConfig(grant=right, label=", ".join(names), delegable_roles=tuple(sorted(roles)), from_server=True)
        for right, (roles, names) in sorted(found.items()))))


def said_services(accesses: Iterable[ToolAccess]) -> dict[str, dict[str, Any]]:
    """The services the tools name, as headings: in the order in which the server names them first."""
    found: dict[str, dict[str, Any]] = {}
    for access in accesses:
        group = found.setdefault(access.service_id, {"label": access.service_label, "order": len(found)})
        if access.several_accounts:
            group["several_accounts"] = True
    return found


__all__ = [
    "ServerToolsRow",
    "rights_of_servers",
    "said_services",
    "server_rights",
    "read_server_tool",
    "row_with_server_tools",
    "says_read_only",
    "tool_access_digest",
]
