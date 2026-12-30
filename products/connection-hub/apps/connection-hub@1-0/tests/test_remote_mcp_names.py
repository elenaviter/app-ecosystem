# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Several connections to one service: each has its own name, and the service has one for all of them."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
import test_project_servers as servers
from no_limits import NoLimits
from test_project_servers import World, run  # noqa: F401 - ``run`` is the fixture for PostgreSQL

from connection_hub.remote_mcp import AUTH_BEARER
from test_project_servers_entrypoint import module as entrypoint

names = entrypoint.remote_mcp_names

NOTES = "https://notes.example/mcp"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


class Names(dict):
    """The table's own rules are tried against PostgreSQL below."""

    async def of(self, owner):
        return {address: name for (person, address), name in self.items() if person == owner}

    async def keep(self, *, owner, endpoint, name):
        self[owner, names.address_of(endpoint)] = name

    async def forget(self, *, owner, endpoint):
        self.pop((owner, names.address_of(endpoint)), None)


@pytest.fixture
def app(world, monkeypatch):
    kept, person = Names(), SimpleNamespace(now="ana")
    monkeypatch.setattr(entrypoint, "_platform_user_id", lambda *_a, **_k: person.now)
    monkeypatch.setattr(entrypoint, "_remote_mcp_service", lambda _: world.servers)
    monkeypatch.setattr(entrypoint, "_outside_limits", lambda _: NoLimits())
    monkeypatch.setattr(entrypoint, "_service_names", lambda _: kept)
    monkeypatch.setattr(entrypoint, "_lent_apps", lambda _: None)

    async def nothing(*_a, **_k):
        return None
    monkeypatch.setattr(entrypoint, "_end_server_loans", nothing)

    async def none_refused(*_a, **_k):
        return frozenset()
    monkeypatch.setattr(entrypoint, "_sign_ins_refused", none_refused)
    hub = SimpleNamespace(pg_pool=object())

    def do(operation, **data):
        work = getattr(entrypoint.ConnectionHubEntrypoint, "remote_mcp_" + operation)
        return asyncio.run(work(hub, **({"data": data} if data else {})))
    do.kept, do.person = kept, person
    return do


def add(do, label="Our notes", endpoint=NOTES, **more):
    return do("connector_create", label=label, endpoint=endpoint, credential_mode=AUTH_BEARER, credential_value="k" * 20, **more)


def test_accounts_of_one_service_stand_under_its_name(app):
    first = add(app, "Company", service_label="Notes")["connector"]
    assert add(app, "Private", endpoint="https://NOTES.example/mcp/", service_label="Something else")["ok"]
    listed = {one["label"]: one["service_label"] for one in app("connectors_list")["items"]}
    assert listed == {"Company": "Notes", "Private": "Notes"}   # one more account doesn't rename the service
    said = app("connector_rename", connector_id=first["connector_id"], expected_revision=1, service_label="  Team   notes ")
    assert said["connector"]["service_label"] == "Team notes" and said["connector"]["revision"] == 1
    assert {one["service_label"] for one in app("connectors_list")["items"]} == {"Team notes"}
    app.person.now = "ben"   # somebody else's name for the same service is their own
    assert add(app, "Company")["ok"] and [one["service_label"] for one in app("connectors_list")["items"]] == [""]


def test_a_new_name_keeps_the_sign_in_and_every_yes(app, world):
    loan = asyncio.run(world.lend())
    before = world.connector
    after = app("connector_rename", connector_id=before.connector_id, expected_revision=1, label="Library")["connector"]
    assert (after["label"], after["revision"]) == ("Library", 2)
    now = asyncio.run(world.servers.get(owner_subject="ana", connector_id=before.connector_id))
    assert servers.loans.incarnation_of(now) == loan["incarnation"] and now.credential_ref == before.credential_ref
    [shown] = asyncio.run(world.people.mine(owner="ana", project_ref=servers.LIBRARY))["loans"]
    assert (shown["name"], shown["state"]) == ("Library", "active")
    late = app("connector_rename", connector_id=before.connector_id, expected_revision=1, label="Again")
    assert (late["ok"], late["status"], late["current_revision"]) == (False, 409, 2)


