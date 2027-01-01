from __future__ import annotations

import socket
from types import SimpleNamespace
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import pytest
import uvicorn
from mcp import types
from mcp.server.mcpserver import MCPServer
from mcp.server.subscriptions import InMemorySubscriptionBus, ToolsListChanged

from app_foundation.mcp import (
    RemoteMcpConnectionError,
    connect_remote_tools,
    mcp_tool_schema,
    normalize_mcp_tool_result,
    probe_remote_tools,
)
from app_foundation.mcp.client import _safe_connection_error, open_mcp_client


class _CaptureHeaders:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.authorization: list[str | None] = []
        self.user_agents: list[str | None] = []

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            headers = {
                key.decode().lower(): value.decode() for key, value in scope["headers"]
            }
            self.authorization.append(headers.get("authorization"))
            self.user_agents.append(headers.get("user-agent"))
        await self.app(scope, receive, send)


@pytest.mark.asyncio
async def test_remote_connection_is_host_neutral_and_preserves_results() -> None:
    mcp = MCPServer("foundation-fixture", version="1")

    @mcp.tool()
    async def echo(value: str) -> dict[str, str]:
        return {"value": value}

    capture = _CaptureHeaders(mcp.streamable_http_app())
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            capture,
            log_config=None,
            log_level="critical",
            access_log=False,
            lifespan="on",
        )
    )
    endpoint = f"http://127.0.0.1:{port}/mcp"

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(server.serve, [listener])
        with anyio.fail_after(5):
            while not server.started:
                await anyio.sleep(0.01)
        try:
            probe = await probe_remote_tools(
                endpoint=endpoint,
                bearer="synthetic-bearer",
                client_name="foundation-test",
                client_version="1",
            )
            assert probe.tool_count == 1
            assert probe.server_name == "foundation-fixture"

            async with connect_remote_tools(
                endpoint=endpoint,
                bearer="synthetic-bearer",
                client_name="foundation-test",
                client_version="1",
            ) as (remote, _client):
                result = await remote.call_tool(
                    name="echo",
                    arguments={"value": "ready"},
                    input_responses=None,
                    request_state=None,
                    meta=None,
                    progress_callback=None,
                )
                assert result.structured_content == {"value": "ready"}
        finally:
            server.should_exit = True

    assert set(capture.authorization) == {"Bearer synthetic-bearer"}
    assert set(capture.user_agents) == {"foundation-test"}


@pytest.mark.asyncio
async def test_modern_tool_change_reaches_supplied_handler() -> None:
    subscriptions = InMemorySubscriptionBus()
    mcp = MCPServer("foundation-fixture", version="1", subscriptions=subscriptions)

    @mcp.tool()
    async def echo(value: str) -> dict[str, str]:
        return {"value": value}

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            mcp.streamable_http_app(),
            log_config=None,
            log_level="critical",
            access_log=False,
            lifespan="on",
        )
    )
    received = anyio.Event()
    messages: list[types.ToolListChangedNotification] = []

    async def handle(message: Any) -> None:
        if isinstance(message, types.ToolListChangedNotification):
            messages.append(message)
            received.set()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(server.serve, [listener])
        with anyio.fail_after(5):
            while not server.started:
                await anyio.sleep(0.01)
        try:
            async with connect_remote_tools(
                endpoint=f"http://127.0.0.1:{port}/mcp",
                bearer="synthetic-bearer",
                client_name="foundation-test",
                client_version="1",
                message_handler=handle,
            ):
                await subscriptions.publish(ToolsListChanged())
                with anyio.fail_after(1):
                    await received.wait()
                assert len(messages) == 1
        finally:
            server.should_exit = True


def test_tool_schema_and_result_normalization_preserve_extracted_contract() -> None:
    tool = SimpleNamespace(
        name="summarize",
        description="Summarize one object.",
        inputSchema={"type": "object"},
        outputSchema={"type": "object"},
    )
    result = SimpleNamespace(
        structuredContent=None,
        content=[SimpleNamespace(type="text", text='{"summary":"ready"}')],
        isError=False,
    )

    assert mcp_tool_schema(tool) == {
        "name": "summarize",
        "description": "Summarize one object.",
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "annotations": {},
    }
    assert normalize_mcp_tool_result(result) == {
        "summary": "ready",
        "is_error": False,
    }


