# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The servers of this deployment as entries of a person's list. The server and its services are made up."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from connection_hub.delegated_to_kdcube.models import ConnectedAccount
from connection_hub.mcp_tool_access import tool_access_meta
from hub_services import hub_service

servers = hub_service("platform_servers")
pytestmark = [pytest.mark.asyncio, pytest.mark.filterwarnings("ignore:.*is marked with.*asyncio")]

BOX = "*/api/integrations/bundles/*/*/made-up@1-0/public/mcp/toolbox*"
URL = "https://board.example.test/api/integrations/bundles/t/p/made-up@1-0/public/mcp/toolbox"


def tool(group, grants, accounts, **more):
    return {"group": group, "grants": grants, "accounts": accounts, **more}


def settings(tools=None, **more):
    entry = {"resource": BOX, "label": "Toolbox", "project_decides": True,
             "operation_groups": {"paper": {"label": "Paper", "order": 2}, "kites": {"label": "Kites", "order": 1}},
             "tools": tools if tools is not None else {
                 "read": tool("paper", ["paper:read"], {"shop": ["sheet:read"]}),
                 "fold": tool("paper", ["paper:write"], {"shop": ["sheet:read", "sheet:write"]}),
                 "fly": tool("kites", ["kite:fly"], {"sky": ["wind:use"]}),
                 "post": tool("letters", ["letters:send"], {"shop": ["mail:send"]}, stricter_way=True),
                 "accounts": {"group": "paper", "grants": ["paper:read"]}}}
    return {"delegated_credentials": {"oauth": {"resources": [{**entry, **more}, {"resource": "other", "tools": {}}]}}}


def account(name, provider="shop", claims=("sheet:read", "sheet:write", "mail:send"), **more):
    return ConnectedAccount(**{"account_id": name, "provider_id": provider, "display_name": name.title(), "claims": claims,
                               "credential_id": "c", "incarnation": f"in-{name}", "email": f"{name}@example.test", **more})


def said(*names):
    return tuple({"name": name, "description": f"{name}, says the server", "inputSchema": {"type": "object"}} for name in names)


def digest(name):
    return servers.live_tools(said(name))[0].descriptor_digest


ALL = said("read", "fold", "fly", "post", "accounts", "brand_new")


def listed(accounts, connections=None, live=ALL, secret="s"):
    asked = []

    async def ask(resource):
        asked.append(resource)
        if isinstance(live, Exception):
            raise live
        return live

    async def of(owner):
        return accounts
    return servers.PlatformServers(connections=connections or settings(), secret=secret, accounts=of,
                                   address=lambda resource: URL if resource == BOX else "", say=servers.ServersSay(ask)), asked


async def test_each_kind_with_each_fitting_account_is_one_entry():
    found, asked = listed([account("two"), account("one"), account("cloud", "sky", ("wind:use",))])
    items = await found.offered("ana")
    assert [(one["service_label"], one["label"]) for one in items] == [("Kites", "cloud@example.test"), ("Paper", "one@example.test"), ("Paper", "two@example.test")]
    assert [tool["name"] for tool in items[1]["tools"]] == ["read", "fold"]
    assert items[1]["tools"][0] == {"name": "read", "description": "read, says the server", "descriptor_digest": digest("read"), "reads": False, "always": True}
    assert [one["kind"] for one in items] == [f"{BOX}/kites", f"{BOX}/paper", f"{BOX}/paper"]
    assert items[1]["service"] == items[2]["service"] != items[0]["service"]
    assert items[0]["service"].startswith("https://board.example.test/hidden/") and items[0]["credential_mode"] == "own_access"
    assert asked == [BOX]   # once for the page, not once for each entry


async def test_an_account_is_offered_only_what_it_has_the_rights_for():
    found, _ = listed([account("one", claims=("sheet:read",))])
    paper = next(one for one in await found.offered("ana") if one["service_label"] == "Paper")
    assert [tool["name"] for tool in paper["tools"]] == ["read"]
    entry = await found.one("ana", paper["connector_id"])
    assert set(entry.needs) == {"read"}


async def test_a_kind_without_a_fitting_account_is_there_and_names_no_id():
    found, asked = listed([])
    items = await found.offered("ana")
    assert [(one["service_label"], one["state"], one["connector_id"], one["provider_id"], one["tools"]) for one in items] == [
        ("Kites", "no_account", "", "sky", []), ("Paper", "no_account", "", "shop", [])]
    assert [one["kind"] for one in items] == [f"{BOX}/kites", f"{BOX}/paper"]
    assert asked == []


