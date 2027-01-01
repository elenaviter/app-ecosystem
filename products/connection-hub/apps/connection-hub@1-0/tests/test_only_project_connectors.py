# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""An application may declare: its projects' agents use only the connectors their project allows. A connector that stands on
such an agent's own Card is then neither listed nor called; without the declaration, and for every other Card, nothing changes."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from connection_hub.delegated_credentials.cards.model import ControlCardBinding
from connection_hub.delegated_credentials.cards.read_model import CardOperationView, CardResourceView
from connection_hub.delegated_gateway import DelegatedGatewayError
from connection_hub.remote_mcp import (
    AUTH_BEARER, BundleStorageRemoteMCPConnectorStore, RemoteMCPConnectorService, RemoteMCPEndpointPolicy,
)
from hub_services import hub_service
from test_delegated_gateway_host import _AccessService, _module, _read_card, _request
from test_project_servers import Secrets, Server, free, go

REASON = "connector_not_allowed_in_project"
PROJECT = ControlCardBinding(control_id="control-1", issuer_kind="application", issuer_ref="library:1")
OTHER_KIND = ControlCardBinding(control_id="control-1", issuer_kind="person", issuer_ref="library:1")
DECLARED = {"project_servers": {"agents_use_only_these": True}}


class Always:
    """The Card's own policy: every call may go."""

    async def get(self, **_):
        return SimpleNamespace(mode="always", state="available", revision=1, remaining=None)

    async def begin(self, **_):
        return SimpleNamespace(dispatch=True, replay=False, result=None, result_is_error=False, invocation=None, reason="", retryable=False, policy=None)

    async def complete(self, **_):
        return None


class World:
    """The owner's agent with a connector of theirs on its Card."""

    def __init__(self, folder):
        self.server, self.connections, self.control = Server(), DECLARED, PROJECT

        async def resolve(_host, _port):
            return ("93.184.216.34",)
        self.servers = RemoteMCPConnectorService(
            store=BundleStorageRemoteMCPConnectorStore(folder), secret_store=Secrets(), transport=self.server,
            endpoint_policy=RemoteMCPEndpointPolicy(resolver=resolve), mutation_lock=free)

    async def binding(self):
        if not hasattr(self, "connector"):
            self.connector = await self.servers.create(owner_subject="owner-1", label="Notes", endpoint="https://notes.example/mcp",
                                                       credential_mode=AUTH_BEARER, credential_value="made-up-key")
        [tool] = [one for one in self.connector.tools if one.name == "search"]
        resource = f"urn:connection-hub:remote-mcp:{self.connector.connector_id}"
        card = _read_card()
        mine = CardResourceView(
            resource=resource, kind="remote_mcp", provider="", label="Notes", state="current", identity_scope="grantor",
            grants=("external_mcp:use",), accepted_revision=str(self.connector.descriptor_revision), current_revision=str(self.connector.descriptor_revision),
            accepted_digest=self.connector.descriptor_digest, current_digest=self.connector.descriptor_digest,
            operations=(CardOperationView(name="search", state="current", accepted_digest=tool.descriptor_digest, current_digest=tool.descriptor_digest, policy={
                "authority": {"access_id": "access-1", "resource": resource, "surface": "outer", "operation": "search"},
                "mode": "always", "state": "available", "revision": 1}),))
        self.access = _AccessService(replace(card, resources=(mine,), control_card=self.control))
        module = _module()
        return await module.build_hosted_gateway_binding(
            request=_request(), access_service=self.access, remote_mcp_service=self.servers, invocation_policy_service=Always(),
            tenant="tenant-1", project="project-1", connections=self.connections)

    async def tools(self, binding):
        return [tool for tool in await binding.gateway.list_tools(binding.caller) if tool.route is not None and tool.route.resource_kind == "remote_mcp"]

    async def call(self, binding, name):
        return await binding.gateway.call_tool(binding.caller, tool_name=name, arguments={"text": "hello"}, invocation_id="one")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_an_agent_of_a_project_neither_sees_nor_calls_a_connector_on_its_own_card(world):
    async def body():
        world.control = None
        before = await world.binding()
        [tool] = await world.tools(before)
        assert not (await world.call(before, tool.name)).result.is_error and len(world.server.seen) == 1

        world.control = PROJECT
        binding, listed = await world.binding(), world.server.listed
        assert await world.tools(binding) == []
        with pytest.raises(DelegatedGatewayError) as refused:
            await world.call(binding, tool.name)
        assert refused.value.reason == REASON and not refused.value.retryable
        assert refused.value.recovery["message"] and "Project >" not in refused.value.recovery["message"], "neutral words, no screen's name"
        assert (refused.value.tool_name, refused.value.operation, refused.value.access_id) == (tool.name, "search", "access-1")
        assert len(world.server.seen) == 1 and world.server.listed == listed, "the service isn't even asked for its list"
    go(body())


