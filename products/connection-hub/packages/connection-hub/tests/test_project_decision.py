# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A catalog row marked ``project_decides`` needs the project's own yes, whatever its rule for joining Cards says."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.catalog import check_view
from connection_hub.delegated_credentials.catalog.authorization import ActiveCatalogCapabilities
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.controls.attribution import ResolvedCardComposition
from connection_hub.delegated_credentials.oauth.surface_policy import (
    ManagedMcpAuthPolicy,
    ManagedRestAuthPolicy,
    SurfacePolicyDecision,
    authorize_mcp_capabilities,
    authorize_rest_capabilities,
    managed_mcp_auth_policy,
)

ROW = "*/apps/*/public/mcp/office*"
ADDRESS = "https://here.example/apps/office@1/public/mcp/office"
OTHER = "*/apps/*/public/mcp/library*"
WIDE = "*/public/mcp/*"
PAPER = {"paper": ["read"]}


def connections(mark=True, **more):
    return {"delegated_credentials": {"oauth": {"resources": [
        {"resource": WIDE, "grants": ["paper:read", "paper:write"], "tools": {
            "read": {"grants": ["paper:read"]}, "write": {"grants": ["paper:write"]}}},
        {"resource": ROW, "project_decides": mark, "tools": {
            "read": {"grants": ["paper:read"], "accounts": PAPER}, "write": {"grants": ["paper:write"], "accounts": PAPER}}, **more},
        {"resource": OTHER, "tools": {"read": {"grants": ["paper:read"]}}},
    ]}}}


def whole(mark=True, **more):
    return ActiveCatalogCapabilities(CatalogDocument.build(connections(mark, **more)))


def as_checked(mark=True, address=ADDRESS, **more):
    """The same catalog in the form an access check reads: an index, and only the rows it needs."""
    fields = check_view.check_view_fields(CatalogDocument.build(connections(mark, **more)), redis_run_id="run")
    index = check_view.parse_index(fields[check_view.INDEX_FIELD], current_run_id="run")
    rows = {n: check_view.parse_row(index, n, fields[check_view.row_field(n)]) for n in index.positions_for([address])}
    return ActiveCatalogCapabilities(check_view.CheckCatalog(index, rows))


def card(line=ROW, tools=("read",), rights=("paper:read",), kind="application", above=None):
    return SimpleNamespace(issuer_kind=kind, control_card=above, resource_operations={line: tuple(tools)},
                           resource_grants={line: tuple(rights)})


def under(project, person=None):
    """A caller under a project, directly or with the person's Card in that project between them."""
    first = person or project
    return ResolvedCardComposition(caller_card=SimpleNamespace(control_card=first), effective_card=card(),
                                   control_card=first, project_control=project)


def call(composition, *tools, catalog=None, address=ADDRESS, line=ROW, policy=None):
    # What the joined Cards allow is everything: only the project's own word may refuse here.
    boundary = SurfacePolicyDecision(allowed=True, matched_resource=line, granted_operations=frozenset({"read", "write"}),
                                     stored_grants=frozenset({"paper:read", "paper:write"}))
    return authorize_mcp_capabilities(
        boundary=boundary, policy=policy or ManagedMcpAuthPolicy(selected_tool_grants=True), catalog=catalog or whole(), grant_record={},
        request_resource=address, user_roles=(), user_permissions=(), card_composition=composition,
        tool_calls=[(n, tool) for n, tool in enumerate(tools or ("read",))])


def refused(decision, reason="project_does_not_allow"):
    return not decision.allowed and decision.denial.reason == reason


@pytest.mark.parametrize("catalog", [whole(), as_checked()], ids=["whole", "as_checked"])
def test_the_projects_own_card_decides(catalog):
    assert call(under(card()), catalog=catalog).allowed
    for project in (card(tools=()), card(tools=("write",)), card(rights=()), card(rights=("paper:write",)),
                    card(line=WIDE), card(line="*"), card(line=ROW + "x"), card(tools=("*",)), card(rights=("*",))):
        assert refused(call(under(project), catalog=catalog))