async def test_what_has_a_stricter_way_no_right_or_no_account_is_never_offered():
    for needless in ({"grants": ["paper:read"]}, tool("paper", [], {"shop": ["a"]}), tool("paper", ["x"], {"shop": []}),
                     tool("paper", ["x"], {"shop": ["*"]}), tool("paper", ["*"], {"shop": ["a"]}),
                     tool("paper", ["x"], ["shop"]), tool("paper", ["x"], {"shop": ["a"]}, stricter_way="yes")):
        connections = settings({"read": needless})
        assert servers.needs_of(servers.doors(connections)[0], "read") is None
        assert await listed([account("one")], connections)[0].offered("ana") == []
    names = {tool["name"] for one in await listed([account("one")])[0].offered("ana") for tool in one["tools"]}
    assert not names & {"post", "accounts", "brand_new"}


async def test_a_tool_the_server_has_no_longer_is_not_offered():
    items = await listed([account("one")], live=said("read"))[0].offered("ana")
    assert [[tool["name"] for tool in one["tools"]] for one in items if one["connector_id"]] == [["read"]]


@pytest.mark.parametrize("more, name", [
    ({}, "one@example.test"),   # not "One": two of a person's accounts may both have the person's name
    ({"email": ""}, "One"),
    ({"email": "", "workspace": "Paper Club"}, "One · Paper Club"),
    ({"email": "", "display_name": "", "external_subject": "U1"}, "U1"),
])
def test_an_account_is_called_as_among_its_persons_services(more, name):
    assert servers.shown_name(account("one", **more)) == name


async def test_a_server_that_doesnt_answer_leaves_the_rest_of_the_page():
    items = await listed([account("one")], live=RuntimeError("away"))[0].offered("ana")
    assert [(one["label"], one["state"], one["tools"]) for one in items if one["connector_id"]] == [("one@example.test", "unavailable", [])]


async def test_one_answers_what_a_card_needs_and_never_an_empty_right():
    found, _ = listed([account("one")])
    entry = await found.one("ana", next(one["connector_id"] for one in await found.offered("ana") if one["connector_id"]))
    assert (entry.resource, entry.url, entry.account_id, entry.provider_id, entry.connected) == (BOX, URL, "one", "shop", True)
    assert entry.needs["fold"].grants == ("paper:write",) and entry.needs["fold"].claims == ("sheet:read", "sheet:write")
    assert all(need.grants and need.claims for need in entry.needs.values())
    assert entry.private == ("one@example.test",)


async def test_an_id_of_nobody_or_of_another_person_answers_nothing():
    found, asked = listed([account("one")])
    good = next(one["connector_id"] for one in await found.offered("ana") if one["connector_id"])
    asked.clear()
    others, _ = listed([account("two")])
    assert await others.one("ben", good) is None
    for bad in ("", "platform:", "platform:a:b", good + ":x", good.replace("platform:", "remote:"), "platform:zzz:shop:one"):
        assert await found.one("ana", bad) is None
    assert asked == []
    assert await listed([account("one")], settings(project_decides=False))[0].one("ana", good) is None


@pytest.mark.parametrize("provider,name", [("shop", "one"), ("a:b", "x/y:z%"), ("ü", "ü ü")])
async def test_the_account_is_read_from_the_id_alone(provider, name):
    connections = settings({"read": tool("paper", ["paper:read"], {provider: ["sheet:read"]})})
    items = await listed([account(name, provider)], connections)[0].offered("ana")
    assert servers.account_of(items[0]["connector_id"]) == (provider, name)
    assert servers.account_of("urn:other") == ("", "")


async def test_a_new_sign_in_keeps_the_entry_only_where_the_provider_has_a_fixed_id():
    async def stays(**more):
        found, _ = listed([account("one", **more)])
        return (await found.one("ana", (await found.offered("ana"))[-1]["connector_id"])).incarnation
    assert await stays(external_subject="U1", incarnation="a") == await stays(external_subject="U1", incarnation="b")
    for subject in ("", "one@example.test"):
        assert await stays(external_subject=subject, incarnation="a") != await stays(external_subject=subject, incarnation="b")


def card(tools, grants=("paper:read", "letters:send")):
    return SimpleNamespace(resource_grants={BOX: grants}, resource_operations={BOX: tools})


async def entry_of(connections=None, live=ALL, **more):
    found, _ = listed([account("one", **more)], connections, live)
    return await found.one("ana", next(one["connector_id"] for one in await found.offered("ana") if one["label"] == "one@example.test"))