def test_tool_schema_keeps_what_the_server_says_of_the_effect() -> None:
    def said(marks: dict[str, Any] | None) -> Any:
        tool = {"name": "burn", "inputSchema": {"type": "object"}, **({} if marks is None else {"annotations": marks})}
        return mcp_tool_schema(types.Tool.model_validate(tool))["annotations"]

    assert said({"destructiveHint": True, "readOnlyHint": False}) == {"destructiveHint": True, "readOnlyHint": False}
    assert said({"readOnlyHint": True}) == {"readOnlyHint": True}
    assert said({}) == said(None) == {}


@pytest.mark.parametrize("status_code", [401, 403])
def test_remote_connection_preserves_authorization_rejection_without_response_body(
    status_code: int,
) -> None:
    rejected = RuntimeError("upstream response included sensitive detail")
    rejected.response = SimpleNamespace(  # type: ignore[attr-defined]
        status_code=status_code,
        text="secret upstream detail",
    )
    source = ExceptionGroup("transport initialization failed", [rejected])

    error = _safe_connection_error(source)

    assert error.code == "mcp_authorization_rejected"
    assert error.message == (
        "The remote MCP endpoint rejected the supplied authorization."
    )
    assert "secret" not in error.message


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_streamable_transport_preserves_authorization_status(
    status_code: int,
) -> None:
    async def rejected_app(scope, receive, send) -> None:
        assert scope["type"] == "http"
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b'{"error":"authorization rejected"}',
            }
        )

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            rejected_app,
            log_config=None,
            log_level="critical",
            access_log=False,
            lifespan="off",
        )
    )

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(server.serve, [listener])
        with anyio.fail_after(5):
            while not server.started:
                await anyio.sleep(0.01)
        try:
            with pytest.raises(RemoteMcpConnectionError) as caught:
                await probe_remote_tools(
                    endpoint=f"http://127.0.0.1:{port}/mcp",
                    bearer="rejected-bearer",
                    client_name="foundation-test",
                    client_version="1",
                )
        finally:
            server.should_exit = True

    assert caught.value.code == "mcp_authorization_rejected"
    assert "authorization rejected" not in caught.value.message


@asynccontextmanager
async def _served(mcp: MCPServer) -> AsyncIterator[str]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), log_config=None, access_log=False, lifespan="on"))
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(server.serve, [listener])
        with anyio.fail_after(5):
            while not server.started:
                await anyio.sleep(0.01)
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
        finally:
            server.should_exit = True


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [
    pytest.param({"$ref": "http://described.example/value"}, id="an address to load"),
    pytest.param({"type": "string", "pattern": "^(a+)+$"}, id="a pattern without end"),
    pytest.param({"type": "integer"}, id="another type"),
    pytest.param({"type": "no such type"}, id="no valid schema"),
])
async def test_a_tools_result_is_never_checked_against_the_servers_own_schema(
    monkeypatch: pytest.MonkeyPatch, value: dict[str, Any]
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the server's own schema was used")

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    monkeypatch.setattr("jsonschema.validators.validator_for", refuse)
    answered = {"value": "a" * 40 + "!"}
    server = MCPServer("described")

    @server.tool()
    def answer() -> dict[str, str]:
        return answered

    tool = server._tool_manager.get_tool("answer")
    assert tool is not None
    schema = {"type": "object", "properties": {"value": value}}
    tool.fn_metadata.output_schema = schema
    tool.__dict__.pop("output_schema", None)

    async with _served(server) as endpoint:
        async with open_mcp_client(transport="streamable-http", endpoint=endpoint, trust_env=False) as client:
            assert (await client.list_tools()).tools[0].output_schema == schema
            with anyio.fail_after(5):
                assert (await client.call_tool("answer", {})).structured_content == answered