def test_two_accounts_of_one_service_never_have_one_name(app):
    first = add(app, "Company")["connector"]
    assert add(app, "company")["error"] == "connector_name_taken"
    assert add(app, "Company", endpoint="https://other.example/mcp")["ok"]   # another service may use the word
    second = add(app, "Private")["connector"]
    rename = lambda **how: app("connector_rename", connector_id=second["connector_id"], expected_revision=1, **how)
    assert rename(label="COMPANY")["error"] == "connector_name_taken"
    assert rename(label="PRIVATE")["ok"]   # its own name in other letters
    assert app("connector_start_oauth", label="Company", endpoint=NOTES)["error"] == "connector_name_taken"
    assert app("connector_delete", connector_id=first["connector_id"], expected_revision=1)["removed"]
    assert add(app, "Company")["ok"]   # the name of a removed one is free


@pytest.mark.parametrize("name", ["", "   ", "x" * 161, "a\x07b", "a\u202eb", 7, None])
def test_a_name_is_one_that_can_be_read(app, name):
    one = add(app)["connector"]
    for field in ("label", "service_label"):
        said = app("connector_rename", connector_id=one["connector_id"], expected_revision=1, **{field: name})
        assert said["ok"] is False and said["error"] == "connector_label_invalid"
    assert app("connectors_list")["items"][0]["label"] == "Our notes" and not app.kept


def test_a_name_from_a_sign_in_that_was_given_up_does_not_stay(app, monkeypatch):
    class SignIn:
        async def start(self, **_):
            return {"authorize_url": "https://notes.example/authorize"}
    monkeypatch.setattr(entrypoint, "_remote_mcp_oauth_service", lambda _: SignIn())
    monkeypatch.setattr(entrypoint, "_remote_mcp_oauth_callback_url", lambda *_a: "https://hub.example/back")
    begin = lambda **how: app("connector_start_oauth", label="Company", endpoint=NOTES, **how)
    assert begin(service_label="Notin")["ok"] and list(app.kept.values()) == ["Notin"]
    assert begin(service_label="Notion")["ok"] and list(app.kept.values()) == ["Notion"]
    assert add(app)["ok"] and not app.kept   # connected without a name for the service: none is made up
    assert add(app, "Private", service_label="Notes")["ok"] and list(app.kept.values()) == ["Notes"]
    assert add(app, "Third", service_label="Other")["ok"] and list(app.kept.values()) == ["Notes"]


def test_nobody_renames_somebody_elses(app):
    one = add(app, service_label="Notes")["connector"]
    app.person.now = "ben"
    assert app("connector_rename", connector_id=one["connector_id"], expected_revision=1, label="Mine", service_label="Mine")["status"] == 404
    assert list(app.kept.values()) == ["Notes"]


def test_a_services_name_goes_with_its_last_account(app):
    one, two = add(app, "Company", service_label="Notes")["connector"], add(app, "Private")["connector"]
    assert app("connector_delete", connector_id=one["connector_id"], expected_revision=1)["removed"] and app.kept
    assert app("connector_delete", connector_id=two["connector_id"], expected_revision=1)["removed"] and not app.kept


@pytest.mark.parametrize("status, said", [(401, "remote_mcp_credential_refused"), (403, "remote_mcp_credential_refused"),
                                          (500, "remote_mcp_connector_unavailable"), (None, "remote_mcp_connector_unavailable")])
def test_a_key_the_server_refused_is_told_from_a_server_that_is_away(app, world, status, said):
    class Failed(Exception):
        status_code = status

    async def discover(**_):
        raise Failed("k" * 20)
    world.server.discover = discover
    answer = add(app)
    assert answer["error"] == said and "k" * 20 not in str(answer) and app("connectors_list")["items"] == []