def test_a_person_between_agent_and_project_changes_nothing():
    person = card(kind="project_person", above=SimpleNamespace(issuer_kind="application"))
    assert call(under(card(), person)).allowed
    assert refused(call(under(card(tools=()), person)))


def test_a_project_whose_card_is_missing_refuses():
    lost = under(None, card())
    assert refused(call(lost))
    assert refused(call(under(None, card(kind="project_person", above=SimpleNamespace(issuer_kind="application")))))


def test_without_a_project_the_callers_card_is_enough():
    assert call(ResolvedCardComposition(caller_card=SimpleNamespace(control_card=None), effective_card=card())).allowed


@pytest.mark.parametrize("line", [ROW, WIDE, "*"])
def test_the_called_address_decides_and_not_the_line_on_the_card(line):
    assert refused(call(under(card(tools=())), line=line))


def test_one_refused_tool_refuses_the_whole_message():
    decision = call(under(card()), "read", "write")
    assert refused(decision) and decision.denial.rpc_id == 1


def test_an_unmarked_row_stays_as_it_was():
    assert call(under(card(tools=())), catalog=whole(False)).allowed
    library = "https://here.example/apps/library@1/public/mcp/library"
    assert call(under(card(tools=())), address=library, line=OTHER).allowed


@pytest.mark.parametrize("mark", [True, "yes", "false", 1, {}])
def test_a_mistyped_mark_closes(mark):
    assert refused(call(under(card(tools=())), catalog=whole(mark)))


def test_a_marked_row_with_a_named_service_refuses():
    services = {"named_services": {"namespaces": {"notes": {"tools": {"get": {"grants": ["notes:read"]}}}}}}
    assert refused(call(under(card()), catalog=whole(**services)))


@pytest.mark.parametrize("form", [whole, as_checked])
def test_a_marked_row_with_an_empty_list_of_named_services_is_an_ordinary_one(form):
    """So the published catalog writes a row that has none."""
    catalog = form(named_services={"namespaces": {}})
    assert call(under(card()), catalog=catalog).allowed
    assert refused(call(under(card(tools=())), catalog=catalog))


@pytest.mark.parametrize("services", [{"namespaces": {"notes": {}}}, {"namespaces": {}, "other": True}])
def test_anything_in_the_named_services_still_refuses(services):
    assert refused(call(under(card()), catalog=whole(named_services=services)))


def test_the_same_word_holds_for_an_operation_of_an_application():
    def ask(project):
        return authorize_rest_capabilities(
            boundary=SurfacePolicyDecision(allowed=True, matched_resource=ROW, granted_operations=frozenset({"read"}),
                                           stored_grants=frozenset({"paper:read"})),
            policy=ManagedRestAuthPolicy(selected_operation_grants=True), catalog=whole(), grant_record={},
            request_resource=ADDRESS, operation="read", user_roles=(), user_permissions=(),
            card_composition=under(project))
    assert ask(card()).allowed
    assert refused(ask(card(tools=())))


def test_a_check_form_from_before_the_mark_is_not_used():
    fields = check_view.check_view_fields(CatalogDocument.build(connections()), redis_run_id="run")
    old = check_view.decode_cache_value(fields[check_view.INDEX_FIELD])
    for row in old["rows"]:
        del row["project_decides"]
    with pytest.raises(check_view.CheckViewUnusable):
        check_view.parse_index(check_view.encode_cache_value(old), current_run_id="run")


@pytest.mark.parametrize("stored", [False, True])
async def test_the_project_is_found_behind_the_persons_card_in_it(monkeypatch, stored):
    """The whole way: a Card of a person, their Card in the project, the project's Card, read as an access check does."""
    import test_live_grant_chain_snapshot as chain
    from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache
    from connection_hub.delegated_credentials.live_grant import resolve_live_grant_composition
    from test_project_mcp_family import person_chain

    my, person, project, board = person_chain()
    # A client's Card of that person stands in the same place as their own Card, and it holds an access.
    my = dataclasses.replace(my, source="oauth", client_id="client", delegate_subject="integration:client:person",
                             expires_at=2000000000)
    world = await chain._World(chain._Emulated()).start()
    await world.put(my, person, project)

    async def read():
        return await resolve_live_grant_composition(world.redis, tenant=world.tenant, project="p", access_id=my.access_id,
                                                    card_store=chain._Store() if stored else None)

    async def one_after_the_other(*_args, **_kwargs):
        raise RuntimeError("no script")

    for _ in range(2):   # read together, then step by step
        found = await read()
        assert found.control_card.access_id == person.access_id
        assert found.project_control.access_id == project.access_id
        assert refused(call(found))   # the project's Card names only its own board
        monkeypatch.setattr(DelegatedCardRuntimeCache, "read_chain_in_current_run", one_after_the_other)


