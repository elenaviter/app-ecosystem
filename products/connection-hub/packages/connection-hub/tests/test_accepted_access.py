# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""At the server's own address a yes holds for the access it was given for.

Each call goes the whole way: the saved Card, its record in Redis, the short Card of a check, the door.
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials import automation_access
from connection_hub.delegated_credentials.automation_access import AutomationAccessService
from connection_hub.delegated_credentials.cards import cache as cache_module
from connection_hub.delegated_credentials.cards.cache import CardCacheUnusable, unpack_cache_value
from connection_hub.delegated_credentials.cards.model import CardRecordError, CheckedCard
from connection_hub.delegated_credentials.catalog.authorization import ActiveCatalogCapabilities
from connection_hub.delegated_credentials.catalog.descriptors import (
    CHANGE_EFFECT_REVIEW,
    accepted_from_server,
    resource_descriptor_state,
    row_acceptance,
)
from connection_hub.delegated_credentials.catalog.server_tools import row_with_server_tools
from connection_hub.delegated_credentials.controls.hierarchy import compose_resolved_control_hierarchy
from connection_hub.delegated_credentials.oauth.surface_policy import (
    TOOL_ACCESS_CHANGED,
    SurfacePolicyDecision,
    authorize_mcp_capabilities,
    managed_mcp_auth_policy,
)
from connection_hub.mcp_tool_access import tool_access_meta

from test_control_hierarchy import caller, control
from test_live_grant_chain_snapshot import PERSON, _Emulated, _World
from test_server_tools import LAMPS, LISTED, MARKED, _catalog, _row, _said

USE = [{"provider_id": "lamps", "claims": ["lamps:use"]}]
RIGHTS = ["lamps:read", "lamps:write"]


def declared(grants=("lamps:read",), read_only=True, accounts=USE, **more):
    return {"service": {"id": "lamps", "label": "Lamps"}, "grants": list(grants), "accounts": accounts,
            "stricter_way": False, "read_only": read_only, **more}


def said(name="lamps_list", **more):
    return _said(name, **{"grants": ["lamps:read"], "read_only": True, **more})


def by_server(*tools):
    return row_acceptance(row_with_server_tools(_row(MARKED), tools or [said()]), catalog_version="v2")


BY_CATALOG = row_acceptance(_row(LISTED), catalog_version="v1")


async def world(accepted, tools=("lamps_list",), project_mode="and", project=None):
    made = _World(_Emulated())
    made.parent = dataclasses.replace(
        control("ctl_parent_01234567", [LAMPS], project_mode),
        resource_grants={LAMPS: tuple(RIGHTS)}, resource_operations={LAMPS: ("lamps_list", "lamps_switch")},
        **({"issuer_kind": "application", "resource_acceptance": {LAMPS: project}} if project else {}))
    made.person = dataclasses.replace(
        caller([LAMPS], made.parent), access_id=PERSON, resource_grants={LAMPS: tuple(RIGHTS)},
        resource_operations={LAMPS: tuple(tools)}, resource_acceptance={LAMPS: accepted} if accepted else {})
    made.child = made.parent
    return await made.start()


async def door(made, policy, tool="lamps_list", entry=MARKED):
    composition = await made.check()
    card = composition.effective_card
    decision = authorize_mcp_capabilities(
        boundary=SurfacePolicyDecision(
            allowed=True, matched_resource=LAMPS, stored_grants=frozenset(card.resource_grants[LAMPS]),
            granted_operations=frozenset(card.resource_operations[LAMPS])),
        policy=managed_mcp_auth_policy({"mode": "managed", "tools": {tool: policy}}),
        catalog=ActiveCatalogCapabilities(_catalog(entry)), grant_record={}, request_resource=LAMPS,
        user_roles=(), user_permissions=(), tool_calls=[(1, tool)], card_composition=composition)
    return True if decision.allowed else decision.denial.reason


@pytest.mark.parametrize("now, answer", [
    (declared(), True),
    (declared(service={"id": "lamps", "label": "Other words"}), True),
    (declared(accounts=None), True),                                             # the endpoint can't name them
    (declared(grants=["lamps:write"]), TOOL_ACCESS_CHANGED),                     # the Card holds it for another tool
    (declared(read_only=False), TOOL_ACCESS_CHANGED),                            # it writes now, with the same right
    (declared(read_only=False, accounts=None), TOOL_ACCESS_CHANGED),
    (declared(accounts=[{"provider_id": "lamps", "claims": ["lamps:all"]}]), TOOL_ACCESS_CHANGED),
    (declared(stricter_way=True), TOOL_ACCESS_CHANGED),
    ({"grants": ["lamps:read"]}, TOOL_ACCESS_CHANGED),                           # the endpoint doesn't say what it does
    (declared(read_only="yes"), TOOL_ACCESS_CHANGED),
])
async def test_a_changed_tool_is_refused_until_a_new_yes(now, answer):
    assert await door(await world(by_server()), now) == answer


