"""Every URL the hub mints from a request takes its host from Host.

Forwarded and X-Forwarded-Host are client-controlled: a deployment's proxy sets
Host to the host the viewer used. These cases send a differing forwarded host
and require the URL the hub publishes to name the Host header's host.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.requests import Request

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import (
    load_dynamic_module_for_path,
)

HOST = "runtime.example.test"
FORGED_HEADERS = [
    [(b"x-forwarded-host", b"evil.example")],
    [(b"forwarded", b"proto=https;host=evil.example")],
    [(b"forwarded", b"host=evil.example"), (b"x-forwarded-host", b"evil.example")],
]


def _module():
    bundle_root = Path(__file__).resolve().parents[1]
    _name, module = load_dynamic_module_for_path(bundle_root / "entrypoint.py")
    return module


def _request(path: str, forged: list[tuple[bytes, bytes]]) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": path,
            "raw_path": b"",
            "query_string": b"",
            "headers": [(b"host", HOST.encode())] + list(forged),
            "client": ("127.0.0.1", 12345),
            "server": (HOST, 443),
        }
    )


def _entrypoint(module, connections=None):
    entrypoint = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    entrypoint.bundle_props = {"connections": connections or {}}
    entrypoint.bundle_prop = lambda key, default=None: entrypoint.bundle_props.get(key, default)
    entrypoint.runtime_identity = lambda: {"tenant": "tenant-a", "project": "project-a"}
    return entrypoint


def _urls(value):
    if isinstance(value, str):
        if "://" in value:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _urls(item)
    elif isinstance(value, list):
        for item in value:
            yield from _urls(item)


@pytest.mark.asyncio
@pytest.mark.parametrize("forged", FORGED_HEADERS)
async def test_authorization_server_metadata_names_only_the_host_header(forged):
    """MCP clients fetch these endpoints and send tokens to them; a cached copy
    naming a forwarded host would send every client's token there."""
    module = _module()
    entrypoint = _entrypoint(
        module,
        {
            "delegated_credentials": {
                "oauth": {
                    "enabled": True,
                    "dynamic_client_registration": {"enabled": True},
                    "client_id_metadata_documents": {"enabled": True},
                }
            }
        },
    )
    request = _request(
        "/api/integrations/bundles/tenant-a/project-a/connection-hub@1-0/public/oauth/"
        ".well-known/oauth-authorization-server",
        forged,
    )

    response = await entrypoint.oauth_get(
        request=request, path_tail=".well-known/oauth-authorization-server"
    )
    payload = json.loads(response.body)

    assert response.status_code == 200
    urls = list(_urls(payload))
    assert payload["token_endpoint"] in urls
    for url in urls:
        assert url == f"https://{HOST}" or url.startswith(f"https://{HOST}/"), url


@pytest.mark.parametrize("forged", FORGED_HEADERS)
def test_oauth_public_base_url_names_only_the_host_header(forged):
    module = _module()
    request = _request(
        "/api/integrations/bundles/tenant-a/project-a/connection-hub@1-0/public/oauth/token",
        forged,
    )
    assert module._oauth_public_base_url(request) == (
        f"https://{HOST}/api/integrations/bundles/tenant-a/project-a/"
        "connection-hub@1-0/public/oauth"
    )


@pytest.mark.parametrize("forged", FORGED_HEADERS)
def test_remote_mcp_oauth_callback_names_only_the_host_header(forged):
    module = _module()
    url = module._remote_mcp_oauth_public_url(
        _entrypoint(module),
        _request("/api/integrations/bundles/tenant-a/project-a/connection-hub@1-0/operations/x", forged),
        operation="remote_mcp_oauth_callback",
    )
    assert url.startswith(f"https://{HOST}/api/integrations/bundles/tenant-a/project-a/")


@pytest.mark.parametrize("forged", FORGED_HEADERS)
def test_delegated_to_kdcube_callback_names_only_the_host_header(forged):
    module = _module()
    url = module._delegated_to_kdcube_oauth_callback_url(
        _entrypoint(module),
        _request("/api/integrations/bundles/tenant-a/project-a/connection-hub@1-0/operations/x", forged),
    )
    assert url.startswith(f"https://{HOST}/api/integrations/bundles/tenant-a/project-a/")


@pytest.mark.parametrize("forged", FORGED_HEADERS)
def test_telegram_claim_url_names_only_the_host_header(forged):
    module = _module()
    url = module._platform_claim_url(
        _entrypoint(module),
        request=_request("/api/integrations/bundles/tenant-a/project-a/connection-hub@1-0/public/x", forged),
        challenge_id="challenge-1",
    )
    assert url.startswith(f"https://{HOST}/api/integrations/bundles/tenant-a/project-a/")
    assert "claim_challenge=challenge-1" in url
