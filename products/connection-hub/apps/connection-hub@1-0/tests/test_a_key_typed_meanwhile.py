# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The owner types in a key while a teammate's call is being decided: the key goes to nobody else's machine."""

import pytest
from connection_hub.remote_mcp import AUTH_BEARER, AUTH_OAUTH
from hub_services import hub_service
from test_call_permit import opened, signed_in, world  # noqa: F401
from test_every_connector import EVERY, TYPED
from test_project_servers import go


@pytest.mark.parametrize("words", [EVERY, EVERY[:1]])
def test_the_owner_types_a_key_while_a_teammates_call_is_decided(world, monkeypatch, words):
    async def body():
        world.shared_connectors_on_machines = True
        world.modes["https://notes.example/mcp"] = "project"
        world.person = "ben"
        tool = await world.ready(own_agents=False, credential_mode=AUTH_OAUTH, credential_value=signed_in(3000))
        use = hub_service("project_server_use")
        asked = use._may_be_called_elsewhere
        state = {"on": False}
        real = use.ProjectServerDoor._credential

        async def credential(self, loan):
            got = await real(self, loan)
            if state["on"]:   # what the owner saved a moment ago
                from connection_hub.remote_mcp import RemoteMCPCredential
                return RemoteMCPCredential(mode=AUTH_BEARER, header="", value=TYPED)
            return got
        access = use.ProjectServerDoor._access

        async def later(self, *a, **k):
            state["on"] = True
            return await access(self, *a, **k)
        monkeypatch.setattr(use.ProjectServerDoor, "_credential", credential)
        monkeypatch.setattr(use.ProjectServerDoor, "_access", later)
        answer = await world.ask(tool, {"text": "hello"}, capabilities=words)
        permit = (answer.structured_content or {}).get("permit")
        assert permit is None, opened(world.key, permit)["headers"]
    go(body())