@pytest.mark.parametrize("form", [whole, as_checked])
@pytest.mark.parametrize("tool", [
    {"grants": ["paper:read"], "accounts": PAPER, "stricter_way": True},
    {"grants": ["paper:read"], "accounts": PAPER, "stricter_way": "flase"},
    {"accounts": PAPER},
    {"grants": ["*"], "accounts": PAPER},
    {"grants": ["paper:read"], "accounts": {"paper": ["*"]}},
    {"grants": ["paper:read"], "accounts": {"paper": []}},
    {"grants": ["paper:read"], "accounts": {}},
    {"grants": ["paper:read"]},
])
def test_a_tool_no_project_can_allow_stays_closed_although_the_projects_card_names_it(form, tool):
    named = card(rights=("paper:read", "*"))
    assert refused(call(under(named), catalog=form(tools={"read": tool})))
    fine = {**tool, "grants": ["paper:read"], "accounts": PAPER, "stricter_way": False}
    assert call(under(named), catalog=form(tools={"read": fine})).allowed


def test_a_sign_in_without_a_card_opens_nothing_marked_and_everything_else_as_before():
    assert refused(call(None))
    assert call(None, catalog=whole(False)).allowed
    assert call(None, address="https://here.example/apps/library@1/public/mcp/library", line=OTHER).allowed


SENDING = [{"sends": True, "recipients": ["to"]}, {"sends": True}, {"recipients": ["to", "cc"]}, {"not_given": ["as_file"]},
           {"sends": "flase"}, {"sends": {}}, {"recipients": []}, {"recipients": "to"}, {"sends": "false"}]


@pytest.mark.parametrize("form", [whole, as_checked])
@pytest.mark.parametrize("marks", SENDING)
def test_what_only_the_projects_own_door_can_check_is_refused_here(form, marks):
    """To whom a message goes, and how many: this address knows neither, so under a project it carries none."""
    catalog = form(tools={"read": {"grants": ["paper:read"], "accounts": PAPER, **marks},
                          "write": {"grants": ["paper:read"], "accounts": PAPER}})
    both = card(tools=("read", "write"))
    person = card(kind="project_person", above=SimpleNamespace(issuer_kind="application"))
    for composition in (under(both), under(both, person)):
        decision = call(composition, "write", "read", catalog=catalog)
        assert refused(decision, "project_door_only") and decision.denial.rpc_id == 1
        assert "project's own services" in decision.denial.payload["error"]["message"]
        assert call(composition, "write", catalog=catalog).allowed
    assert refused(call(under(card(tools=("write",))), "read", catalog=catalog)), "not allowed at all comes first"


@pytest.mark.parametrize("form", [whole, as_checked])
def test_a_mark_that_plainly_says_no_changes_nothing(form):
    tool = {"grants": ["paper:read"], "accounts": PAPER, "sends": False, "recipients": None}
    assert call(under(card()), catalog=form(tools={"read": tool})).allowed


@pytest.mark.parametrize("form", [whole, as_checked])
def test_without_a_project_a_sending_tool_stays_as_it_was(form):
    alone = ResolvedCardComposition(caller_card=SimpleNamespace(control_card=None), effective_card=card())
    assert call(alone, catalog=form(tools={"read": {"grants": ["paper:read"], "accounts": PAPER, **SENDING[0]}})).allowed


def test_outside_a_row_that_projects_decide_the_mark_says_nothing():
    assert call(under(card()), catalog=whole(False, tools={"read": {"grants": ["paper:read"], "accounts": PAPER, **SENDING[0]}})).allowed


