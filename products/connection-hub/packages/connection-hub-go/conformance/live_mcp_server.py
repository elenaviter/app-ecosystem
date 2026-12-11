# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""A Python MCP SDK server for the Go caller's live interop test.

Serves Streamable HTTP on 127.0.0.1:<port>/mcp with the SDK the Python caller
uses, and refuses any request without the bearer given in
CONNECTION_HUB_GO_LIVE_BEARER (a made-up test value, never a real token).

    CONNECTION_HUB_GO_LIVE_BEARER=test-only python live_mcp_server.py 18765
    CONNECTION_HUB_GO_LIVE_MCP_URL=http://127.0.0.1:18765/mcp \\
        CONNECTION_HUB_GO_LIVE_BEARER=test-only go test -run Live ./caller
"""

from __future__ import annotations

import os
import sys

import uvicorn
from starlette.responses import Response

from mcp.server.mcpserver import MCPServer

server = MCPServer("go-interop", version="1.0", instructions="interop")


@server.tool()
def echo(text: str) -> dict:
    """Echo the text back."""
    return {"echo": text}


@server.tool()
def fails(text: str) -> str:
    """Always fail."""
    raise ValueError("this tool fails on purpose")


def main() -> None:
    expected = "Bearer " + os.environ["CONNECTION_HUB_GO_LIVE_BEARER"]
    app = server.streamable_http_app(streamable_http_path="/mcp")

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            if headers.get(b"authorization", b"").decode() != expected:
                await Response(status_code=401)(scope, receive, send)
                return
        await app(scope, receive, send)

    uvicorn.run(guarded, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")


if __name__ == "__main__":
    main()
