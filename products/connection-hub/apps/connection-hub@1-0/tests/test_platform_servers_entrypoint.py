"""Where no server is marked for projects, the list of a person's services asks for nothing new."""

from __future__ import annotations

import asyncio

from test_project_servers_entrypoint import app, module  # noqa: F401 - app is a fixture
from test_platform_servers import settings


def test_nothing_new_is_asked_where_no_server_is_marked(app, monkeypatch):  # noqa: F811
    asked = []

    async def secret(_entrypoint):
        asked.append("secret")
        return "s"

    class Accounts:
        async def list_accounts(self):
            asked.append("accounts")
            return []

    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_state_secret", secret)
    monkeypatch.setattr(module, "_delegated_to_kdcube_store", lambda *_: Accounts())
    monkeypatch.setattr(module, "_own_server_address", lambda *_: "https://hub.example/x")

    async def says(resource):
        asked.append(resource)
        return []
    monkeypatch.setattr(module, "_own_server_says", says)

    async def body(connections):
        monkeypatch.setattr(module, "_connections_config", lambda _: connections)
        return await (await module._platform_servers(app)).offered("ana")

    assert asyncio.run(body(settings(project_decides=None))) == [] and asked == []
    assert asyncio.run(body(settings())) and asked == ["secret", "accounts"]
