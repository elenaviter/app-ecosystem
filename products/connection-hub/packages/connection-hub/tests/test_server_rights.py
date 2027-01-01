"""The rights of a server come from the server: no line for a single right in the settings, and none reaches further."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from connection_hub.delegated_credentials.cards.identity import stable_resident_access_id
from connection_hub.delegated_credentials.issuer_gate import IssuerRegistry
from connection_hub.delegated_credentials.project_control_card_access import ProjectControlCardAccess, ProjectControlCardDecision
from connection_hub.mcp_tool_access import tool_access_meta
from test_project_control_card_access import PROJECT, Port
from test_resident_profile_cards import _Harness

LAMPS, BOOKS = "https://app.example/mcp/lamps", "https://app.example/mcp/books"
ROLE = "kdcube:role:registered"
OWNER = {"user_id": "user-1", "roles": [ROLE], "permissions": []}
STRANGER = {"user_id": "user-1", "roles": ["kdcube:role:other"], "permissions": []}


def says(name, *grants):
    return {"name": name, "title": name.replace("_", " ").capitalize(), "_meta": tool_access_meta(
        service_id="lamps", service_label="Lamps", grants=list(grants), accounts=[{"provider_id": "lamps", "claims": ["lamps:use"]}])}


SAYS = [says("lamps_list", "lamps:read"), says("lamps_scrap", "lamps:delete")]


class Issuer:
    issuer_kind, adapter_id = "project", "independent-fixture-issuer"

    async def prepare_context(self, request, **kwargs):
        return "fixture-exact-request-context"

    async def decide(self, request):
        return True, "fixture", "fixture-policy-v1", datetime.now(timezone.utc) + timedelta(seconds=30)

    async def finalize_context(self, request, *, outcome):
        return True


class Hub:
    """A real service for Cards beside a server that answers ``self.says``."""

    def __init__(self, tmp_path, *, entry=None, more=(), declared=("lamps:read", "books:read")):
        marked = {"resource": LAMPS, "tools_from_server": True, "project_decides": True, "delegable_roles": [ROLE], **(entry or {})}
        self.says = SAYS
        self.harness = _Harness(tmp_path, connections={"delegated_credentials": {"oauth": {
            "enabled": True, "capabilities": [{"grant": one, "delegable_roles": [ROLE]} for one in declared],
            "resources": [marked, {"resource": BOOKS, "tools": {"books_list": {"grants": ["books:read"]}}}, *more]}}})
        self.service = self.harness.service
        cards = self.service._cards()

        async def persist_guarded(authority, handles, *, subject_hash, expected_revision, before_commit):
            await before_commit()
            await cards.persist(authority, handles, subject_hash=subject_hash, expected_revision=expected_revision)

        async def ask(_resource):
            if self.says is None:
                raise RuntimeError("away")
            return self.says

        cards.persist_guarded = persist_guarded
        self.service._server_tools_provider = ask
        self.service._issuers = IssuerRegistry()
        self.service._issuers.register(Issuer())
        made = asyncio.run(self.service.control_card_create(OWNER, issuer_ref=PROJECT, issuer_kind="project", issuer_label="One"))
        self.control = made["control_card"]["access_id"]

    def save(self, grants, operations, *, user=OWNER):
        """The project's own Card, saved through the project by its owner."""
        access = ProjectControlCardAccess(self.service, Port({action: ProjectControlCardDecision(
            allowed=True, via="owner", grantor_subject=OWNER["user_id"], control_id=self.control, project_ref=PROJECT, action=action,
            evidence={"role": "owner"}) for action in ("read", "write")}))
        return asyncio.run(access.update(user, control_id=self.control, project_ref=PROJECT, request_id="req",
                                         resource_grants=grants, resource_operations=operations))

    def lend(self, grants, operations, *, user=OWNER, **more):
        """A Card of the person's own."""
        return asyncio.run(self.service.create_access(user, label="Loan", client_id="loan-1", merge_existing=False, ttl_seconds=60, **more,
                                                      operations=[name for names in operations.values() for name in names],
                                                      resource_grants=grants, resource_operations=operations))

    def offered(self, resource, *, user=OWNER):
        found = {one["resource"]: one for one in asyncio.run(self.service.resource_options(user))}
        return [one["name"] for one in found.get(resource, {}).get("operations", ())]


