from __future__ import annotations

from connection_hub.named_service_boundary import (
    NamespaceBoundaryPolicy,
)


def _policy() -> NamespaceBoundaryPolicy:
    return NamespaceBoundaryPolicy.from_config(
        "slack",
        {
            "authority_id": "delegated_client",
            "tools": {
                "action": {
                    "operation": "object.action",
                    "label": "Slack action",
                    "grants": ["legacy:action"],
                    "operations": {
                        "object.action.post_message": {
                            "label": "Post message",
                            "grants": ["slack:post"],
                        }
                    },
                }
            },
        },
    )


def test_exact_bounded_action_policy_wins_over_parent_tool_policy() -> None:
    policy = _policy()

    assert policy.operation_configured(
        tool_name="action", operation="object.action.post_message"
    )
    assert policy.grants_for(
        tool_name="action", operation="object.action.post_message"
    ) == ("slack:post",)
    assert policy.label_for(
        tool_name="action", operation="object.action.post_message"
    ) == "Post message"


def test_unknown_bounded_action_is_closed_when_exact_catalog_exists() -> None:
    policy = _policy()

    assert not policy.operation_configured(
        tool_name="action", operation="object.action.upload_file"
    )


def test_legacy_parent_action_policy_remains_a_fallback() -> None:
    policy = NamespaceBoundaryPolicy.from_config(
        "mail",
        {
            "tools": {
                "action": {
                    "operation": "object.action",
                    "operations": {
                        "object.action": {"grants": ["mail:legacy"]}
                    },
                }
            }
        },
    )

    assert policy.operation_configured(
        tool_name="action", operation="object.action.send"
    )
    assert policy.grants_for(
        tool_name="action", operation="object.action.send"
    ) == ("mail:legacy",)


def test_parent_does_not_open_unknown_action_beside_exact_catalog() -> None:
    policy = NamespaceBoundaryPolicy.from_config(
        "mail",
        {
            "tools": {
                "action": {
                    "operation": "object.action",
                    "operations": {
                        "object.action": {"grants": ["mail:legacy"]},
                        "object.action.send": {"grants": ["mail:send"]},
                    },
                }
            }
        },
    )

    assert policy.operation_configured(
        tool_name="action", operation="object.action.send"
    )
    assert not policy.operation_configured(
        tool_name="action", operation="object.action.forward"
    )


def _wall(operations, **tool):
    return {"namespaces": {"wall": {"tools": {
        "action": {"operation": "object.action", "grants": ["wall:use"], "operations": operations, **tool},
        "search": {"operation": "object.search", "grants": ["wall:read"]}}}}}


POST = {"grants": ["wall:post"], "asked_only": True}
READ = {"grants": ["wall:read"]}


def test_what_works_only_where_its_owner_is_asked_is_no_operation_of_a_named_service():
    from connection_hub.delegated_credentials.named_service_policy import configured_named_service_operations
    from connection_hub.delegated_credentials.catalog import authorization as rights
    from connection_hub.delegated_credentials.catalog.models import CatalogDocument
    from connection_hub.named_service_boundary import NamedServiceBoundaryCatalog

    post, info = "object.action.post", "object.action.info"

    def offered(config, operation):
        address = "https://here.example/public/mcp/named"
        catalog = rights.ActiveCatalogCapabilities(CatalogDocument.build({"delegated_credentials": {"oauth": {"resources": [
            {"resource": address, "grants": ["wall:use", "wall:read", "wall:post"], "tools": ["action", "search"], "named_services": config}]}}}))
        return catalog.permits(rights.CapabilityRequest(
            kind=rights.CAPABILITY_NAMED_SERVICE_OPERATION, resource=address, request_resource=address, surface="mcp",
            namespace="wall", outer_operation="action", operation=operation))

    def called(config, operation):
        policy = NamedServiceBoundaryCatalog(config).policy_for("wall")
        return policy.tool_configured("action") and policy.operation_configured(tool_name="action", operation=operation)

    for marked in (True, "true", "flase", {}):
        config = _wall({post: {**POST, "asked_only": marked}, info: READ})
        assert not called(config, post) and called(config, info), marked
        assert not offered(config, post) and offered(config, info), marked
        assert post not in NamedServiceBoundaryCatalog(config).list_public()[0]["tools"]["action"]["operations"]
    for plain in ({"grants": ["wall:post"]}, {"grants": ["wall:post"], "asked_only": False}):
        config = _wall({post: plain, info: READ})
        assert called(config, post) and offered(config, post), "without the mark everything stays as it was"
    # What is left never opens it again.
    for config in (_wall({post: POST}), _wall({post: POST, "object.action": READ}), _wall({info: READ}, asked_only=True)):
        assert not called(config, post) and not offered(config, post)
        assert called(_wall({info: READ}), info) and offered(config, "object.search")
        assert "action" not in NamedServiceBoundaryCatalog(config).list_public()[0]["tools"]
    assert configured_named_service_operations(_wall({info: READ})) == {"wall": {info, "object.search"}}