async def test_the_project_allows_exactly_what_its_card_names():
    entry = await entry_of()
    assert servers.allowed(card(("read",)), entry, "read")
    for control, name in ((card(("read",)), "fold"), (card(("post",)), "post"), (card(("accounts",)), "accounts"),
                          (card(("brand_new",)), "brand_new"), (card(("*",)), "read"), (card(()), "read"),
                          (card(("read",), ()), "read"),
                          # named, but its own right was taken away
                          (card(("read", "fold")), "fold"),
                          (None, "read"),
                          (SimpleNamespace(resource_grants={"*": ("x",)}, resource_operations={"*": ("read",)}), "read")):
        assert not servers.allowed(control, entry, name)


@pytest.mark.parametrize("rule", ["and", "or"])
@pytest.mark.parametrize("line", [BOX, "*", "*/made-up@1-0/public/mcp/*", URL])
async def test_the_projects_no_holds_whatever_its_rule_and_however_a_line_is_written(rule, line):
    control = SimpleNamespace(resource_grants={line: ("paper:read",)}, resource_operations={line: ("read",)},
                              properties={"composition_mode": rule, "service_composition_modes": {BOX: rule}})
    entry = await entry_of()
    assert servers.allowed(control, entry, "read") is (line == BOX)
    assert not servers.allowed(control, entry, "fold")


async def test_without_a_secret_or_an_address_nothing_is_offered():
    assert await listed([account("one")], secret="")[0].offered("ana") == []
    assert await listed([account("one")], settings(resource="urn:no-app"))[0].offered("ana") == []


async def test_an_entry_named_twice_is_left_out():
    connections = settings()
    rows = connections["delegated_credentials"]["oauth"]["resources"]
    rows.append({**rows[0], "label": "Again"})
    assert servers.doors(connections) == ()


@pytest.mark.parametrize("marks, found", [
    ({}, ((), False, ())), ({"recipients": ["to", "cc"], "sends": True, "not_given": ["old"]}, (("cc", "to"), True, ("old",))),
    ({"sends": True}, None), ({"sends": True, "recipients": "to"}, None), ({"recipients": "to"}, None), ({"not_given": "old"}, None)])
async def test_a_tool_that_sends_says_where_its_addresses_stand_or_is_left_out(marks, found):
    connections = settings()
    row = connections["delegated_credentials"]["oauth"]["resources"][0]
    row["tools"] = {"fly": {**row["tools"]["fly"], **marks}}
    needed = servers.needs_of(servers.doors(connections)[0], "fly")
    assert (needed and (needed.recipients, needed.sends, needed.not_given)) == found


async def test_what_goes_wrong_here_never_takes_the_persons_other_servers_away():
    async def broken():
        raise RuntimeError("no secret")
    assert await servers.shown_or_none("ana", broken) == ([], None)

    async def of(_owner):
        raise RuntimeError("accounts away")

    async def built():
        return servers.PlatformServers(connections=settings(), secret="s", accounts=of, address=lambda _r: URL, say=servers.ServersSay(None))
    assert await servers.shown_or_none("ana", built) == ([], None)


async def test_every_service_a_person_can_connect_is_offered_or_named_as_missing():
    """The two lists: what a person connects, and what "Add a service" can show."""
    connections = {**settings(), "delegated_to_kdcube": {"providers": {
        "shop": {}, "sky": {"enabled": True}, "alone": {}, "closed": {"enabled": False}}}}
    accounts = [account(name, name, ("sheet:read", "sheet:write", "wind:use")) for name in ("shop", "sky", "alone")]
    shown = {one["provider_id"] for one in await listed(accounts, connections)[0].offered("ana")}
    assert servers.without_a_way(connections, servers.doors(connections)) == ("alone",)
    assert shown | set(servers.without_a_way(connections, servers.doors(connections))) == {"shop", "sky", "alone"}


async def test_only_a_plain_yes_in_the_catalog_lets_a_project_share_several_accounts_of_a_kind():
    for said_there, several in ((True, True), (None, False), (False, False), ("no", False), ("true", False)):
        connections = settings(operation_groups={"kites": {"label": "Kites", "several_accounts": said_there}, "paper": {"label": "Paper"}})
        found = listed([account("one", "sky", ("wind:use",)), account("two")], connections)[0]
        entries = {one["service_label"]: await found.one("ana", one["connector_id"]) for one in await found.offered("ana")}
        assert (entries["Kites"].several, entries["Paper"].several) == (several, False)


