# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An agent's call outside a project at both real doors: one place for all of it, and "busy" costs no yes."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from hub_services import hub_service
from test_delegated_gateway_host import _module as host_module
from test_outside_limits import NEEDS_REDIS, with_limits
from test_remote_mcp_entrypoint import _surface_module

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "packages" / "connection-hub" / "tests"))
from delegated_gateway import fakes  # noqa: E402
from delegated_gateway.test_providers import _connector_and_discovery, _external_resource, _RemoteService  # noqa: E402
from test_remote_a2a import _connector as a2a_connector, _entry as a2a_entry, _Peer, _service as a2a_service  # noqa: E402

from connection_hub.delegated_gateway import DelegatedGatewayError, DelegatedMCPProviderRegistry, MemoryGatewayAuditSink  # noqa: E402
from connection_hub.delegated_gateway.providers import ExternalRemoteMCPProvider  # noqa: E402
from connection_hub.delegated_gateway.providers.external_a2a import ExternalRemoteA2AProvider  # noqa: E402
from connection_hub.remote_mcp import EXTERNAL_MCP_GRANT  # noqa: E402

limits, noted = hub_service("outside_limits"), hub_service("noted_services")


class Remote(_RemoteService):
    looks = 0

    async def observe(self, connector):
        self.looks += 1
        return await super().observe(connector)


class Policy(fakes.MemoryPolicy):
    used = 0

    async def begin(self, request):
        self.used += 1
        return await super().begin(request)


def world(held):
    connector, discovery = _connector_and_discovery()
    remote = Remote(connector, discovery)
    within = limits.WithinLimits(remote, lambda: held)

    async def note():
        return None
    return SimpleNamespace(connector=connector, remote=remote, within=within, service=noted.NotedService(within, note),
                           owner=connector.owner_subject)


def gateway(it, policy, reads):
    class Cards(fakes.MutableCardReader):
        async def read_current(self, caller):
            reads.append(1)
            return await super().read_current(caller)
    found = replace(fakes.card(_external_resource(it.connector)), grantor_subject=it.owner)
    return host_module().HostedGateway(
        one_call=it.within.one_call, cards=Cards(found), providers=DelegatedMCPProviderRegistry([ExternalRemoteMCPProvider(it.service)]),
        invocation_policy=policy, audit=MemoryGatewayAuditSink(), clock=lambda: fakes.NOW)


@NEEDS_REDIS
def test_the_gateway_takes_the_place_before_it_uses_up_a_yes():
    async def body(held):
        it, policy, reads = world(held), Policy(), []
        door = gateway(it, policy, reads)
        name = next(tool.name for tool in await door.list_tools(fakes.caller()) if tool.route is not None)

        def call(one):
            return door.call_tool(fakes.caller(), tool_name=name, arguments={}, invocation_id=one)
        assert (await call("one")).result.structured_content["ok"] is True
        assert (policy.used, len(it.remote.calls)) == (1, 1)
        full, looks = await held.place(it.owner), it.remote.looks
        with pytest.raises(DelegatedGatewayError) as refused:
            await call("two")
        said = refused.value.to_dict()
        assert (said["code"], said["retryable"], said["recovery"]) == ("outside_service_busy", True, {"message": limits.BUSY_SAYS})
        assert (policy.used, len(it.remote.calls), it.remote.looks) == (1, 1, looks), "no yes is used up and nothing went out"
        assert [tool for tool in await door.list_tools(fakes.caller()) if tool.route is not None], "a list still names it"
        assert it.remote.looks == looks
        await full.leave()
        assert (await call("two")).result.structured_content["ok"] is True   # the very same call goes now
        assert policy.used == 2
    with_limits(body, waits=0.05, calls_at_once=1)


