"""An app one person entered at an outside service, lent to a project's members: who may, what a member's account keeps,
and what is left when it ends."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from types import SimpleNamespace

import pytest
from no_limits import NoLimits

from connection_hub.remote_mcp import AUTH_OAUTH, RemoteMCPConnectorConflict, RemoteMCPConnectorNotFound, RemoteMCPOAuthCredential
from connection_hub.remote_mcp import service as service_module
from connection_hub.remote_mcp.service import RemoteMCPConnectorService
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path
from pathlib import Path

_name, entry = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
lent = __import__(entry.LentApps.__module__, fromlist=["x"])
refusal_there = __import__(entry.LentApps.__module__.replace("lent_apps", "project_server_use"), fromlist=["x"]).refusal_there

LIBRARY, GARDEN = "work:project:library", "work:project:garden"
KILN = "https://mcp.kiln.example/mcp"
SECRET = "the-secret-of-anas-app"
REF = "remote_mcp.{}.sign_in." + "a" * 32
BEGUN = "remote_mcp.oauth_state." + "b" * 32


def signed_in(**other):
    return {**json.loads(RemoteMCPOAuthCredential(
        access_token="access", client_id="anas-app", client_secret=SECRET, token_endpoint="https://sign-in.kiln.example/token",
        revocation_endpoint="https://sign-in.kiln.example/revoke", token_endpoint_auth_method="client_secret_post",
        client_source="provisioned", agreed_sign_in_origins=("https://sign-in.kiln.example",)).to_json()), **other}


class Kept(dict):
    """The store of secrets as it is written."""
    async def set(self, *, owner_subject, secret_ref, value):
        self[owner_subject, secret_ref] = value

    async def get(self, *, owner_subject, secret_ref):
        return self.get_now(owner_subject, secret_ref)

    def get_now(self, *which):
        return dict.get(self, which)

    async def delete(self, *, owner_subject, secret_ref):
        self.pop((owner_subject, secret_ref), None)


class World:
    def __init__(self, store):
        self.store, self.kept, self.people, self.now = store, Kept(), {}, 1_000.0
        self.admins, self.members = {(LIBRARY, "ana")}, {(LIBRARY, "ana"), (LIBRARY, "ben"), (LIBRARY, "cleo")}
        self.asked, self.withdrawn, self.silent, self.service_away = [], [], False, False
        self.unread = 0   # how often the store of secrets answers with nothing for ana, as it does when it is away
        self.apps = lent.LentApps(store=store, accounts=self, role=self.role, withdraw=self.withdraw, address=lambda one: one)
        self.secrets = lent.LentSecrets(self.kept, lambda: self.apps, lambda: self.now)

    async def role(self, project_ref, person, endpoint, *, member):
        self.asked.append((person, member))
        if self.silent:
            raise ConnectionError("board.example")
        return (project_ref, person) in (self.members if member else self.admins)

    async def withdraw(self, member, connector, credential):
        self.withdrawn.append((member, json.loads(credential)["client_secret"]))
        if self.service_away:
            raise ConnectionError("kiln.example")
        return True

    async def account(self, person, connector_id, endpoint=KILN, **other):
        ref = REF.format(connector_id)
        self.people[person, connector_id] = SimpleNamespace(
            connector_id=connector_id, endpoint=endpoint, credential_mode=AUTH_OAUTH, credential_ref=ref)
        await self.secrets.set(owner_subject=person, secret_ref=ref, value=json.dumps(signed_in(**other)))
        return ref

    async def get(self, *, owner_subject, connector_id):
        if (owner_subject, connector_id) not in self.people:
            raise RemoteMCPConnectorNotFound()
        return self.people[owner_subject, connector_id]

    async def resolve_credential(self, *, owner_subject, connector_id):
        value = self.kept.get_now(owner_subject, (await self.get(owner_subject=owner_subject, connector_id=connector_id)).credential_ref)
        if owner_subject == "ana" and self.unread:
            self.unread, value = self.unread - 1, None
        if not value:
            raise RemoteMCPConnectorConflict("connector_credential_unavailable")
        return SimpleNamespace(mode=AUTH_OAUTH, value=value)

    async def lend(self, **other):
        return await self.apps.lend(**{"owner": "ana", "project_ref": LIBRARY, "connector_id": "anas", **other})

    async def lent_to(self, member, connector_id="", **other):
        """A member connects, as the sign-in does it: what it starts with is what their account is kept with."""
        client = await self.apps.for_sign_in(member=member, project_ref=LIBRARY, endpoint=KILN)
        return await self.account(member, connector_id or f"{member}s", client_loan=client["client_loan"], client_id=client["client_id"],
                                  client_secret=client["client_secret"], **other)

    async def read(self, member, ref):
        return json.loads(await self.secrets.get(owner_subject=member, secret_ref=ref))


async def refuses(reason, work):
    with pytest.raises(RemoteMCPConnectorConflict) as found:
        await work
    assert found.value.reason == reason


@pytest.fixture
def run():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")

    def start(test):
        async def body():
            pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
            store = lent.PostgresLentApps(pool=pool, tenant="t" + uuid.uuid4().hex[:10], project="p", application="board")
            try:
                await store.ensure_schema()
                await store.ensure_schema()
                world = World(store)
                await world.account("ana", "anas")
                await test(world)
            finally:
                await pool.execute(f"DROP SCHEMA IF EXISTS {store._schema} CASCADE")
                await pool.close()
        asyncio.run(body())
    return start


def test_a_member_signs_in_with_it_and_the_secret_stays_with_its_owner(run):
    async def test(world):
        await world.lend()
        client = await world.apps.for_sign_in(member="ben", project_ref=LIBRARY, endpoint=KILN)
        assert (client["client_secret"], client["confirmed_secret_hosts"]) == (SECRET, ["sign-in.kiln.example"] * 2)
        assert client["agreed_sign_in_origins"] == ["https://sign-in.kiln.example"]
        ref = await world.lent_to("ben")
        assert SECRET not in world.kept.get_now("ben", ref) and "client_loan" in world.kept.get_now("ben", ref)
        assert (await world.read("ben", ref))["client_secret"] == SECRET
        assert RemoteMCPOAuthCredential.from_mapping(await world.read("ben", ref)).client_loan == client["client_loan"]
        # a sign-in under way is kept without it too
        await world.secrets.set(owner_subject="ben", secret_ref=BEGUN, value=json.dumps(
            {"schema": "s", "transaction": {"client_id": "anas-app", "client_secret": SECRET, "client_loan": client["client_loan"],
                                             "token_endpoint": "https://sign-in.kiln.example/token",
                                             "revocation_endpoint": "https://sign-in.kiln.example/revoke"}}))
        assert SECRET not in world.kept.get_now("ben", BEGUN)
        assert (await world.read("ben", BEGUN))["transaction"]["client_secret"] == SECRET
    run(test)


def test_only_an_owner_or_admin_lends_and_only_an_app_they_entered_themselves(run):
    async def test(world):
        world.admins.add((GARDEN, "ana"))
        await refuses("oauth_app_not_yours", world.lend(connector_id="nowhere"))
        await refuses("oauth_app_not_yours", world.lend(owner="ben"))
        await world.account("ana", "registered", client_source="dynamic_client_registration")
        await refuses("oauth_app_not_yours", world.lend(connector_id="registered"))
        await world.account("ana", "private", endpoint="https://mcp.kiln.example/u/7Hq2Lm9ZtR4b/mcp")
        await refuses("oauth_app_address_is_private", world.lend(connector_id="private"))
        world.admins.clear()
        await refuses("project_account_owner_or_admin_required", world.lend())
        world.silent = True
        await refuses("oauth_app_unavailable", world.lend())
        world.silent, world.admins = False, {(LIBRARY, "ana"), (LIBRARY, "ben")}
        await world.lend()
        await world.lend()   # pressed twice
        ref = await world.lent_to("ben")
        await refuses("oauth_app_not_yours", world.lend(owner="ben", connector_id="bens"))   # nobody lends on what was lent to them
        await world.account("ben", "other")
        await refuses("oauth_app_already_lent", world.lend(owner="ben", connector_id="other"))
        assert ref
    run(test)


def test_it_is_for_members_of_that_project_and_for_exactly_that_address(run):
    async def test(world):
        await world.lend()
        for about in ({"member": "dana"}, {"project_ref": GARDEN}, {"endpoint": KILN + "/two"}, {"endpoint": "https://mcp.kiln.example/v2/mcp"}):
            await refuses("oauth_app_not_lent", world.apps.for_sign_in(**{"member": "ben", "project_ref": LIBRARY, "endpoint": KILN, **about}))
        assert await world.apps.shown("ben", [LIBRARY, GARDEN]) == [
            {"project_ref": LIBRARY, "endpoint": KILN, "mine": False, "signs_in_at": "sign-in.kiln.example"}]
        assert (await world.apps.shown("ana", [LIBRARY]))[0]["mine"] is True
        assert await world.apps.shown("dana", [LIBRARY]) == []
        own = "https://" + KILN.split("/")[2]
        await world.account("ana", "anas", agreed_sign_in_origins=[own, "https://login.example"])
        assert (await world.apps.shown("ben", [LIBRARY]))[0]["signs_in_at"] == "login.example"
        assert "signs_in_at" not in (await world.apps.shown("ana", [LIBRARY]))[0]   # its owner was asked
        world.unread = 1
        assert await world.apps.shown("ben", [LIBRARY]) == [{"project_ref": LIBRARY, "endpoint": KILN, "mine": False}]
        world.silent = True
        assert await world.apps.shown("ben", [LIBRARY]) == []
    run(test)


def test_taken_back_it_ends_at_the_next_call_and_the_accesses_are_withdrawn_with_the_secret(run):
    async def test(world):
        await world.lend()
        ben, cleo = await world.lent_to("ben"), await world.lent_to("cleo")
        await refuses("project_account_owner_or_admin_required", world.apps.take_back(person="ben", project_ref=LIBRARY, endpoint=KILN))
        assert (await world.apps.take_back(person="ana", project_ref=LIBRARY, endpoint=KILN))["ended"]
        assert sorted(world.withdrawn) == [("ben", SECRET), ("cleo", SECRET)]
        for member, ref in (("ben", ben), ("cleo", cleo)):
            await refuses("oauth_app_ended", world.secrets.get(owner_subject=member, secret_ref=ref))
            assert await world.apps.about(member, world.people[member, f"{member}s"]) == {"app_ended": True, "access_withdrawn": True}
        assert await world.apps.about("ana", world.people["ana", "anas"]) == {"own_app": True, "return_address": ""}
        await refuses("oauth_app_not_lent", world.apps.take_back(person="ana", project_ref=LIBRARY, endpoint=KILN))
        await world.lend()   # lent again: a new loan, the old accounts stay ended
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="ben", secret_ref=ben))
    run(test)


def test_what_a_service_did_not_take_back_is_said_and_stops_nothing(run):
    async def test(world):
        await world.lend()
        await world.lent_to("ben")
        world.service_away = True
        await world.apps.end_of_account("ana", "anas")   # its owner removes the account with the app
        assert world.withdrawn == [("ben", SECRET)]
        assert await world.apps.about("ben", world.people["ben", "bens"]) == {"app_ended": True, "access_withdrawn": False}
    run(test)


def test_where_nothing_is_renewed_the_application_is_asked_once_a_day(run):
    async def test(world):
        await world.lend()
        ref = await world.lent_to("ben")
        world.asked.clear()
        await world.read("ben", ref)   # nobody was asked about a new one yet
        assert sorted(world.asked) == [("ana", False), ("ben", True)]
        world.asked.clear()
        for _ in range(3):
            await world.read("ben", ref)
        assert world.asked == []
        world.members.discard((LIBRARY, "ben"))
        await world.read("ben", ref)
        await world.store._pool.execute(f"UPDATE {world.store._accounts} SET asked_at=NOW() - INTERVAL '25 hours'")
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="ben", secret_ref=ref))
        assert ("ben", True) in world.asked
        world.members.add((LIBRARY, "ben"))   # a member again: their account works again, the loan never ended
        await world.read("ben", ref)
        world.asked.clear()
        await world.read("ben", ref)
        assert world.asked == []
    run(test)


def test_at_a_renewal_both_are_asked_and_silence_ends_nothing(run):
    async def test(world):
        await world.lend()
        ref = await world.lent_to("ben", expires_at=1_030)
        assert (await world.read("ben", ref))["expires_at"] == 1_030
        world.asked.clear()
        await world.read("ben", ref)
        assert sorted(world.asked) == [("ana", False), ("ben", True)]
        world.silent = True
        await refuses("oauth_app_unavailable", world.secrets.get(owner_subject="ben", secret_ref=ref))
        world.silent = False
        renewed = {**await world.read("ben", ref), "access_token": "newer"}   # a renewal writes the whole record anew
        await world.secrets.set(owner_subject="ben", secret_ref=ref, value=json.dumps(renewed))
        assert "newer" in world.kept.get_now("ben", ref) and SECRET not in world.kept.get_now("ben", ref)
        world.admins.clear()   # only a member now: no app of theirs is lent any more
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="ben", secret_ref=ref))
        assert world.withdrawn == [("ben", SECRET)]
        world.admins.add((LIBRARY, "ana"))
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="ben", secret_ref=ref))
    run(test)


def test_a_new_secret_counts_for_everybody_at_once_and_another_app_for_nobody(run):
    async def test(world):
        await world.lend()
        ref = await world.lent_to("ben")
        await world.read("ben", ref)
        await world.account("ana", "anas", client_secret="a-newer-one")
        assert (await world.read("ben", ref))["client_secret"] == "a-newer-one"
        await world.account("ana", "anas", token_endpoint="https://elsewhere.example/token")
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="ben", secret_ref=ref))   # never to where ben's goes
        assert await world.apps.about("ben", world.people["ben", "bens"]) == {"app_ended": True}   # lent still: connect again
        again = await world.lent_to("ben", "bens2", token_endpoint="https://elsewhere.example/token")
        assert (await world.read("ben", again))["client_secret"] == SECRET
        assert await world.apps.about("ben", world.people["ben", "bens2"]) == {}
        await world.account("ana", "anas", client_id="another-app")
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="ben", secret_ref=ref))
        await refuses("oauth_app_ended", world.apps.for_sign_in(member="cleo", project_ref=LIBRARY, endpoint=KILN))
    run(test)


def test_a_sign_in_that_would_send_the_secret_elsewhere_ends_before_it_begins(run):
    """Another path at the same host can serve a separate tenant of the sign-in server."""
    async def test(world):
        await world.lend()
        client = await world.apps.for_sign_in(member="ben", project_ref=LIBRARY, endpoint=KILN)
        begun = {"client_id": "anas-app", "client_secret": SECRET, "client_loan": client["client_loan"], "endpoint": KILN,
                 "token_endpoint": "https://sign-in.kiln.example/token", "revocation_endpoint": "https://sign-in.kiln.example/revoke"}
        for other in ({"token_endpoint": "https://sign-in.kiln.example/bens/token"}, {"revocation_endpoint": "https://sign-in.kiln.example/x"},
                      {"endpoint": "https://mcp.bens.example/mcp"}, {"client_id": "bens-app"}):
            await refuses("oauth_app_ended", world.secrets.set(owner_subject="ben", secret_ref=BEGUN, value=json.dumps(
                {"transaction": {**begun, **other}})))
        assert ("ben", BEGUN) not in world.kept
        await world.secrets.set(owner_subject="ben", secret_ref=BEGUN, value=json.dumps({"transaction": begun}))
        await world.store.end(client["client_loan"], by="ana", reason="lender")   # taken back while ben is at the service
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="ben", secret_ref=BEGUN))
    run(test)


@pytest.mark.parametrize("kept, told", [({}, ""), ({"callback_url": "https://hub.example/short"}, "https://hub.example/short")])
def test_a_member_comes_back_to_the_address_the_apps_owner_gave_the_service(run, kept, told):
    async def test(world):
        await world.account("ana", "anas", **kept)
        await world.lend()
        assert (await world.apps.for_sign_in(member="ben", project_ref=LIBRARY, endpoint=KILN))["return_address"] == told
    run(test)


def test_with_an_app_of_ones_own_in_its_place_an_account_has_no_loan_any_more(run):
    async def test(world):
        await world.lend()
        await world.lent_to("ben")
        ref = await world.account("ben", "bens", client_id="bens-app", client_secret="bens-own")
        await world.apps.take_back(person="ana", project_ref=LIBRARY, endpoint=KILN)
        assert (await world.read("ben", ref))["client_secret"] == "bens-own"
        assert await world.apps.about("ben", world.people["ben", "bens"]) == {"own_app": True, "return_address": ""}
    run(test)


def _asked(monkeypatch, payload, *, actor="ben", session="s", endpoint=KILN, kept_return=""):
    async def for_sign_in(**about):
        return {"client_id": "anas-app", "client_secret": SECRET, "client_loan": "loan", "agreed_sign_in_origins": ["https://slack.example"],
                "return_address": kept_return, **about}
    monkeypatch.setattr(entry, "_lent_apps", lambda _: SimpleNamespace(for_sign_in=for_sign_in))
    monkeypatch.setattr(entry, "_protected_lifecycle_actor", lambda _: actor)
    monkeypatch.setattr(entry, "_browser_session", lambda _: session)
    return asyncio.run(entry._with_lent_app(object(), "ben", endpoint, payload))


def test_only_this_server_says_which_loan_it_is(monkeypatch):
    mine = {"client_id": "bens", "client_secret": "s"}
    assert _asked(monkeypatch, {"oauth_client": {**mine, "client_loan": "loan"}})["oauth_client"] == mine
    asked = _asked(monkeypatch, {"app_of_project": LIBRARY, "oauth_client": {**mine, "client_loan": "other"}, "agreed_sign_in": {"x": 1}})
    assert (asked["oauth_client"]["client_loan"], asked["oauth_client"]["endpoint"]) == ("loan", KILN) and "app_of_project" not in asked
    assert asked["agreed_sign_in"] == {"gets_access": "https://mcp.kiln.example", "sign_in_origins": ["https://slack.example"]}
    # nor what the app's return address is: it is the one kept with the app, and none for anybody else's request
    assert "return_address" not in _asked(monkeypatch, {"oauth_client": mine, "return_address": "https://bens.example"})
    lent_one = {"app_of_project": LIBRARY, "return_address": "https://bens.example"}
    asked = _asked(monkeypatch, lent_one, kept_return="https://hub.example/short")
    assert asked["return_address"] == "https://hub.example/short" and "return_address" not in asked["oauth_client"]
    assert _asked(monkeypatch, lent_one)["return_address"] == ""
    for who in ({"actor": ""}, {"actor": "ana"}, {"session": ""}):   # an agent's Card is nobody here
        with pytest.raises(lent.LentAppRefused):
            _asked(monkeypatch, {"app_of_project": LIBRARY}, **who)


def test_a_connection_keeps_its_own_address_whatever_the_request_says(monkeypatch):
    """Else an app lent for one service would sign in at another that somebody has connected before."""
    asked = []

    async def one(**_):
        return SimpleNamespace(endpoint="https://mcp.bens.example/mcp", address_missing=False, connector_id="bens")

    async def lent_app(_entry, _owner, endpoint, payload):
        asked.append(endpoint)
        raise lent.LentAppRefused("oauth_app_not_lent")

    async def naming(_):
        return SimpleNamespace(of=lambda _one: "")
    monkeypatch.setattr(entry, "_platform_user_id", lambda *_a, **_k: "ben")
    monkeypatch.setattr(entry, "_remote_mcp_service", lambda _: SimpleNamespace(get=one))
    monkeypatch.setattr(entry, "_service_naming", naming)
    monkeypatch.setattr(entry, "_outside_limits", lambda _: NoLimits())
    monkeypatch.setattr(entry, "_with_lent_app", lent_app)
    said = asyncio.run(entry.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(SimpleNamespace(), data={
        "connector_id": "bens", "expected_revision": 1, "endpoint": KILN, "app_of_project": LIBRARY}))
    assert (said["error"], asked) == ("oauth_app_not_lent", ["https://mcp.bens.example/mcp"])


def test_a_members_call_has_the_lent_secret_and_a_place_among_their_calls(run, monkeypatch, tmp_path):
    """The service as this app builds it: the store that fills in a lent secret stands inside the limits. Neither shows that the
    other is missing, so both are asked for here."""
    from connection_hub.remote_mcp.models import RemoteMCPDiscovery
    seen, places = [], []

    class Outside:
        async def discover(self, *, connector_id, **_):
            return RemoteMCPDiscovery.build(connector_id=connector_id, tools=[{"name": "fire", "input_schema": {"type": "object"}}])

        async def call_tool(self, **_):
            assert places == ["ben"], "the place is taken before anything goes out"
            return "fired"

    class Limits(NoLimits):
        numbers = SimpleNamespace(longest_answer=60)

        async def add(self, _owner, _count, create):
            return await create()

        async def place(self, owner, **_):
            async def leave():
                places.append("left")
            places.append(owner)
            return SimpleNamespace(waited=False, leave=leave)

    async def test(world):
        async def headers(*, credential, **_):
            seen.append(json.loads(credential.value)["client_secret"])
            return {}

        async def address(endpoint):
            return endpoint
        monkeypatch.setattr(entry, "KDCubeRemoteMCPSecretStore", lambda **_: world.kept)
        monkeypatch.setattr(entry, "_lent_apps", lambda _: world.apps)
        monkeypatch.setattr(entry, "_outside_limits", lambda _: Limits())
        monkeypatch.setattr(entry, "_storage_root_or_error", lambda _: tmp_path)
        monkeypatch.setattr(entry, "_connections_config", lambda _: {})
        await world.lend()
        client = await world.apps.for_sign_in(member="ben", project_ref=LIBRARY, endpoint=KILN)
        service = entry._remote_mcp_service(object())
        inner = getattr(service, "_service", service)
        inner._transport, inner._transport_headers = Outside(), headers
        inner._endpoint_policy = SimpleNamespace(validate=address)
        account = await service.create(owner_subject="ben", label="Kiln", endpoint=KILN, credential_mode=AUTH_OAUTH, credential_value=json.dumps(
            signed_in(client_loan=client["client_loan"], client_id=client["client_id"], client_secret=client["client_secret"])))
        assert SECRET not in world.kept.get_now("ben", account.credential_ref)
        seen.clear()

        def refused(code, message):
            return RuntimeError(code, message)
        assert await service.one_call(lambda: service.call_tool(connector=account, tool_name="fire", arguments={}), refused) == "fired"
        assert (seen, places) == ([SECRET], ["ben", "left"])
    run(test)


def test_a_loan_that_is_none_gives_nothing(run):
    async def test(world):
        await world.account("dana", "danas", client_loan="made-up")
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="dana", secret_ref=REF.format("danas")))
        await world.lend()
        app = await world.store.at(LIBRARY, KILN)
        await world.account("dana", "danas", client_loan=app["app_id"])   # no member there, and asked about at once
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="dana", secret_ref=REF.format("danas")))
    run(test)


@pytest.mark.parametrize("mode", ["bearer", "header"])
def test_what_a_person_types_as_a_key_is_never_read_for_a_loan(run, mode):
    """Through the real service, which names what it keeps: with the right number in it, the text comes back as it was typed."""
    async def test(world):
        await world.lend()
        loan = (await world.store.at(LIBRARY, KILN))["app_id"]
        member = signed_in(client_loan=loan, client_secret="")
        service = RemoteMCPConnectorService.__new__(RemoteMCPConnectorService)
        service._secret_store = world.secrets
        for typed in (json.dumps(member), json.dumps({"transaction": member})):
            ref = service_module._new_credential_ref("mcp_" + "1" * 24, mode)
            await world.secrets.set(owner_subject="ben", secret_ref=ref, value=typed)
            one = SimpleNamespace(credential_mode=mode, credential_header="X-Key", credential_ref=ref, owner_subject="ben")
            assert (await service._credential(one)).value == typed and SECRET not in typed
        assert await world.store.accounts(loan) == []
    run(test)


def test_only_a_sign_in_this_server_made_gets_the_name_of_one():
    names = {mode: service_module._new_credential_ref("mcp_1", mode) for mode in ("none", "bearer", "header", "oauth")}
    assert names["none"] == "" and [bool(lent._ACCOUNT.fullmatch(names[one])) for one in ("bearer", "header", "oauth")] == [False, False, True]


def test_a_secret_that_cannot_be_read_for_a_moment_ends_nothing(run):
    async def test(world):
        await world.lend()
        ref = await world.lent_to("ben")
        await world.read("ben", ref)
        for asked_again in (False, True):
            if asked_again:
                await world.store._pool.execute(f"UPDATE {world.store._accounts} SET asked_at=NOW() - INTERVAL '25 hours'")
            world.unread = 1
            await refuses("oauth_app_unavailable", world.secrets.get(owner_subject="ben", secret_ref=ref))
            assert (await world.read("ben", ref))["client_secret"] == SECRET
        world.unread = 1
        await refuses("oauth_app_unavailable", world.apps.for_sign_in(member="cleo", project_ref=LIBRARY, endpoint=KILN))
        world.unread = 1   # their page says who can change it, and so does the word for their agents
        assert await world.apps.about("ben", world.people["ben", "bens"]) == {"app_unavailable": True}
        world.unread = 1
        with pytest.raises(lent.LentAppRefused) as lost:
            await world.secrets.get(owner_subject="ben", secret_ref=ref)
        assert refusal_there(lost.value) == "project_server_app_needs_its_lender"
        await world.store._pool.execute(f"UPDATE {world.store._accounts} SET asked_at=NULL")
        world.silent = True   # the application is away: nobody has to do anything
        with pytest.raises(lent.LentAppRefused) as away:
            await world.secrets.get(owner_subject="ben", secret_ref=ref)
        assert (away.value.reason, refusal_there(away.value)) == ("oauth_app_unavailable", "")
        world.silent = False
        assert await world.apps.about("ben", world.people["ben", "bens"]) == {}
        del world.people["ana", "anas"]   # gone for good: that ends it
        await refuses("oauth_app_ended", world.secrets.get(owner_subject="ben", secret_ref=ref))
    run(test)


def test_a_renewed_sign_in_is_kept_whatever_else_is_away(run):
    """The service may have ended the one before: a renewed one that isn't written down is lost."""
    async def test(world):
        await world.lend()
        ref = await world.lent_to("ben")
        renewed = {**await world.read("ben", ref), "refresh_token": "the-next-one"}
        world.unread, world.silent = 5, True
        await world.secrets.set(owner_subject="ben", secret_ref=ref, value=json.dumps(renewed))
        pool, world.store._pool = world.store._pool, None   # nor the records
        await world.secrets.set(owner_subject="ben", secret_ref=ref, value=json.dumps(renewed))
        world.store._pool, world.unread, world.silent = pool, 0, False
        assert SECRET not in world.kept.get_now("ben", ref)
        assert (await world.read("ben", ref))["refresh_token"] == "the-next-one"
    run(test)


def test_an_account_of_an_ended_loan_can_be_removed_and_connected_again():
    """The reason stops neither: there is nothing to withdraw with, and nothing else is wrong with the account."""
    class Refuses:
        async def get(self, **_):
            raise lent.LentAppRefused(reason)
    service = RemoteMCPConnectorService.__new__(RemoteMCPConnectorService)
    service._secret_store = Refuses()
    one = SimpleNamespace(credential_mode=AUTH_OAUTH, credential_header="", credential_ref="r", owner_subject="ben")
    for reason in (lent.ENDED, lent.UNKNOWN):
        assert asyncio.run(service._credential_if_held(one)) is None
    reason = "connector_oauth_refresh_lock_timeout"
    with pytest.raises(RemoteMCPConnectorConflict):
        asyncio.run(service._credential_if_held(one))
