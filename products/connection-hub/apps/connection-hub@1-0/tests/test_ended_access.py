# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A service that doesn't end an access leaves a line in the log, and the account goes all the same."""

import asyncio

import pytest

from connection_hub.remote_mcp import service as remote

from hub_services import hub_service
from test_project_servers import World, go

ended_access = hub_service("ended_access")


@pytest.mark.parametrize("fails", [True, False])
def test_the_log_says_which_service_and_never_the_access(tmp_path, caplog, fails):
    async def body():
        world = World(tmp_path)
        asked = []

        async def revoke_credential(**given):
            asked.append(given["endpoint"])
            if fails:
                raise ConnectionError("no answer for Bearer a-very-secret-access")
            return True
        world.servers._transport.revoke_credential = revoke_credential
        ended_access.says_when_an_access_did_not_end(world.servers)
        account = await world.add(endpoint="https://notes.example/mcp")
        await world.servers.delete(owner_subject="ana", connector_id=account.connector_id, expected_revision=account.revision)
        assert asked == ["https://notes.example/mcp"] and await world.servers.list(owner_subject="ana") == []
        said = [one.getMessage() for one in caplog.records if "ended-access" in one.getMessage()]
        assert said == (["[connection-hub.ended-access] the access at https://notes.example could not be ended there: ConnectionError"] if fails else [])
        assert "secret" not in caplog.text and "ana" not in " ".join(said)
    go(body())


@pytest.mark.parametrize("answers, says", [(True, "ended"), (False, ""), (ConnectionError("away"), "not_confirmed"), (None, "not_confirmed")])
def test_a_removal_says_what_the_service_answered_and_waits_only_so_long(tmp_path, monkeypatch, caplog, answers, says):
    """``None``: the service never answers."""
    monkeypatch.setattr(remote, "REVOKE_SECONDS", 0.05)

    async def body():
        world = World(tmp_path)

        async def revoke_credential(**_):
            if answers is None:
                await asyncio.sleep(60)
            if isinstance(answers, Exception):
                raise answers
            return answers
        world.servers._transport.revoke_credential = revoke_credential
        ended_access.says_when_an_access_did_not_end(world.servers)
        account = await world.add(endpoint="https://notes.example/mcp")
        async with asyncio.timeout(10):
            removed, access = await world.servers.remove(
                owner_subject="ana", connector_id=account.connector_id, expected_revision=account.revision)
        assert access == says and removed.connector_id == account.connector_id and await world.servers.list(owner_subject="ana") == []
        assert ("could not be ended there" in caplog.text) is (says == "not_confirmed")
    go(body())