def test_the_same_refusal_for_an_operation_of_an_application():
    decision = authorize_rest_capabilities(
        boundary=SurfacePolicyDecision(allowed=True, matched_resource=ROW, granted_operations=frozenset({"read"}),
                                       stored_grants=frozenset({"paper:read"})),
        policy=ManagedRestAuthPolicy(selected_operation_grants=True), grant_record={}, request_resource=ADDRESS, operation="read",
        catalog=whole(tools={"read": {"grants": ["paper:read"], "accounts": PAPER, **SENDING[0]}}),
        user_roles=(), user_permissions=(), card_composition=under(card()))
    assert refused(decision, "project_door_only")


def test_a_check_form_that_cannot_say_it_is_not_used():
    """Written by an earlier version, it would read as "no mark": then the whole catalog answers."""
    fields = check_view.check_view_fields(CatalogDocument.build(connections()), redis_run_id="run")
    old = {**check_view.decode_cache_value(fields[check_view.INDEX_FIELD]), "schema": "connection_hub.delegated_catalog_check.v1"}
    with pytest.raises(check_view.CheckViewUnusable):
        check_view.parse_index(check_view.encode_cache_value(old), current_run_id="run")


async def test_the_card_a_projects_door_calls_with_stands_under_no_project_and_sends(tmp_path):
    """Made the way such a door makes it (``create_access`` for one record, no project named), and read back from the store."""
    from connection_hub.delegated_credentials.project_decision import under_project
    from test_resident_profile_cards import MEMORIES, USER, _Harness

    harness = _Harness(tmp_path)
    made = await harness.service.create_access(
        USER, label="Loan", client_id="connection-hub-loan:one", merge_existing=False, ttl_seconds=3600,
        resource_grants={MEMORIES: ["memories:write"]}, resource_operations={MEMORIES: ["write"]}, account_scope={})
    assert made["ok"], made
    [(kept, _handles)] = harness.persistence.cards.values()
    assert kept.client_id == "connection-hub-loan:one" and kept.control_card is None
    alone = ResolvedCardComposition(caller_card=kept, effective_card=kept)
    assert not under_project(alone)
    assert call(alone, catalog=whole(tools={"read": {"grants": ["paper:read"], "accounts": PAPER, **SENDING[0]}})).allowed


SAID = {"grants": ["paper:read"], "accounts": [{"provider_id": "paper", "claims": ["read"]}], "stricter_way": False}


def door(**tools):
    """The endpoint's own declaration, as an application hands it over."""
    return managed_mcp_auth_policy({"mode": "managed", "authority_id": "delegated_client", "selected_tool_grants": True,
                                    "tools": tools})


@pytest.mark.parametrize("form", [whole, as_checked])
def test_a_row_that_leaves_its_tools_to_the_server_asks_the_project_too(form):
    """The row lists no tool: what a tool needs comes from the endpoint's declaration, the yes from the project's Card."""
    catalog, policy = form(tools_from_server=True), door(read=SAID)
    assert call(under(card()), catalog=catalog, policy=policy).allowed
    for project in (card(tools=()), card(tools=("write",)), card(rights=()), card(line=WIDE), card(line="*"), None):
        assert refused(call(under(project, card() if project is None else None), catalog=catalog, policy=policy))
    assert call(ResolvedCardComposition(caller_card=SimpleNamespace(control_card=None), effective_card=card()),
                catalog=catalog, policy=policy).allowed   # without a project nothing more is asked
    both = card(tools=("read", "write"), rights=("paper:read", "paper:write"))
    assert refused(call(under(both), "write", catalog=catalog, policy=policy))   # not declared
    assert refused(call(under(both), catalog=catalog))                            # an endpoint that declares nothing