async def test_a_new_yes_opens_it_again():
    accepted = by_server(said(read_only=False))
    assert await door(await world(accepted), declared(read_only=False)) is True


async def test_a_card_saved_while_the_catalog_listed_the_tools_goes_on():
    for now in (declared(), declared(read_only=False)):
        assert await door(await world(BY_CATALOG), now) is True
        assert await door(await world(None), now) is True


async def test_a_tick_without_an_access_anybody_saw_is_no_yes():
    bare = row_acceptance(_row(MARKED), catalog_version="v2")   # saved without the server's answer
    for accepted in (bare, by_server(said("lamps_switch", grants=["lamps:write"]))):
        assert await door(await world(accepted), declared()) == TOOL_ACCESS_CHANGED


async def test_where_the_catalog_lists_the_tools_nothing_is_compared():
    for accepted in (by_server(), BY_CATALOG):
        assert await door(await world(accepted), declared(read_only=False), entry=LISTED) is True


async def test_a_control_that_adds_a_tool_brings_its_own_yes():
    made = await world(by_server(), project_mode="or")
    made.parent = dataclasses.replace(
        made.parent, resource_acceptance={LAMPS: by_server(said(), said("lamps_switch", grants=["lamps:write"], read_only=False))})
    await made.put(made.parent)
    now = declared(grants=["lamps:write"], read_only=False)
    assert await door(made, now, tool="lamps_switch") is True
    assert await door(made, {**now, "grants": ["lamps:read"]}, tool="lamps_switch") == TOOL_ACCESS_CHANGED


async def test_the_short_card_has_it_only_for_the_ticked_tools_of_such_an_entry():
    both = by_server(said(), said("lamps_switch"))
    card = (await world(both)).person
    assert card.accepted_access == {LAMPS: {"lamps_list": both.operations["lamps_list"]}}
    assert dataclasses.replace(card, resource_acceptance={LAMPS: BY_CATALOG}).accepted_access == {}
    assert "accepted_access" not in card.to_dict() and "accepted_access" not in card.facts_dict()


async def test_a_record_from_before_is_read_whole_once_and_never_as_nothing_to_compare(monkeypatch):
    made = await world(by_server())
    encode = cache_module._encode_card

    def before(card, **more):
        record = cache_module.decode_cache_value(encode(card, **more))
        for part in ("check", "who"):
            if part in record:
                facts = unpack_cache_value(record[part])
                facts.pop("accepted_access")
                record[part] = cache_module.pack_cache_value(facts)
        return cache_module.encode_cache_value(record)

    monkeypatch.setattr(cache_module, "_encode_card", before)
    await made.put(made.parent, made.person)
    monkeypatch.setattr(cache_module, "_encode_card", encode)
    with pytest.raises(CardCacheUnusable):
        await made.cache.read_chain_in_current_run(PERSON, max_cards=9)
    with pytest.raises(CardRecordError):
        CheckedCard.from_mapping(made.person.facts_dict())
    assert await door(made, declared(read_only=False)) == TOOL_ACCESS_CHANGED
    assert await door(made, declared()) is True


ONLY_READS, WRITES = by_server(said(), said("lamps_switch")), by_server(said(read_only=False), said("lamps_switch"))


@pytest.mark.parametrize("own, project, now, answer", [
    (ONLY_READS, ONLY_READS, declared(), True),
    (ONLY_READS, ONLY_READS, declared(read_only=False), TOOL_ACCESS_CHANGED),
    (WRITES, ONLY_READS, declared(read_only=False), TOOL_ACCESS_CHANGED),        # the project's yes is missing
    (ONLY_READS, WRITES, declared(read_only=False), TOOL_ACCESS_CHANGED),        # the agent's Card's yes is missing
    (WRITES, WRITES, declared(read_only=False), True),
    (BY_CATALOG, ONLY_READS, declared(), True),                                  # an older Card under a bound project
    (BY_CATALOG, ONLY_READS, declared(read_only=False), TOOL_ACCESS_CHANGED),
    (ONLY_READS, BY_CATALOG, declared(), True),
])
async def test_a_tool_needs_the_projects_yes_too_and_the_gateway_reads_the_same(own, project, now, answer):
    made = await world(own, project=project)
    assert await door(made, now) == answer
    # The gateway shows the whole joined Card: a tool is in its list when this digest is the one the server says.
    whole = compose_resolved_control_hierarchy(made.person, (made.parent,)).effective_card
    assert whole.checked() == (await made.check()).effective_card
    read_only = now["read_only"]
    said_now = by_server(said(read_only=read_only)).operations["lamps_list"]
    accepted = whole.resource_acceptance[LAMPS]
    assert accepted_from_server(accepted.revision)
    assert (accepted.operations.get("lamps_list") == said_now) is (answer is True)