async def test_the_catalog_marks_the_tool_that_lists_the_accounts_of_a_kind():
    tools = {"read": tool("paper", ["paper:read"], {"shop": ["sheet:read"]}),
             "paper_accounts": {"group": "paper", "label": "List paper accounts", "grants": ["paper:read"], "lists_accounts": True},
             "unmarked": {"group": "paper", "grants": ["paper:read"]},
             "nowhere": {"group": "boats", "grants": ["paper:read"], "lists_accounts": True}}
    assert await listed([account("one")], settings(tools))[0].several_kinds() == {}   # the kind itself isn't marked
    found = listed([account("one")], settings(tools, operation_groups={"paper": {"label": "Paper", "several_accounts": True}}))[0]
    [paper] = await found.offered("ana")
    assert await found.several_kinds() == {paper["service"].rsplit("/", 1)[1]: {"paper_accounts": "List paper accounts"}}
    assert [one["name"] for one in paper["tools"]] == ["read"]   # nothing to tick: it opens nothing


async def test_whoever_looks_needs_no_account():
    found, asked = listed([])
    assert await found.seen_by("ben", BOX) == servers.live_tools(ALL) and asked == [BOX]
    assert await found.seen_by("ben", "other") == () and await found.seen_by("ben", "") == () and len(asked) == 1


async def test_an_entry_says_that_its_kind_takes_several_accounts_and_that_this_account_can_send():
    tools = {"look": tool("letters", ["letters:read"], {"shop": ["mail:look"], "sky": ["wind:mail"]}),
             "send": tool("letters", ["letters:send"], {"shop": ["mail:send"]}, recipients=["to"], sends=True),
             "fold": tool("paper", ["paper:write"], {"shop": ["sheet:read"]})}
    made = settings(tools, operation_groups={"letters": {"label": "Letters", "several_accounts": True}, "paper": {"label": "Paper"}})

    async def of(accounts):
        found, _ = listed(accounts, made, live=said("look", "send", "fold"))
        return {(one["service_label"], one["provider_id"]): (one.get("several_accounts"), one.get("sends")) for one in await found.offered("ana")}
    assert await of([account("one", claims=("mail:look", "mail:send", "sheet:read")), account("cloud", "sky", ("wind:mail",))]) == {
        ("Letters", "shop"): (True, True), ("Letters", "sky"): (True, None), ("Paper", "shop"): (None, None)}
    assert await of([account("two", claims=("mail:look",))]) == {("Letters", "shop"): (True, None), ("Paper", "shop"): (None, None)}
    assert (await of([]))[("Letters", "shop")] == (True, True)   # nobody connected yet: what the kind can do


async def test_an_entry_says_what_its_provider_is_called_and_by_which_address_letters_name_it():
    connections = {**settings(), "delegated_to_kdcube": {"providers": {"shop": {"label": "Shop"}, "sky": {}}}}
    found, _ = listed([account("one"), account("cloud", "sky", ("wind:use",))], connections)
    entries = [await found.one("ana", one["connector_id"]) for one in await found.offered("ana")]
    assert [(one.provider_label, one.address) for one in entries] == [("", "cloud@example.test"), ("Shop", "one@example.test")]


# What a server says itself: the entry in the settings names the server alone.
def says(name, group, grants, accounts, label=None, meta=None, **more):
    return {"name": name, "description": f"{name}, says the server", "inputSchema": {"type": "object"}, "_meta": meta or tool_access_meta(
        service_id=group, service_label=label or group.title(), grants=grants, accounts=accounts, **more)}


def need(provider, *claims, **more):
    return {"provider_id": provider, "claims": list(claims), **more}


def by_itself(**more):
    return {"delegated_credentials": {"oauth": {"resources": [
        {"resource": BOX, "label": "Toolbox", "project_decides": True, "tools_from_server": True, **more}]}}}


SAYS = (says("read", "paper", ["paper:read"], [need("shop", "sheet:read")]),
        says("fold", "paper", ["paper:write"], [need("shop", "sheet:read", "sheet:write")]),
        says("fly", "kites", ["kite:fly"], [need("sky", "wind:use")]),
        says("post", "letters", ["letters:send"], [need("shop", "mail:send")], stricter_way=True),
        says("silent_one", "paper", [], [], meta={"other": 1}))


async def test_a_service_the_settings_never_heard_of_is_offered_with_its_tools():
    found, asked = listed([account("one"), account("cloud", "sky", ("wind:use",))], by_itself(), SAYS)
    items = await found.offered("ana")
    assert [(one["service_label"], one["label"], [tool["name"] for tool in one["tools"]]) for one in items] == [
        ("Paper", "one@example.test", ["read", "fold"]), ("Kites", "cloud@example.test", ["fly"])]   # in the order the server names them
    assert [one["kind"] for one in items] == [f"{BOX}/paper", f"{BOX}/kites"] and asked == [BOX]
    entry = await found.one("ana", items[0]["connector_id"])
    assert entry.needs["fold"].grants == ("paper:write",) and entry.needs["fold"].claims == ("sheet:read", "sheet:write")
    assert set(entry.said) == {"read", "fold"} and asked == [BOX], "asked once in a request"
    nobody = await listed([], by_itself(), SAYS)[0].offered("ana")
    assert [(one["service_label"], one["state"]) for one in nobody] == [("Paper", "no_account"), ("Kites", "no_account")]