@pytest.mark.parametrize("said", [
    {**SAID, "stricter_way": True},
    {**SAID, "grants": []},
    {**SAID, "accounts": []},
    {"grants": ["paper:read"]},
    {**SAID, "accounts": [{"any_of": [{"provider_id": "paper", "claims": ["read"]}, {"provider_id": "paper", "claims": ["list"]}]}]},
    {**SAID, "accounts": [{"any_of": [{"provider_id": "paper", "claims": ["read"]}]}, {"provider_id": "pen", "claims": ["read"]}]},
    {**SAID, "accounts": [{"any_of": []}]},
    {**SAID, "accounts": [{"provider_id": "paper", "claims": ["read"], "only_on": "monday"}]},
    {**SAID, "accounts": [{"provider_id": "paper", "claims": ["read"]}, {"provider_id": "pen", "claims": ["read"]}]},
    {**SAID, "accounts": [{"provider_id": "paper", "claims": ["read"]}, {"provider_id": "pen", "claims": []}]},
    {**SAID, "accounts": [{"provider_id": "paper", "claims": ["*"]}]},
    {**SAID, "accounts": [{"provider_id": "", "claims": ["read"]}]},
])
def test_what_a_server_says_opens_for_a_project_only_when_a_project_can_say_it(said):
    assert refused(call(under(card()), catalog=whole(tools_from_server=True), policy=door(read=said)))


def test_the_list_of_a_server_and_its_door_read_a_tool_the_same_way():
    from connection_hub.delegated_credentials.catalog.server_tools import row_with_server_tools
    from connection_hub.mcp_tool_access import tool_access_meta

    accounts = [{"provider_id": "paper", "claims": ["read"]}, {"provider_id": "paper", "claims": ["list"]}]
    row = whole(tools_from_server=True).decided_by_project(ADDRESS)[0]
    listed = row_with_server_tools(row, [{"name": "read", "_meta": tool_access_meta(
        service_id="paper", service_label="Paper", grants=["paper:read"], accounts=accounts)}])
    needs = door(read={**SAID, "accounts": accounts}).tool_policies["read"].project_needs
    assert listed.tools[0].project_needs == needs == (("paper:read",), {"paper": ("list", "read")})


@pytest.mark.parametrize("accounts, needs", [
    ([{"any_of": [{"provider_id": "paper", "claims": ["read"]}, {"provider_id": "pen", "claims": ["look"]}]}],
     {"paper": ("read",), "pen": ("look",)}),
    ([{"provider_id": "paper", "claims": ["read"], "connector_app_id": "one"}], {"paper": ("read",)}),
])
def test_a_choice_between_accounts_and_an_account_of_one_app_can_be_allowed(accounts, needs):
    policy = door(read={**SAID, "accounts": accounts})
    assert policy.tool_policies["read"].project_needs == (("paper:read",), needs)
    assert call(under(card()), catalog=whole(tools_from_server=True), policy=policy).allowed


@pytest.mark.parametrize("stricter_way", [False, True])
def test_a_tool_that_sends_opens_for_no_card_of_a_project_at_the_servers_own_door(stricter_way):
    """With both marks or with the newer one alone: neither the list offers it to the project's page, nor does a call pass."""
    from connection_hub.delegated_credentials.catalog.server_tools import row_with_server_tools
    from connection_hub.mcp_tool_access import tool_access_meta

    sends = {**SAID, "sends": True, "recipients": ["to"], "stricter_way": stricter_way}
    everything = card(tools=("read", "write"), rights=("paper:read", "paper:write"))
    person = card(kind="project_person", above=SimpleNamespace(issuer_kind="application"))
    for said in (sends, {**sends, "accounts": None}):
        for composition in (under(everything), under(everything, person)):
            assert refused(call(composition, catalog=whole(tools_from_server=True), policy=door(read=said)), "project_door_only")
    row = whole(tools_from_server=True).decided_by_project(ADDRESS)[0]
    [listed] = row_with_server_tools(row, [{"name": "read", "_meta": tool_access_meta(
        service_id="paper", service_label="Paper", grants=["paper:read"], accounts=SAID["accounts"], sends=True,
        recipients=["to"], stricter_way=stricter_way)}]).tools
    assert listed.project_door_only and (listed.project_needs is None) is stricter_way


@pytest.mark.parametrize("more", [{"sends": True, "recipients": ["to"]}, {"not_given": ["as_file"]}, {"publishes": True}, {"others_text": True}, {"shown_files": ["paper"]}, {"accounts": None}])
def test_a_servers_own_word_can_leave_a_tool_to_the_projects_door(more):
    catalog, policy = whole(tools_from_server=True), door(read={**SAID, **more})
    assert refused(call(under(card()), catalog=catalog, policy=policy), "project_door_only")
    assert refused(call(under(card(tools=())), catalog=catalog, policy=policy)), "not allowed at all comes first"