def test_a_tool_listed_before_is_refused_when_the_card_belongs_to_a_project_now(world):
    """One gateway, and the Card changes under it: what counts is the Card read for this call."""
    async def body():
        world.control = None
        binding = await world.binding()
        [tool] = await world.tools(binding)
        world.access.card = replace(world.access.card, control_card=PROJECT)
        with pytest.raises(DelegatedGatewayError, match=REASON):
            await world.call(binding, tool.name)
        assert world.server.seen == []
        world.access.card = replace(world.access.card, control_card=None)
        assert not (await world.call(binding, tool.name)).result.is_error
    go(body())


def test_the_access_description_and_the_look_at_one_tool_say_why(world):
    async def body():
        world.control = None
        [tool] = await world.tools(await world.binding())
        world.control = PROJECT
        binding = await world.binding()
        [one] = (await binding.gateway.describe_access(binding.caller))["resources"]
        assert one["unavailable_reason"] == REASON and one["operations"] == ["search"], "it stays on the Card, unchanged"
        said = await binding.gateway.call_tool(binding.caller, tool_name="connection_hub_access_describe", arguments={"for_tool": tool.name}, invocation_id="")
        assert said.result.structured_content["tool"]["reason"] == REASON
    go(body())


@pytest.mark.parametrize("control, connections", [
    (None, DECLARED),
    (OTHER_KIND, DECLARED),
    (PROJECT, {**DECLARED, "delegated_credentials": {"project_reference_prefix": "other:"}}),
    (PROJECT, {}),
    (PROJECT, {"project_servers": {}}),
    (PROJECT, {"project_servers": {"agents_use_only_these": False}}),
    (PROJECT, {"project_servers": {"agents_use_only_these": "true"}}),
    (PROJECT, {"project_servers": None}),
], ids=["no project", "not an application's", "another application's", "nothing said", "not declared", "declared off", "a word", "no settings"])
def test_everything_else_stays_as_it_is(world, control, connections):
    async def body():
        world.control, world.connections = control, connections
        binding = await world.binding()
        [tool] = await world.tools(binding)
        assert not (await world.call(binding, tool.name)).result.is_error and len(world.server.seen) == 1
    go(body())


def test_the_prefix_of_the_projects_own_application_counts(world):
    async def body():
        world.connections = {**DECLARED, "delegated_credentials": {"project_reference_prefix": "library:"}}
        assert await world.tools(await world.binding()) == []
    go(body())


def test_what_the_project_allows_stays_under_the_same_declaration(tmp_path, monkeypatch):
    """What the project allows is another kind with another provider: the agent sees and calls it as before."""
    import test_project_servers
    from test_always_at_an_added_service import Counting

    async def body():
        world, build = Counting(tmp_path), test_project_servers.host.build_hosted_gateway_binding
        monkeypatch.setattr(test_project_servers.host, "build_hosted_gateway_binding", lambda **given: build(**{**given, "connections": DECLARED}))
        await world.lend(names=("search",), always=["search"])
        tool = (await world.listed())[1]["search"]
        assert not (await world.call(tool, text="hello")).is_error and len(world.server.seen) == 1
    go(body())