@NEEDS_REDIS
def test_after_a_wait_the_gateway_reads_the_card_again():
    import asyncio

    async def body(held):
        it, policy, reads = world(held), Policy(), []
        door = gateway(it, policy, reads)
        name = next(tool.name for tool in await door.list_tools(fakes.caller()) if tool.route is not None)
        full, before = await held.place(it.owner), len(reads)
        waits = asyncio.create_task(door.call_tool(fakes.caller(), tool_name=name, arguments={}, invocation_id="one"))
        await asyncio.sleep(0.1)
        await full.leave()
        assert (await waits).result.structured_content["ok"] is True
        assert len(reads) == before + 2 and policy.used == 1
    with_limits(body, waits=2, calls_at_once=1)


@NEEDS_REDIS
def test_a2a_calls_share_owner_and_project_places_without_spending_a_yes_when_busy(tmp_path):
    async def body(held):
        peer = _Peer()
        service = a2a_service(tmp_path, peer)
        connector = await a2a_connector(service)
        a2a = limits.WithinA2ALimits(service, lambda: held)
        a2a.project_ref = "project-a"
        operation = next(name for name in connector.operations() if name.startswith("send_"))
        entry = a2a_entry(connector, (operation,), modes={operation: "once"})
        found = replace(fakes.card(entry), grantor_subject=connector.owner_subject)
        policy = Policy()
        door = host_module().HostedGateway(
            a2a_limits=a2a, cards=fakes.MutableCardReader(found), invocation_policy=policy,
            providers=DelegatedMCPProviderRegistry([ExternalRemoteA2AProvider(a2a)]),
            audit=MemoryGatewayAuditSink(), clock=lambda: fakes.NOW)
        name = next(tool.name for tool in await door.list_tools(fakes.caller()) if tool.route is not None)

        async def call():
            return await door.call_tool(fakes.caller(), tool_name=name, arguments={"text": "Question"}, invocation_id="one")

        owner = connector.owner_subject
        in_project = {"project": "project-a", "service": connector.connector_id}
        for scope, capacity in (({}, 2), (in_project, 1)):
            occupied = [await held.place(owner, **scope) for _ in range(capacity)]
            with pytest.raises(DelegatedGatewayError) as refused:
                await call()
            said = refused.value.to_dict()
            assert (said["code"], said["recovery"]) == (limits.BUSY, {"message": limits.BUSY_SAYS})
            assert policy.used == 0 and not peer.sent
            for place in occupied:
                await place.leave()
        assert (await call()).result.structured_content["ok"] is True
        assert policy.used == 1 and len(peer.sent) == 1
        after = await held.place(owner, **in_project, waits=0)
        await after.leave()
    with_limits(body, waits=0.03, calls_at_once=2, calls_at_once_in_a_project=1)


@NEEDS_REDIS
def test_the_older_door_says_that_it_is_busy_too(monkeypatch):
    async def body(held):
        module, it = _surface_module(), world(held)
        view = SimpleNamespace(
            grantor_user_id=it.owner, registry_access_id="a", client_id="c", card_revision=1, present=True,
            resource_grants={it.connector.resource: (EXTERNAL_MCP_GRANT,)}, grants_for_resource=lambda _: (EXTERNAL_MCP_GRANT,),
            operations_for_resource=lambda *_a, **_k: tuple(tool.name for tool in it.connector.tools))
        monkeypatch.setattr(module.DelegatedCredentialView, "from_request", classmethod(lambda _cls, _request: view))
        wanted = it.connector.tools[0].proxy_name

        async def sent():
            return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": wanted, "arguments": {}}}).encode()
        made = {}
        original = module._proxy_tool
        monkeypatch.setattr(module, "_proxy_tool", lambda **said: made.setdefault("tool", original(**said)))
        await module.build_remote_mcp_proxy_app(request=SimpleNamespace(body=sent), service=it.service, one_call=it.within.one_call)
        done = await made["tool"].run({}, None)
        assert not done.is_error and len(it.remote.calls) == 1, done
        full = await held.place(it.owner)
        done = await made["tool"].run({}, None)
        assert done.is_error and done.structured_content["code"] == "outside_service_busy", done
        assert done.structured_content["details"] == {"message": limits.BUSY_SAYS} and len(it.remote.calls) == 1
        await full.leave()
    with_limits(body, waits=0.05, calls_at_once=1)