def test_a_tool_for_this_app_alone_opens_for_the_card_of_a_loan_and_for_no_other():
    """Not for a project's agent, nor for one outside every project, whatever its Card names."""
    from connection_hub.delegated_credentials.catalog.server_tools import row_with_server_tools
    from connection_hub.mcp_tool_access import tool_access_meta

    catalog, policy = whole(tools_from_server=True), door(read={**SAID, "for_host": True})
    assert policy.tool_policies["read"].project_needs is None
    assert refused(call(under(card()), catalog=catalog, policy=policy), "project_door_only")

    def alone(client):
        return ResolvedCardComposition(caller_card=SimpleNamespace(control_card=None, client_id=client), effective_card=card())
    for client in ("client-1", "", "x-connection-hub-loan:1"):
        assert refused(call(alone(client), catalog=catalog, policy=policy), "project_door_only")
    assert call(alone("connection-hub-loan:loan-1"), catalog=catalog, policy=policy).allowed
    row = catalog.decided_by_project(ADDRESS)[0]
    [listed] = row_with_server_tools(row, [{"name": "read", "_meta": tool_access_meta(
        service_id="paper", service_label="Paper", grants=["paper:read"], accounts=SAID["accounts"], for_host=True)}]).tools
    assert listed.for_host and listed.project_needs is None and listed.project_door_only


@pytest.mark.parametrize("word", ["publishes", "others_text"])
def test_a_yes_from_before_a_server_said_what_only_makes_a_host_stricter_stays_good(word):
    """It gives the tool nothing. Any other word of the server asks again, as before."""
    from connection_hub.delegated_credentials.catalog.server_tools import read_server_tool
    from connection_hub.mcp_tool_access import tool_access_meta

    def accepted(**marks):
        return read_server_tool({"name": "post", "_meta": tool_access_meta(
            service_id="wall", service_label="Wall", grants=["wall:post"], accounts=[{"provider_id": "wall", "claims": ["wall:write"]}], **marks)})[2]
    from connection_hub.delegated_credentials.catalog.descriptors import same_server_access as same
    for other in ({}, {"not_given": ["as_page"]}):
        before, now = accepted(**other), accepted(**other, **{word: True})
        assert same(before, now) and same(now, now) and same(before, now[:32]), "the word may come"
        assert not same(now, before) and not same(now, before[:32]), "it may not go: that yes was given under the lock"
    assert not same(accepted(), accepted(not_given=["as_page"], **{word: True})), "nothing else comes along with it"
    assert not same("", accepted(**{word: True})) and not same(accepted()[:32], accepted(**{word: True}))
    both = accepted(publishes=True, others_text=True)
    assert same(accepted(), both) and not same(both, accepted(**{word: True})), "both may come at once, none may go"


ASKED = {"sends": True, "recipients": ["to"], "asked_only": True}
DOOR = "connection-hub-loan:one"


def alone(client_id="mine", **more):
    return ResolvedCardComposition(caller_card=SimpleNamespace(control_card=None, client_id=client_id, **more), effective_card=card())


@pytest.mark.parametrize("form", [whole, as_checked])
@pytest.mark.parametrize("mark", [True, "true", "flase", {}, 1])
def test_a_tool_that_works_only_where_its_owner_is_asked_is_refused_without_a_project_too(form, mark):
    """An agent somebody connected directly is asked by nobody: here it is refused, whatever its Card allows."""
    catalog = form(tools={"read": {"grants": ["paper:read"], "accounts": PAPER, **ASKED, "asked_only": mark},
                          "write": {"grants": ["paper:read"], "accounts": PAPER, **SENDING[0]}})
    for who in ("mine", "kdcube-agent:mine", "", None, "connection-hub-loan:", "x-connection-hub-loan:one"):
        decision = call(alone(who), "write", "read", catalog=catalog)
        assert refused(decision, "asked_only") and decision.denial.rpc_id == 1, who
        assert decision.denial.payload["error"]["message"] == "This works only inside a project, where the account's owner approves it each time."
        assert call(alone(who), "write", catalog=catalog).allowed, "one without the mark stays as it was"
    assert call(alone(DOOR), "read", catalog=catalog).allowed, "the door has asked"
    assert refused(call(None, "read", catalog=catalog), "asked_only")