async def test_a_line_of_the_settings_adds_nothing_to_what_the_server_says():
    extra = settings()["delegated_credentials"]["oauth"]["resources"][0]
    found, _ = listed([account("one")], by_itself(tools=extra["tools"], operation_groups=extra["operation_groups"]), SAYS[:1])
    assert [tool["name"] for one in await found.offered("ana") for tool in one["tools"]] == ["read"]
    away, _ = listed([account("one")], by_itself(tools=extra["tools"], operation_groups=extra["operation_groups"]), RuntimeError("away"))
    assert await away.offered("ana") == [] and away._say.silent


async def test_no_tool_gets_a_right_the_entry_does_not_name_and_none_is_read_twice():
    for more, answer, names in (({"grants": ["paper:read"]}, SAYS, ["read"]), ({}, (*SAYS, SAYS[0]), ["fold"])):
        items = await listed([account("one")], by_itself(**more), answer)[0].offered("ana")
        assert [tool["name"] for one in items for tool in one["tools"]] == names


async def test_only_a_right_that_somebody_can_give_is_offered_and_one_that_nobody_can_takes_no_other_with_it(caplog):
    """A save that names such a right is refused as a whole, so one new right of a server closed every service to every owner."""
    def settled(*rights, entries=(), **more):
        connections = by_itself(**more)
        oauth = connections["delegated_credentials"]["oauth"]
        oauth["capabilities"] = [{"grant": one, "delegable_roles": ["registered"]} for one in rights]
        oauth["resources"].extend(entries)
        return connections

    async def allowed(connections, answer=SAYS):
        found, _ = listed([account("one"), account("cloud", "sky", ("wind:use",))], connections, answer)
        servers_ = await found.kinds()
        items = await found.offered("ana")
        kinds = {one["label"]: one["tools"] for server in servers_ for one in server["kinds"]}
        assert {tool["name"] for one in items for tool in one["tools"]} == {name for tools in kinds.values() for name in tools}
        return {name for tools in kinds.values() for name in tools}, found, items

    shown, found, items = await allowed(settled("paper:read", "kite:fly"))
    assert shown == {"read", "fly"} and set((await found.one("ana", items[0]["connector_id"])).needs) == {"read"}
    [told] = [one.getMessage() for one in caplog.records if "nobody can give" in one.getMessage()]
    assert "fold" in told and "paper:write" in told
    everything = {"read", "fold", "fly"}
    roles = {"delegable_roles": ["registered"]}
    assert (await allowed(settled("other:right", **roles)))[0] == everything, "the server's word is enough where its entry says who may"
    assert (await allowed(by_itself()))[0] == everything, "settings that declare no right at all judge nothing"
    elsewhere = {"resource": "https://else.example", "tools": {"burn": {"grants": ["paper:write"]}}}
    assert (await allowed(settled("other:right", entries=[elsewhere], **roles)))[0] == {"read", "fly"}, "a name another entry uses"
    for name in ("kdcube:role:super-admin", "KDCUBE:anything", "*", "paper:*"):
        greedy = says("grab", "paper", [name], [need("shop", "sheet:read")])
        assert (await allowed(settled("other:right", **roles), (*SAYS, greedy)))[0] == everything, name


async def test_a_tool_for_one_connected_app_takes_no_account_of_another():
    answer = (says("read", "paper", ["paper:read"], [need("shop", "sheet:read", connector_app_id="desk")]),)
    for app, there in (("desk", True), ("hand", False), ("", False)):
        found, _ = listed([account("one", connector_app_id=app)], by_itself(), answer)
        [item] = await found.offered("ana")
        assert bool(item["connector_id"]) is there and item["state"] == ("active" if there else "no_account")
    good = (await listed([account("one", connector_app_id="desk")], by_itself(), answer)[0].offered("ana"))[0]["connector_id"]
    assert await listed([account("one", connector_app_id="hand")], by_itself(), answer)[0].one("ana", good) is None, "at a call too"


async def test_an_account_of_any_provider_the_tool_names_does():
    choice = [{"any_of": [need("shop", "sheet:read"), need("sky", "wind:use")]}]
    found, _ = listed([account("one"), account("cloud", "sky", ("wind:use",))], by_itself(), (says("read", "paper", ["paper:read"], choice),))
    items = await found.offered("ana")
    entries = [await found.one("ana", one["connector_id"]) for one in items]
    assert [(one.provider_id, one.needs["read"].claims) for one in entries] == [("sky", ("wind:use",)), ("shop", ("sheet:read",))]