def test_a_card_without_any_record_names_its_tools_like_the_one_from_the_catalog():
    row = row_with_server_tools(_row(MARKED), [said(), said("lamps_switch")])
    chosen = {"row": row, "catalog_version": "v2", "selected_operations": ["lamps_list"], "selected_grants": RIGHTS}
    for accepted in (None, BY_CATALOG):
        state = resource_descriptor_state(accepted=accepted, **chosen)
        assert (state["status"], state["changed_operations"], state["changed_effect"]) == (
            "changed", ["lamps_list"], CHANGE_EFFECT_REVIEW)
    assert resource_descriptor_state(accepted=None, **{**chosen, "row": _row(LISTED)})["status"] == "unknown"


def test_a_tool_that_takes_files_since_is_named_apart_from_one_that_stands_still():
    def tool(recipients=("to",), **marks):
        return {**said(read_only=False), "_meta": tool_access_meta(
            service_id="lamps", service_label="Lamps", grants=["lamps:read"], accounts=USE, sends=True, recipients=list(recipients),
            not_given=["papers"], **marks)}

    def state(before):
        return resource_descriptor_state(
            accepted=by_server(before), row=row_with_server_tools(_row(MARKED), [tool(shown_files=["papers"])]), catalog_version="v2",
            selected_operations=["lamps_list"], selected_grants=RIGHTS)
    since = state(tool())
    assert since["files_need_yes"] == since["changed_operations"] == ["lamps_list"]
    assert "files_need_yes" not in state(tool(shown_files=["papers"]))
    other = state(tool(recipients=("to", "cc")))
    assert "files_need_yes" not in other and other["changed_operations"] == ["lamps_list"]


async def test_whoever_shows_or_saves_a_card_reads_what_the_server_says_now(monkeypatch):
    asked = []

    async def ask(resource):
        asked.append(resource)
        if answer is TimeoutError:
            await asyncio.sleep(1)
        if isinstance(answer, type):
            raise answer()
        return answer

    monkeypatch.setattr(automation_access, "SERVER_TOOLS_SECONDS", 0.01)

    async def row(entry, provider=ask):
        host = SimpleNamespace(_server_tools_provider=provider, _resource_overlay_provider=None)
        host._with_server_tools = lambda config: AutomationAccessService._with_server_tools(host, config)
        config = await AutomationAccessService._catalog_config(host, _catalog(entry))
        return config.card_selector_config(LAMPS)

    answer = [said()]
    assert [tool.name for tool in (await row(MARKED)).tools] == ["lamps_list"]
    answer = [said(), said("lamps_switch")]                      # nothing is kept from the time before
    assert [tool.name for tool in (await row(MARKED)).tools] == ["lamps_list", "lamps_switch"]
    for answer in (None, RuntimeError, TimeoutError):            # it can't be asked: no tool, and nothing accepted
        silent = await row(MARKED)
        assert silent.tools_from_server and silent.tools == ()
    assert (await row(MARKED, provider=None)).tools_from_server
    count = len(asked)
    assert (await row(LISTED)).tools and len(asked) == count     # an ordinary entry asks nobody


def test_a_yes_stays_good_when_the_tool_is_asked_about_only_and_ends_when_that_stops():
    from connection_hub.delegated_credentials.catalog.descriptors import same_server_access, server_tool_digest, yes_to_files

    def sealed(**marks):
        return server_tool_digest(name="post", service_id="wall", grants=["wall:post"], read_only=False, stricter_way=False,
                                  accounts=[{"provider_id": "wall", "claims": ["post"]}], marks={"sends": True, "recipients": ["to"], **marks})

    asked, files = {"asked_only": True}, {"not_given": ["papers"], "shown_files": ["papers"]}
    assert same_server_access(sealed(), sealed(**asked)) and same_server_access(sealed(), sealed(others_text=True, **asked))
    assert not same_server_access(sealed(**asked), sealed()), "it would open where nobody is asked"
    closed = {"not_given": ["papers"]}
    assert same_server_access(sealed(**closed), sealed(**files, **asked), ["papers"]) and not yes_to_files(sealed(**closed), sealed(**files, **asked))
    assert yes_to_files(sealed(**files), sealed(**files, **asked)) and same_server_access(sealed(**files), sealed(**files, **asked), ["papers"])
    assert sealed(asked_only=False) == sealed()