@pytest.mark.parametrize("form", [whole, as_checked])
def test_under_a_project_it_is_refused_as_before_also_to_who_calls_himself_the_door(form):
    catalog = form(tools={"read": {"grants": ["paper:read"], "accounts": PAPER, **ASKED}})
    below = under(card())
    below.caller_card.client_id = DOOR
    assert refused(call(below, catalog=catalog), "project_door_only")
    assert refused(call(under(card()), catalog=catalog), "asked_only")
    beside = ResolvedCardComposition(caller_card=SimpleNamespace(control_card=SimpleNamespace(client_id=DOOR, issuer_kind="person"), client_id="mine"),
                                     effective_card=SimpleNamespace(client_id=DOOR), control_card=SimpleNamespace(client_id=DOOR, issuer_kind="person"))
    assert refused(call(beside, catalog=catalog), "asked_only"), "only the caller's own Card counts"


@pytest.mark.parametrize("form", [whole, as_checked])
def test_what_the_server_itself_says_closes_it_also_where_no_project_decides(form):
    said = {**SAID, "service": {"id": "wall", "label": "Wall"}, "publishes": True, "read_only": False}
    marked, plain = door(read={**said, "asked_only": True}), door(read=said)
    for catalog in (form(tools_from_server=True), form(False)):
        assert refused(call(alone(), catalog=catalog, policy=marked), "asked_only")
        assert call(alone(DOOR), catalog=catalog, policy=marked).allowed and call(alone(), catalog=catalog, policy=plain).allowed
    assert refused(call(None, catalog=whole(False), policy=marked), "asked_only"), "an old sign-in without a Card"


@pytest.mark.parametrize("form", [whole, as_checked])
@pytest.mark.parametrize("decided", [True, False])
@pytest.mark.parametrize("by_server", [True, False])
@pytest.mark.parametrize("mark, reason", [("asked_only", "asked_only"), ("for_host", "project_door_only")])
def test_both_marks_come_first_for_every_caller_and_every_row(form, decided, by_server, mark, reason):
    """Inside a project and outside, whoever decides about the row, and whoever says the mark: the server or a row that lists its tools."""
    tool = {**SAID, "service": {"id": "wall", "label": "Wall"}, "read_only": False, **({"publishes": True} if mark == "asked_only" else {})}
    listed = {"grants": ["paper:read"], "accounts": PAPER}
    catalog = form(decided, **({"tools_from_server": True} if by_server else {"tools": {"read": {**listed, mark: True}}}))
    plain = form(decided, **({"tools_from_server": True} if by_server else {"tools": {"read": listed}}))
    policy = door(read={**tool, mark: True}) if by_server else None
    person = card(kind="project_person", above=SimpleNamespace(issuer_kind="application"))
    for who in (alone(), under(card()), under(card(), person), None):
        assert refused(call(who, catalog=catalog, policy=policy), reason), who
    assert call(alone(DOOR), catalog=catalog, policy=policy).allowed
    assert call(alone(), catalog=plain, policy=door(read=tool) if by_server else None).allowed


def test_a_check_form_that_cannot_say_which_tools_are_the_own_doors_is_not_used():
    fields = check_view.check_view_fields(CatalogDocument.build(connections()), redis_run_id="run")
    old = check_view.decode_cache_value(fields[check_view.INDEX_FIELD])
    old["rows"] = [{name: value for name, value in row.items() if name != "own_door"} for row in old["rows"]]
    with pytest.raises(check_view.CheckViewUnusable):
        check_view.parse_index(check_view.encode_cache_value(old), current_run_id="run")