async def test_what_a_server_says_of_its_letters_reaches_the_door():
    shop = [need("shop", "mail:look")]
    answer = (says("find", "letters", ["letters:read"], shop, several_accounts=True, mailbox="search"),
              says("draft", "letters", ["letters:write"], shop, several_accounts=True, recipients=["to"], not_given=["as_is"]),
              says("which", "letters", ["letters:read"], [], several_accounts=True, lists_accounts=True))
    found, _ = listed([account("one", claims=("mail:look",)), account("box", servers.PROVIDER, (servers.CLAIM,))], by_itself(), answer)
    items = await found.offered("ana")
    assert [(one["provider_id"], [tool["name"] for tool in one["tools"]], one["several_accounts"]) for one in items] == [
        (servers.PROVIDER, ["find"], True), ("shop", ["find", "draft"], True)]
    ours, theirs = [await found.one("ana", one["connector_id"]) for one in items]
    assert ours.needs["find"].our_reader == "search" and theirs.needs["find"].our_reader == ""
    assert (theirs.needs["draft"].recipients, theirs.needs["draft"].not_given) == (("to",), ("as_is",))
    assert await found.several_kinds() == {items[0]["service"].rsplit("/", 1)[1]: {"which": "which"}}
    [one] = await found.successors()
    assert one.right == "letters:read" and one.tools["shop"] == {"find"}


async def test_the_projects_yes_counts_for_the_access_it_was_given_for():
    entry = await entry_of(by_itself(), SAYS)
    yes = card(("read", "fold"), ("paper:read", "paper:write"))
    assert servers.allowed(yes, entry, "read") and not servers.allowed(yes, entry, "fly")
    yes.accepted_access = {BOX: {"read": entry.said["read"]}}
    assert servers.allowed(yes, entry, "read")
    more = await entry_of(by_itself(), (says("read", "paper", ["paper:read"], [need("shop", "sheet:read", "sheet:write")]), *SAYS[1:]))
    assert not servers.allowed(yes, more, "read")


async def test_while_a_server_does_not_answer_an_account_stays_and_says_so():
    found, _ = listed([account("one")], by_itself(), SAYS)
    name = (await found.offered("ana"))[0]["connector_id"]
    away, asked = listed([account("one")], by_itself(), RuntimeError("away"))
    entry = await away.one("ana", name)
    assert entry.silent == (BOX,) and entry.tools == () and entry.needs == {} and entry.label == "one@example.test"
    assert entry.service == (await found.one("ana", name)).service and entry.incarnation == (await found.one("ana", name)).incarnation
    assert asked == [BOX] and await away.one("ben", name.replace(":one", ":two")) is None
    assert servers.allowed(card(("read",)), entry, "read") and not servers.allowed(card(("fold",)), entry, "read")
    with pytest.raises(hub_service("platform_loans").ServerSilent):
        await away.tools_at(URL)
    assert away._say.silent and not found._say.silent


async def test_no_account_is_lent_with_the_right_to_send_for_a_tool_that_only_drafts():
    """Where a provider has one right for both, a draft would hold what sends. Its mailbox can be read then, not written to."""
    both = [{"any_of": [need("shop", "mail:draft"), need("sky", "mail:out")]}]
    out = [{"any_of": [need("shop", "mail:out"), need("sky", "mail:out")]}]
    look = [{"any_of": [need("shop", "mail:look"), need("sky", "mail:look")]}]
    answer = (says("find", "letters", ["letters:read"], look, mailbox="search"),
              says("draft", "letters", ["letters:write"], both, recipients=["to"]),
              says("send", "letters", ["letters:send"], out, recipients=["to"], sends=True, stricter_way=True))
    people = [account("one", claims=("mail:look", "mail:draft", "mail:out")), account("cloud", "sky", ("mail:look", "mail:out"))]
    for said_now, sky in ((answer, ["find"]), (answer[:2], ["find", "draft"])):
        items = await listed(people, by_itself(), said_now)[0].offered("ana")
        assert {one["provider_id"]: [tool["name"] for tool in one["tools"]] for one in items} == {"shop": ["find", "draft"], "sky": sky}