def test_a_name_that_cannot_be_kept_leaves_the_connection(app, monkeypatch):
    class Away(Names):
        async def keep(self, **_):
            raise ConnectionError("db.example")
    monkeypatch.setattr(entrypoint, "_service_names", lambda _: Away())
    one = add(app, service_label="Notes")
    assert one["ok"] and len(app("connectors_list")["items"]) == 1
    said = app("connector_rename", connector_id=one["connector"]["connector_id"], expected_revision=1, service_label="Library")
    assert said["ok"] is False   # there the name is all that was asked for


def test_names_that_cannot_be_read_leave_the_list_whole(app, monkeypatch):
    add(app)

    class Away:
        async def of(self, _owner):
            raise ConnectionError("db.example")
    monkeypatch.setattr(entrypoint, "_service_names", lambda _: Away())
    assert [one["service_label"] for one in app("connectors_list")["items"]] == [""]


async def of_the_hub():
    return "made-up-secret-of-this-hub"


def test_the_table(run):  # noqa: F811
    async def test(_records, where):
        kept = names.PostgresServiceNames(**where, secret=of_the_hub)
        await kept.ensure_schema()
        await kept.ensure_schema()

        async def named(person, address=NOTES):
            return (await kept.of(person)).get(address, "")
        await kept.keep(owner="ana", endpoint=NOTES + "/", name="Notes")
        await kept.keep(owner="ben", endpoint=NOTES, name="Ben's")
        assert await named("ana") == "Notes"
        await kept.keep(owner="ana", endpoint=NOTES, name="Team notes")
        assert await named("ana") == "Team notes" and len(await kept.of("ana")) == 1
        await kept.forget(owner="ana", endpoint=NOTES)
        assert await named("ana") == "" and await named("ben") == "Ben's"

        async def another():
            return "another"

        async def none():
            return ""
        changed = names.PostgresServiceNames(**where, secret=another)
        assert (await changed.of("ben")).get(NOTES, "") == "", "with another secret a name is lost, nothing fails"
        with pytest.raises(names.RemoteMCPRecordError):
            await names.PostgresServiceNames(**where, secret=none).keep(owner="ben", endpoint=NOTES, name="Notes")
    run(test)


def test_no_row_holds_an_address_and_one_from_before_loses_it_when_it_is_read(run):  # noqa: F811
    async def test(_records, where):
        kept, keyed = names.PostgresServiceNames(**where, secret=of_the_hub), "https://notes.example/s/a1b2c3d4e5f6a7b8c9d0/mcp"
        await kept.ensure_schema()
        async with where["pool"].acquire() as connection:
            for address, name in ((keyed, "Shelf"), (NOTES, "Notes")):
                await connection.execute(f"INSERT INTO {kept._table} (owner_subject, address, name) VALUES ('ana', $1, $2)", address, name)
        for _ in range(2):
            seen = await kept.of("ana")
            assert (seen.get(keyed), seen.get(NOTES), len(seen)) == ("Shelf", "Notes", 2)
        async with where["pool"].acquire() as connection:
            assert "example" not in repr([dict(row) for row in await connection.fetch(f"SELECT * FROM {kept._table}")])
        await kept.forget(owner="ana", endpoint=keyed)
        assert len(await kept.of("ana")) == 1
    run(test)


def test_two_keys_at_one_service_are_one_group_and_no_key_is_in_its_name():
    one, other = (names.address_of(f"https://notes.example/s/{key}/mcp") for key in ("a1b2c3d4e5f6a7b8c9d0", "z9y8x7w6v5u4t3s2r1q0"))
    assert one == other and "a1b2" not in one and one.startswith("https://notes.example/hidden/")
    assert names.address_of(one) == one
    assert "made-up" not in names.address_of("https://notes.example/mcp?key=made-up-key")
