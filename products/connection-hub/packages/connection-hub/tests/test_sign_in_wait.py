"""A sign-in begun while the server restarts or asks for fewer calls waits, and never says there is no sign-in."""

from __future__ import annotations

import asyncio

import httpx2
import pytest

from connection_hub.caller.authorization.discovery import (
    HttpxOAuthTransport,
    McpOAuthEndpointDiscovery,
    clear_discovery_cache,
)
from connection_hub.caller.authorization.sign_in_wait import SignInWait, next_wait, server_away, within_budget
from connection_hub.caller.errors import AuthorizationError

ENDPOINT = "https://hub.example.test/mcp"


class Clock:
    def __init__(self) -> None:
        self.now, self.slept = 0.0, []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class Server:
    """Answers each address with its refusals first, then as a healthy server."""

    def __init__(self, **refusals) -> None:
        self.refusals, self.asked = {key: list(value) for key, value in refusals.items()}, []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        name = "probe" if request.url.path == "/mcp" else (
            "resource" if "protected-resource" in request.url.path else "server")
        self.asked.append(name)
        if self.refusals.get(name):
            status, after = self.refusals[name].pop(0)
            return httpx2.Response(status, headers={"Retry-After": str(after)} if after else {}, json={})
        if name == "probe":
            return httpx2.Response(401, headers={"WWW-Authenticate": "Bearer"}, json={})
        if name == "resource":
            return httpx2.Response(200, json={"resource": ENDPOINT, "authorization_servers": ["https://hub.example.test"]})
        return httpx2.Response(200, json={
            "issuer": "https://hub.example.test", "authorization_endpoint": "https://hub.example.test/oauth/authorize",
            "token_endpoint": "https://hub.example.test/oauth/token", "grant_types_supported": ["authorization_code"],
            "response_types_supported": ["code"], "token_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"]})


async def _discover(server: Server, clock: Clock):
    clear_discovery_cache()
    transport = httpx2.MockTransport(server)
    oauth = HttpxOAuthTransport(transport=transport)
    discovery = McpOAuthEndpointDiscovery(transport=oauth, http_transport=transport)
    wait = SignInWait(sleep=clock.sleep, monotonic=clock)
    return await discovery.discover(ENDPOINT, wait=wait)


@pytest.mark.asyncio
async def test_a_healthy_server_is_discovered_without_retries() -> None:
    clock = Clock()
    server = Server()
    located = await _discover(server, clock)
    assert located.authorization_server.issuer == "https://hub.example.test"
    assert server.asked == ["probe", "resource", "server"]
    assert clock.slept == []


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["probe", "resource", "server"])
@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_each_step_is_asked_again_when_the_server_says(step, status) -> None:
    clock = Clock()
    server = Server(**{step: [(status, 7), (status, 0)]})
    located = await _discover(server, clock)
    assert located.authorization_server.issuer == "https://hub.example.test"
    assert clock.slept == [7, 10 if status == 429 else 4]
    assert server.asked == [
        request for name in ("probe", "resource", "server") for request in [name] * (3 if name == step else 1)
    ]


@pytest.mark.asyncio
async def test_after_a_minute_it_says_that_the_server_is_away() -> None:
    clock = Clock()
    with pytest.raises(AuthorizationError) as raised:
        await _discover(Server(probe=[(503, 2)] * 100), clock)
    assert raised.value.code == "oauth_server_away" and raised.value.status == 503
    assert clock.now <= 60 and "Run the same command again" in str(raised.value)


@pytest.mark.asyncio
async def test_a_wait_longer_than_the_budget_is_told_at_once() -> None:
    clock = Clock()
    with pytest.raises(AuthorizationError, match="in 3600 seconds"):
        await _discover(Server(probe=[(429, 3600)]), clock)
    assert clock.slept == []


@pytest.mark.asyncio
async def test_a_server_without_sign_in_is_told_as_before() -> None:
    clock = Clock()
    with pytest.raises(AuthorizationError) as raised:
        await _discover(Server(probe=[(200, 0)]), clock)
    assert raised.value.code == "oauth_challenge_not_advertised" and clock.slept == []


@pytest.mark.asyncio
async def test_all_steps_share_one_minute() -> None:
    clock, told = Clock(), []
    wait = SignInWait(sleep=clock.sleep, monotonic=clock, told=lambda *heard: told.append(heard))

    def step(refusals):
        async def ask():
            if refusals:
                refusals.pop()
                error = AuthorizationError("oauth_client_registration_failed", "x")
                error.status, error.details = 503, {"status": 503, "retry_after_seconds": 40}
                raise error
            return "done"
        return ask

    assert await wait.ask(step([1])) == "done"
    with pytest.raises(AuthorizationError) as raised:
        await wait.ask(step([1]))
    assert raised.value.code == "oauth_server_away" and clock.slept == [40]
    assert told == [(503, 40)]


def test_the_waits_without_a_hint_grow_to_ten_seconds() -> None:
    assert [next_wait(503, None, tries, 60) for tries in (1, 2, 3, 4, 5)] == [2, 4, 8, 10, 10]
    assert next_wait(503, 5, 1, 4.9) is None and next_wait(503, 0, 1, 60) == 2


@pytest.mark.asyncio
async def test_a_reply_after_the_remaining_budget_is_refused() -> None:
    clock = Clock()
    wait = SignInWait(sleep=clock.sleep, monotonic=clock)
    calls = 0

    async def ask():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise server_away(429, 65)
        clock.now += 56
        return "late"

    with pytest.raises(AuthorizationError, match="Run the same command again"):
        await wait.ask(ask)
    assert calls == 2 and clock.slept == [65]


@pytest.mark.asyncio
async def test_the_deadline_cancels_an_in_flight_step() -> None:
    clock = Clock()
    wait = SignInWait(sleep=clock.sleep, monotonic=clock)
    clock.now = 119.99
    cancelled = asyncio.Event()

    async def ask():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with pytest.raises(AuthorizationError, match="Run the same command again"):
        await wait.ask(ask)
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_a_timeout_from_the_step_keeps_its_original_diagnosis() -> None:
    async def ask():
        raise asyncio.TimeoutError("the transport timed out")

    with pytest.raises(asyncio.TimeoutError, match="the transport timed out"):
        await SignInWait().ask(ask)


@pytest.mark.asyncio
async def test_cancellation_wins_when_the_request_has_just_finished() -> None:
    request = asyncio.get_running_loop().create_future()
    caller = asyncio.create_task(within_budget(request, 30))
    await asyncio.sleep(0)
    request.set_result("finished")
    caller.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller
    assert request.result() == "finished"


@pytest.mark.asyncio
async def test_cancelling_before_the_link_ends_the_pending_step() -> None:
    started, ended = asyncio.Event(), asyncio.Event()
    clock = Clock()
    wait = SignInWait(sleep=clock.sleep, monotonic=clock)

    async def ask():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            ended.set()

    caller = asyncio.create_task(wait.ask(ask))
    await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, 1)
    assert ended.is_set() and clock.slept == []