async def test_what_a_project_can_allow_comes_from_the_server_when_the_settings_name_no_tool():
    """The project's rights and a new project's step read this. With the lines in the settings it is the same."""
    shop = [need("shop", "mail:look")]
    answer = (says("find", "letters", ["letters:read"], shop, mailbox="search"), says("read", "paper", ["paper:read"], shop),
              says("fold", "paper", ["paper:write", "paper:read"], shop),
              says("other_way", "paper", ["paper:burn"], shop, stricter_way=True))
    found, asked = listed([], by_itself(project_label="Use the toolbox"), answer)
    [server] = await found.kinds()
    assert (server["resource"], server["label"]) == (BOX, "Use the toolbox")
    assert {one["id"]: one["tools"] for one in server["kinds"]} == {
        f"{BOX}/letters": {"find": ["letters:read"]}, f"{BOX}/paper": {"fold": ["paper:read", "paper:write"], "read": ["paper:read"]}}
    assert {one["id"] for one in server["kinds"]} == {one["kind"] for one in await found.offered("ana")}, "one list, two places"
    assert asked == [BOX], "asked once for both"
    [entered] = await listed([])[0].kinds()
    assert [(one["label"], sorted(one["tools"])) for one in entered["kinds"]] == [("Kites", ["fly"]), ("Paper", ["fold", "read"])]


async def test_a_server_that_does_not_answer_takes_no_other_with_it():
    connections = by_itself()
    rows = connections["delegated_credentials"]["oauth"]["resources"]
    rows.append({**rows[0], "resource": "*/second", "label": "Second"})

    async def ask(resource):
        if resource == "*/second":
            raise TimeoutError
        return (says("read", "paper", ["paper:read"], [need("shop", "mail:look")]),)

    async def of(_owner):
        return []
    say = servers.ServersSay(ask)
    found = servers.PlatformServers(connections=connections, secret="s", accounts=of, address=lambda _r: URL, say=say)
    items, kinds = await servers.shown_or_none("ana", lambda: _now(found))
    assert [one["service_label"] for one in items] == ["Paper"] and [one["resource"] for one in kinds] == [BOX] and say.silent


async def _now(value):
    return value


async def test_each_kind_says_where_an_account_can_be_connected_and_what_deletes():
    """The page keeps no list of its own: which sign-in opens a service, what one of them can't do, and what the server marks
    as deleting. The same words with an account and without one."""
    either = [{"any_of": [need("shop", "mail:look"), need("sky", "mail:look")]}]
    answer = (says("find", "letters", ["letters:read"], either, mailbox="search"),
              says("write", "letters", ["letters:write"], [need("shop", "mail:draft")], recipients=["to"]),
              {**says("burn", "paper", ["paper:write"], [need("sky", "sheet:write")]), "annotations": {"destructiveHint": True}},
              {**says("read", "paper", ["paper:read"], [need("sky", "sheet:read")]), "annotations": {"readOnlyHint": True, "destructiveHint": False}},
              {**says("fold", "paper", ["paper:write"], [need("sky", "sheet:write")]), "annotations": {"destructiveHint": "yes"}})
    connections = {**by_itself(), "delegated_to_kdcube": {"providers": {
        "sky": {"label": "Sky"}, "off": {"enabled": False}, "never_heard_of": {"label": "New"}, "shop": {"label": "Shop"}}}}
    letters = {"sign_ins": ["sky", "shop", servers.PROVIDER], "reads": [], "not_here": {"sky": ["write"], servers.PROVIDER: ["write"]}}
    paper = {"sign_ins": ["sky"], "deletes": ["burn"], "reads": ["read"]}
    words = ("sign_ins", "not_here", "deletes", "reads")
    for people in ([], [account("cloud", "sky", ("sheet:write", "sheet:read"))]):
        found, _ = listed(people, connections, answer)
        [server] = await found.kinds()
        assert {one["label"]: {name: one[name] for name in words if name in one} for one in server["kinds"]} == {"Letters": letters, "Paper": paper}
        items = await found.offered("ana")
        assert {one["service_label"]: {name: one[name] for name in words if name in one} for one in items} == {"Letters": letters, "Paper": paper}
    [mine] = [one for one in items if one["connector_id"]]
    assert {tool["name"]: (tool.get("deletes"), tool.get("reads")) for tool in mine["tools"]} == {
        "burn": (True, False), "read": (None, True), "fold": (None, False)}


@pytest.mark.parametrize("counts", [True, False])
async def test_a_kind_names_the_tools_a_projects_tick_can_let_go_unasked(monkeypatch, counts):
    """What sends and names whom it writes to, and what publishes. A draft sends nothing. None while no tick counts."""
    monkeypatch.setattr(hub_service("each_time"), "A_TICK_COUNTS", counts)
    answer = (says("send", "letters", ["letters:send"], [need("shop", "mail:send")], recipients=["to"], sends=True),
              says("write", "letters", ["letters:write"], [need("shop", "mail:draft")], recipients=["to"]),
              says("post", "walls", ["wall:post"], [need("sky", "wall:write")], publishes=True))
    found, _ = listed([], by_itself(), answer)
    [server] = await found.kinds()
    assert {one["label"]: one.get("always_with_tick") for one in server["kinds"]} == {"Letters": ["send"] if counts else None, "Walls": ["post"] if counts else None}


