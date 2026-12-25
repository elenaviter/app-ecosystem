# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""User-owned resources: the caller's own connectors.

A Card holds two classes of authority (delegated-cards.md, "Two classes of
authority"). Application capability is bounded by a Control. A user-owned
resource (an exact custom MCP or A2A connector, ``urn:connection-hub:remote-mcp:<id>``
or ``urn:connection-hub:remote-a2a:<id>``) is granted only by its owner's own
Card and bounded by a resource family; no Control's grant list ever
contributes one. This is the Hub's one predicate for that class.
"""

from __future__ import annotations

from connection_hub.remote_a2a.models import connector_id_from_resource as a2a_connector_id_from_resource
from connection_hub.remote_mcp.models import connector_id_from_resource as mcp_connector_id_from_resource

# The connector kinds a family switches (controls/project_mcp_family.FAMILY_KINDS uses the same predicates).
USER_CONNECTOR_PREDICATES = (mcp_connector_id_from_resource, a2a_connector_id_from_resource)


def is_user_connector_resource(resource: str) -> bool:
    """Whether ``resource`` is one of the caller's own connectors (remote MCP or remote A2A)."""
    return any(bool(predicate(resource)) for predicate in USER_CONNECTOR_PREDICATES)


__all__ = ["USER_CONNECTOR_PREDICATES", "is_user_connector_resource"]