@pytest.mark.parametrize("marked", [0, 1])
def test_a_mark_counts_in_every_row_that_serves_the_address_also_when_the_short_form_did_not_read_it(marked):
    base = connections(None)
    base["delegated_credentials"]["oauth"]["resources"][marked]["tools"]["read"]["asked_only"] = True
    fields = check_view.check_view_fields(CatalogDocument.build(base), redis_run_id="run")
    index = check_view.parse_index(fields[check_view.INDEX_FIELD], current_run_id="run")
    read = index.positions_for([ADDRESS])
    assert set(read) != {0, 1}, "one of the two rows isn't read whole"
    rows = {n: check_view.parse_row(index, n, fields[check_view.row_field(n)]) for n in read}
    for catalog in (ActiveCatalogCapabilities(CatalogDocument.build(base)), ActiveCatalogCapabilities(check_view.CheckCatalog(index, rows))):
        for who in (alone(), under(card())):
            assert refused(call(who, catalog=catalog), "asked_only")



async def test_the_card_the_door_calls_with_opens_it_and_a_persons_own_does_not(tmp_path):
    """Both made for real and read back from the store."""
    from test_resident_profile_cards import MEMORIES, USER, _Harness

    catalog = whole(tools={"read": {"grants": ["paper:read"], "accounts": PAPER, **ASKED}})
    for client, opens in ((DOOR, True), ("kdcube-agent:mine", False)):
        harness = _Harness(tmp_path / client.split(":")[0])
        made = await harness.service.create_access(
            USER, label="One", client_id=client, merge_existing=False, ttl_seconds=3600,
            resource_grants={MEMORIES: ["memories:write"]}, resource_operations={MEMORIES: ["write"]}, account_scope={})
        assert made["ok"], made
        [(kept, _handles)] = harness.persistence.cards.values()
        assert call(ResolvedCardComposition(caller_card=kept, effective_card=kept), catalog=catalog).allowed is opens, client


def test_beside_the_tick_stands_where_such_a_tool_works():
    """Who connects an agent directly reads it before ticking, on every page that shows the tool's description."""
    from connection_hub.delegated_credentials.catalog.server_tools import row_with_server_tools
    from connection_hub.delegated_credentials.oauth.config import oauth_delegated_config_from_connections

    said = "This works only inside a project, where the account's owner approves it each time."
    tool = {"grants": ["paper:read"], "accounts": PAPER, "description": "Post it.", **ASKED}
    rows = oauth_delegated_config_from_connections(connections(tools={"read": tool, "write": {**tool, "asked_only": False}})).resources
    listed = {one.name: one.description for row in rows if row.resource == ROW for one in row.tools}
    assert listed == {"read": f"{said} Post it.", "write": "Post it."}
    open_row = next(row for row in oauth_delegated_config_from_connections(connections(tools_from_server=True)).resources if row.resource == ROW)
    meta = {**SAID, "service": {"id": "wall", "label": "Wall"}, "publishes": True}
    [asked, plain] = row_with_server_tools(open_row, [
        {"name": "post", "description": "Post it.", "_meta": {"kdcube.tech/access": {**meta, "asked_only": True}}},
        {"name": "say", "description": "Say it.", "_meta": {"kdcube.tech/access": meta}}]).tools
    assert (asked.description, plain.description) == (f"{said} Post it.", "Say it.")


def test_a_tool_for_the_host_alone_on_whatever_mailbox_keeps_the_yes_that_was_given_to_it():
    """The endpoint can't name the mailbox. What it declares still says the access, or no Card's yes would hold there."""
    from connection_hub.delegated_credentials.oauth.surface_policy import managed_mcp_auth_policy

    said = {name: value for name, value in SAID.items() if name not in ("accounts", "read_only")} | {"service": {"id": "paper", "label": "Paper"}}
    tools = {"plain": {**said, "accounts": None, "read_only": True}, "host": {**said, "accounts": None, "read_only": True, "for_host": True},
             "none": {**said, "accounts": [], "read_only": True, "for_host": True}}
    found = managed_mcp_auth_policy({"mode": "managed", "tools": tools}).tool_policies
    assert found["plain"].access_digest and found["host"].access_digest and found["host"].for_host and found["host"].project_needs is None
    assert not found["none"].access_digest, "one that says it needs no account is no such tool"