ALL = ({LAMPS: ["lamps:read", "lamps:delete"]}, {LAMPS: ["lamps_list", "lamps_scrap"]})


def test_an_owner_allows_a_right_that_stands_nowhere_in_the_settings(tmp_path):
    hub = Hub(tmp_path)
    assert hub.offered(LAMPS) == ["lamps_list", "lamps_scrap"]
    assert hub.save(*ALL)["ok"] is True and hub.lend(*ALL)["ok"] is True
    hub.says = [*SAYS, says("lamps_paint", "lamps:paint")]   # a right it brings tomorrow
    assert hub.save({LAMPS: ["lamps:paint"]}, {LAMPS: ["lamps_paint"]})["ok"] is True


@pytest.mark.parametrize("way", ["save", "lend"])
def test_without_the_entrys_word_or_without_the_role_it_stays_refused(tmp_path, way):
    for hub, user in ((Hub(tmp_path / "a", entry={"delegable_roles": []}), OWNER), (Hub(tmp_path / "b"), STRANGER)):
        refused = getattr(hub, way)(*ALL, user=user)
        assert refused["ok"] is not True and refused["error"] == "delegated_access_grants_not_delegable" and "lamps:delete" in refused["grants"]


@pytest.mark.parametrize("way", ["save", "lend"])
def test_it_counts_for_that_servers_tools_and_for_nothing_else(tmp_path, way):
    bare = {"resource": "https://app.example/bare"}   # names no right of its own
    hub = Hub(tmp_path / "a", more=[bare])
    for other in (BOOKS, bare["resource"]):
        answer = getattr(hub, way)({LAMPS: ["lamps:read"], other: ["lamps:delete"]}, {LAMPS: ["lamps_list"]})
        if way == "lend":
            assert answer["error"] == "delegated_access_grants_not_allowed_for_resources", other
        else:   # a save drops what the settings don't have there
            held = _held(hub)[0]
            assert held[LAMPS] == {"lamps:read"} and not held.get(other), other
    # A name that a written entry uses already is that entry's: a server can't make it givable.
    shed = {"resource": "https://app.example/shed", "tools": {"burn": {"grants": ["lamps:delete"]}}}
    hub = Hub(tmp_path / "b", more=[shed])
    assert hub.offered(LAMPS) == ["lamps_list"] and hub.offered(shed["resource"]) == []
    assert getattr(hub, way)(*ALL)["error"] == "delegated_access_grants_not_delegable"


@pytest.mark.parametrize("right", ["kdcube:role:super-admin", "Kdcube.management.deployment.inspect", "*", "lamps:*"])
def test_a_server_never_gives_a_role_of_the_platform_or_a_pattern(tmp_path, right):
    hub = Hub(tmp_path)
    hub.says = [*SAYS, says("lamps_grab", right)]
    assert hub.offered(LAMPS) == ["lamps_list", "lamps_scrap"]
    assert hub.save({LAMPS: [right]}, {LAMPS: ["lamps_grab"]})["error"] == "delegated_access_grants_not_delegable"


def test_a_declared_right_keeps_its_own_rule(tmp_path):
    """Beside it stands what a person reads of a right that only the server says: its tools, in the server's own words."""
    config = asyncio.run(Hub(tmp_path, declared=("lamps:read",)).service._offer_config(owner_subject="user-1"))
    assert [(one.grant, one.label, one.from_server) for one in config.capabilities] == [
        ("lamps:read", "lamps:read", False), ("lamps:delete", "Lamps scrap", True)]


@pytest.mark.parametrize("way", ["save", "lend"])
def test_while_the_server_is_away_nothing_is_decided(tmp_path, way):
    """"Not yours to give" would end a person's loan; a server that is away for a moment says nothing about anybody's rights."""
    hub = Hub(tmp_path)
    hub.says = None
    answer = getattr(hub, way)(*ALL)
    assert (answer["error"], answer["retryable"]) == ("delegated_access_server_unavailable", True)
    if way == "lend":
        mixed = hub.lend({LAMPS: ["lamps:delete"], BOOKS: ["books:burn"]}, {LAMPS: ["lamps_scrap"]})
        assert mixed["error"] == "delegated_access_grants_not_delegable", "another right that is refused in any case is said"
    hub.says = SAYS
    assert getattr(hub, way)(*ALL)["ok"] is True