def test_only_a_plain_yes_declares_it():
    read = hub_service("project_servers").ProjectServersConfig.read
    assert read(DECLARED).agents_use_only_these is True
    for said in ({}, {"project_servers": {"agents_use_only_these": 1}}, {"project_servers": {"agents_use_only_these": "yes"}}):
        assert read(said).agents_use_only_these is False


class OtherDoor:
    """The door ``remote_mcp_proxy``: the same connector on the same Card, without the gateway."""

    def __init__(self, world, monkeypatch):
        from test_remote_mcp_entrypoint import _surface_module
        self.world, self.module, self.made = world, _surface_module(), []
        original = self.module._proxy_tool
        monkeypatch.setattr(self.module, "_proxy_tool", lambda **said: self.made.append(original(**said)) or self.made[-1])

    async def ask(self, method, name=""):
        """The tools this one request can use."""
        await self.world.binding()   # the connector, and the Card as it is now
        resource = f"urn:connection-hub:remote-mcp:{self.world.connector.connector_id}"
        view = self.module.DelegatedCredentialView(
            client_id="client-1", subject="owner-1", grantor_user_id="owner-1", registry_access_id="access-1", present=True,
            resource_grants={resource: ("external_mcp:use",)}, resource_operations={resource: ("search",)})

        class View:
            from_request = staticmethod(lambda _request: view)

        async def body():
            return json.dumps({"method": method, "params": {"name": name}}).encode()

        async def why_not(seen):
            return await _module().why_left_to_the_project(view=seen, access_service=self.world.access, connections=self.world.connections)
        self.module.DelegatedCredentialView, kept = View, self.module.DelegatedCredentialView
        self.made.clear()
        try:
            await self.module.build_remote_mcp_proxy_app(request=SimpleNamespace(body=body), service=self.world.servers, why_not=why_not)
        finally:
            self.module.DelegatedCredentialView = kept
        return list(self.made)


def test_the_other_door_to_the_same_connector_is_closed_as_well(world, monkeypatch):
    async def body():
        door = OtherDoor(world, monkeypatch)
        world.control = None
        [tool] = await door.ask("tools/list")
        [tool] = await door.ask("tools/call", tool.name)
        assert not (await tool.run({"text": "hello"}, None)).is_error and len(world.server.seen) == 1

        world.control, listed = PROJECT, world.server.listed
        assert await door.ask("tools/list") == []
        [tool] = await door.ask("tools/call", tool.name)
        said = await tool.run({"text": "hello"}, None)
        assert said.is_error and said.structured_content["code"] == REASON and said.structured_content["retryable"] is False
        assert said.structured_content["details"]["message"]
        assert len(world.server.seen) == 1 and world.server.listed == listed, "the service is asked nothing"

        world.connections = {}
        assert len(await door.ask("tools/list")) == 1, "without the declaration it is as before"
    go(body())


@pytest.mark.parametrize("card", ["missing", "unreadable", "somebody else's"])
def test_at_the_other_door_a_card_that_cant_be_read_uses_none(world, monkeypatch, card):
    async def body():
        world.connections, door = {}, OtherDoor(world, monkeypatch)
        [tool] = await door.ask("tools/list")   # its name, while nothing is declared
        world.connections = DECLARED
        real = world.binding

        async def binding():
            made = await real()

            async def read(**_):
                if card == "unreadable":
                    raise ConnectionError("made up")
                return None if card == "missing" else replace(world.access.card, client_id="client-2")
            world.access.effective_card_for_access_id = read
            return made
        monkeypatch.setattr(world, "binding", binding)
        assert await door.ask("tools/list") == []
        [tool] = await door.ask("tools/call", tool.name)
        said = await tool.run({"text": "hello"}, None)
        assert said.is_error and said.structured_content["code"] == "card_authority_unavailable" and said.structured_content["retryable"]
        assert world.server.seen == []
    go(body())