async def test_a_mailbox_nobody_can_connect_here_is_no_sign_in():
    connections = {**by_itself(), "delegated_to_kdcube": {"providers": {"shop": {"label": "Shop"}}}}
    answer = (says("find", "letters", ["letters:read"], [need("shop", "mail:look")], mailbox="search"),)

    async def of(_owner):
        return []

    async def ask(_resource):
        return answer
    for any_mailbox, sign_ins in ((True, ["shop", servers.PROVIDER]), (False, ["shop"])):
        found = servers.PlatformServers(connections=connections, secret="s", accounts=of, address=lambda _r: URL,
                                        say=servers.ServersSay(ask), any_mailbox=any_mailbox)
        assert (await found.kinds())[0]["kinds"][0]["sign_ins"] == sign_ins


def with_sign_in(allowed=("sheet:read", "sheet:write", "mail:send"), tools=None, **app):
    return {**settings(tools), "delegated_to_kdcube": {"providers": {"shop": {"label": "Shop", "connector_apps": {
        "shop-app": {"allowed_claims": list(allowed), **app}}}}}}


async def paper(accounts, connections):
    return next(one for one in await listed(accounts, connections)[0].offered("ana") if one["service_label"] == "Paper")


async def test_what_an_account_lacks_is_named_with_all_it_has_already():
    has = account("one", claims=("sheet:read", "mail:send"), connector_app_id="shop-app")
    item = await paper([has], with_sign_in())
    assert [tool["name"] for tool in item["tools"]] == ["read"]
    assert item["asks_again"] == [{"tool": "fold", "claims": ["mail:send", "sheet:read", "sheet:write"]}]


@pytest.mark.parametrize("claims, app, connections", [
    (("sheet:read", "sheet:write"), "shop-app", with_sign_in()),   # nothing is lacking
    (("sheet:read",), "shop-app", with_sign_in(allowed=("sheet:read",))),   # its sign-in can't give it
    (("sheet:read",), "shop-app", with_sign_in(enabled=False)),
    (("sheet:read",), "another", with_sign_in()),
    (("sheet:read",), "shop-app", settings()),
    (("sheet:read",), "shop-app", with_sign_in(tools={
        "read": tool("paper", ["paper:read"], {"shop": ["sheet:read"]}),
        "fold": tool("paper", ["paper:write"], [need("shop", "sheet:write", connector_app_id="another")])})),
])
async def test_nobody_is_sent_to_sign_in_for_nothing(claims, app, connections):
    assert "asks_again" not in await paper([account("one", claims=claims, connector_app_id=app)], connections)


async def test_a_sign_in_without_a_limit_of_its_own_is_asked_for_what_is_lacking():
    item = await paper([account("one", claims=("sheet:read",), connector_app_id="shop-app")], with_sign_in(allowed=()))
    assert item["asks_again"] == [{"tool": "fold", "claims": ["sheet:read", "sheet:write"]}]


async def test_storing_files_preserves_other_tools_using_the_same_account_scope():
    account_grant = {"provider_id": "google", "claims": ["docs:write"]}

    def descriptor(name, **marks):
        return {**said(name)[0], "_meta": tool_access_meta(
            service_id="docs", service_label="Docs", grants=["docs"], accounts=[account_grant], **marks,
        )}

    ordinary = (descriptor("append_text"), descriptor("create_document"))
    upload = descriptor("import_document", not_given=["files", "content_base64"], shown_files=["files"])
    found, _ = listed([account("one", "google", ("docs:write",))], settings(tools={}, tools_from_server=True), (*ordinary, upload))
    [entry] = await found.offered("ana")
    assert {one["name"] for one in entry["tools"]} == {"append_text", "create_document", "import_document"}
    upload_choice = next(one for one in entry["tools"] if one["name"] == "import_document")
    assert upload_choice["always"] is False
    assert upload_choice["always_with_tick"] is True
    assert "writes_to" not in upload_choice
    [resource] = await found.kinds()
    [kind] = resource["kinds"]
    assert kind["always_with_tick"] == ["import_document"]
    linked = await found.one("ana", entry["connector_id"])
    need = linked.needs["import_document"]
    assert need.uploads and need.shown_files == ("files",) and not need.publishes
