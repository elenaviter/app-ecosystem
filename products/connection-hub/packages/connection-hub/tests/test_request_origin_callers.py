# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Every package surface that mints a URL from the request takes its host from Host."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from connection_hub.authority_registry_client import AuthorityRegistryClient
from connection_hub.mcp_metadata import _request_public_base_url

_FORGED = [
    (b"x-forwarded-host", b"evil.example"),
    (b"forwarded", b"proto=https;host=evil.example"),
]


def _request(*, forged: bool) -> Request:
    headers = [(b"host", b"demo.kdcube.tech"), (b"x-forwarded-proto", b"https")]
    if forged:
        headers += _FORGED
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/integrations/bundles/tenant-a/project-a/connection-hub@1-0/public/x",
            "raw_path": b"",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("chat-proc", 8010),
        }
    )


@pytest.mark.parametrize("forged", [False, True])
def test_mcp_metadata_base_url_ignores_a_forwarded_host(forged):
    assert _request_public_base_url(_request(forged=forged)) == "https://demo.kdcube.tech"


@pytest.mark.asyncio
@pytest.mark.parametrize("forged", [False, True])
async def test_authority_entrypoint_url_ignores_a_forwarded_host(forged):
    client = AuthorityRegistryClient(tenant="tenant-a", project="project-a")

    async def _resolved(**_kwargs):
        return {
            "ok": True,
            "authority_id": "authority-a",
            "provider_id": "provider-a",
            "entrypoints": {
                "login": {"bundle_id": "login-bundle@1-0", "route": "public", "operation": "login"},
            },
        }

    client.resolve_provider = _resolved
    result = await client.resolve_provider_entrypoint(request=_request(forged=forged))

    assert result["ok"] is True
    assert result["url"].startswith("https://demo.kdcube.tech/api/integrations/bundles/")