def test_what_the_project_allowed_stays_when_the_server_is_away(tmp_path):
    hub = Hub(tmp_path)
    assert hub.save(*ALL)["ok"] is True
    hub.says = None
    grants, operations = ALL
    after = hub.save({**grants, BOOKS: ["books:read"]}, {**operations, BOOKS: ["books_list"]})
    assert after["ok"] is True, after
    assert {name: set(rights) for name, rights in after["access"]["resource_grants"].items()} == {LAMPS: set(grants[LAMPS]), BOOKS: {"books:read"}}
    assert set(after["access"]["resource_operations"][LAMPS]) == set(operations[LAMPS])
    fresh = Hub(tmp_path / "fresh")   # nothing of it was allowed before: that isn't let in while it is away
    fresh.says = None
    assert fresh.save({LAMPS: ["lamps:delete"]}, {LAMPS: ["lamps_scrap"]})["error"] == "delegated_access_server_unavailable"


def _held(hub):
    view = asyncio.run(hub.service.control_card_get(OWNER, control_id=hub.control))["access"]
    return {name: set(rights) for name, rights in view["resource_grants"].items()}, {
        name: set(tools) for name, tools in view["resource_operations"].items()}


def test_a_card_saved_before_neither_loses_nor_gains_a_tool(tmp_path):
    """Saved while every right stood in the settings; read and saved again once they come from the server."""
    before = Hub(tmp_path, declared=("lamps:read", "lamps:delete", "books:read"), entry={"delegable_roles": []})
    before.says = [*SAYS, says("lamps_paint", "lamps:paint")]
    assert before.save(*ALL)["ok"] is True
    after = Hub(tmp_path / "after")
    after.says = before.says
    after.harness.persistence.cards = before.harness.persistence.cards
    after.control = before.control
    was = ({LAMPS: {"lamps:read", "lamps:delete"}}, {LAMPS: {"lamps_list", "lamps_scrap"}})
    assert _held(after) == was
    grants, operations = ALL
    assert after.save({**grants, BOOKS: ["books:read"]}, {**operations, BOOKS: ["books_list"]})["ok"] is True
    assert _held(after) == ({**was[0], BOOKS: {"books:read"}}, {**was[1], BOOKS: {"books_list"}})


def test_a_right_of_the_same_name_opens_no_other_resource(tmp_path):
    """The project's own mail tools ask for ``mail:read`` too. A yes at the server is none for them."""
    ours = {"resource": "https://app.example/our-mail", "tools": {"our_read": {"grants": ["mail:read"]}}}
    hub = Hub(tmp_path, more=[ours], declared=("mail:read",))
    hub.says = [says("server_read", "mail:read"), *SAYS]
    assert hub.save({LAMPS: ["mail:read", "lamps:delete"]}, {LAMPS: ["server_read", "lamps_scrap"]})["ok"] is True
    grants, operations = _held(hub)
    assert not grants.get(ours["resource"]) and not operations.get(ours["resource"])


def test_a_loans_card_takes_the_new_access_of_a_tool_only_with_a_new_yes(tmp_path):
    """Its server compares what this Card accepted. A renewal alone accepts nothing, and a new yes to one tool none of another."""
    def accepted():
        record, _ = asyncio.run(hub.service._load_record_any_state(
            stable_resident_access_id(OWNER["user_id"], "loan-1"), grantor_subject=OWNER["user_id"]))
        return dict(record.resource_acceptance[LAMPS].operations)
    hub = Hub(tmp_path)
    assert hub.lend(*ALL)["ok"] is True
    first = accepted()
    hub.says = [says("lamps_list", "lamps:read", "lamps:delete"), says("lamps_scrap", "lamps:delete", "lamps:read")]
    assert hub.lend(*ALL)["ok"] is True and accepted() == first, "its access ran out and was renewed"
    assert hub.lend(*ALL, _accepted_operations={LAMPS: ["lamps_scrap"]})["ok"] is True
    second = accepted()
    assert second["lamps_list"] == first["lamps_list"] and second["lamps_scrap"] != first["lamps_scrap"]
    fresh = Hub(tmp_path / "fresh")
    fresh.says = hub.says
    hub = fresh
    assert hub.lend(*ALL)["ok"] is True and accepted()["lamps_scrap"] == second["lamps_scrap"]
