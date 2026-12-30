"""An entry whose server says its tools: read once, checked at the door, never wider than before."""

from __future__ import annotations

import pytest

from connection_hub.authority_registry import CredentialEnvelope
from connection_hub.delegated_credentials.cards.model import NamedServiceSelection
from connection_hub.delegated_credentials.catalog.authorization import ActiveCatalogCapabilities
from connection_hub.delegated_credentials.catalog.check_view import _row_mapping
from connection_hub.delegated_credentials.catalog.descriptors import (
    CHANGE_EFFECT_REVIEW,
    CHANGE_EFFECT_SUSPENDED,
    next_resource_acceptance,
    resource_descriptor_state,
    resource_row_digest,
    row_acceptance,
)
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.catalog.reconcile import reconcile_selection
from connection_hub.delegated_credentials.catalog.server_tools import row_with_server_tools
from connection_hub.delegated_credentials.oauth.config import _parse_resources
from connection_hub.delegated_credentials.oauth.surface_policy import (
    authorize_credential_boundary,
    authorize_mcp_capabilities,
    managed_mcp_auth_policy,
)
from connection_hub.mcp_tool_access import tool_access_meta

LAMPS = "https://app.example/mcp/lamps"
RIGHTS = {"lamps_list": ["lamps:read"], "lamps_switch": ["lamps:write"], "lamps_sell": ["lamps:sell"]}
LISTED = {"resource": LAMPS, "tools": {name: {"grants": grants} for name, grants in RIGHTS.items()}}
MARKED = {"resource": LAMPS, "grants": ["lamps:read", "lamps:write", "lamps:sell"], "tools_from_server": True}
OPEN = {"resource": LAMPS, "tools_from_server": True}


def _said(name, *, grants=None, claims=("lamps:use",), read_only=False, **tool):
    return {
        "name": name, "title": name, "description": "A lamp", "annotations": {"readOnlyHint": read_only},
        "_meta": tool_access_meta(
            service_id="lamps", service_label="Lamps", grants=RIGHTS[name] if grants is None else grants,
            accounts=[{"provider_id": "lamps", "claims": list(claims)}]),
        **tool,
    }


def _catalog(entry):
    return CatalogDocument.build({"delegated_credentials": {"oauth": {"resources": [entry]}}})


def _row(entry):
    return _parse_resources([entry])[0]


def _call(entry, tool, *, held, ticked, declared=RIGHTS, selected=True):
    catalog = ActiveCatalogCapabilities(_catalog(entry))
    record = {"registry_access_id": "access-1", "card_revision": 1, "catalog_version": "v", "operations": list(ticked)}
    boundary = authorize_credential_boundary(
        authority_id="delegated_client", required_roles=(), required_permissions=(), user_roles=("user",),
        user_permissions=held, grant_record=record, request_resource=LAMPS, catalog=catalog,
        public_base="https://host.example",
        envelope=CredentialEnvelope(
            credential_kind="delegated_client_access", issuer_authority_id="delegated_client",
            subject="integration:cli:user-1", attrs={"resource_grants": {LAMPS: list(held)}, "scopes": list(held)}))
    decision = authorize_mcp_capabilities(
        boundary=boundary, catalog=catalog, grant_record=record, request_resource=LAMPS, user_roles=("user",),
        user_permissions=held, tool_calls=[(1, tool)],
        policy=managed_mcp_auth_policy({
            "mode": "managed", "authority_id": "delegated_client", "selected_tool_grants": selected,
            "tools": {name: {"grants": grants} for name, grants in declared.items()}}))
    return decision.allowed, decision.denial.reason if decision.denial else ""


def test_each_card_gets_the_same_answer_before_and_after_the_mark():
    names = list(RIGHTS)
    helds = (["lamps:read"], ["lamps:write"], ["lamps:read", "lamps:write"], ["lamps:read", "lamps:write", "lamps:sell"])
    allowed = 0
    for held in helds:  # a Control that took a right away leaves the card's tick and a smaller ``held``
        for ticked in ([], names[:1], names[:2], names):
            for tool in names:
                before = _call(LISTED, tool, held=held, ticked=ticked)
                assert _call(MARKED, tool, held=held, ticked=ticked) == before
                assert _call(OPEN, tool, held=held, ticked=ticked) == before
                allowed += before[0]
    assert allowed == 3 + 2 + 5 + 6


def test_a_right_that_was_taken_away_keeps_the_ticked_tool_closed():
    assert _call(MARKED, "lamps_switch", held=["lamps:read"], ticked=["lamps_switch"]) == (False, "capability_not_granted")


def test_a_tool_the_server_does_not_say_is_refused():
    everything = ["lamps:read", "lamps:write", "lamps:sell"]
    refused = (False, "tool_not_allowed")
    assert _call(MARKED, "lamps_burn", held=everything, ticked=["lamps_burn"]) == refused
    assert _call(MARKED, "lamps_list", held=everything, ticked=["lamps_list"], declared={}) == refused


def test_the_tick_is_asked_even_where_the_endpoint_does_not_ask_for_it():
    assert _call(LISTED, "lamps_list", held=["lamps:read"], ticked=[], selected=False)[0] is True
    assert _call(MARKED, "lamps_list", held=["lamps:read"], ticked=[], selected=False)[0] is False


def test_a_new_tool_of_the_server_appears_without_a_line_of_ours_and_unticked():
    before = row_with_server_tools(_row(OPEN), [_said("lamps_list")])
    after = row_with_server_tools(_row(OPEN), [_said("lamps_list"), _said("lamps_switch")])
    accepted = row_acceptance(before, catalog_version="v1")
    state = resource_descriptor_state(
        accepted=accepted, row=after, catalog_version="v1", selected_operations=["lamps_list"],
        selected_grants=["lamps:read"])
    assert [tool.name for tool in after.tools] == ["lamps_list", "lamps_switch"]
    assert after.access["lamps_switch"].service_label == "Lamps"
    assert (state["added_operations"], state["added_claims"]) == (["lamps_switch"], ["lamps:write"])
    assert state["changed_operations"] == state["removed_operations"] == []
    new = {**RIGHTS, "lamps_dim": ["lamps:dim"]}
    assert _call(OPEN, "lamps_dim", held=["lamps:read"], ticked=["lamps_list"], declared=new)[0] is False
    assert _call(OPEN, "lamps_dim", held=["lamps:dim"], ticked=["lamps_dim"], declared=new)[0] is True


def test_what_is_silent_unreadable_twice_or_beyond_the_entry_is_not_offered():
    silent = {"name": "lamps_list"}
    unknown = _said("lamps_list")
    unknown["_meta"]["kdcube.tech/access"]["only_on_mondays"] = True
    for tools in ([silent], [unknown], ["lamps_list"], [_said("lamps_list"), _said("lamps_list")]):
        assert row_with_server_tools(_row(OPEN), tools).tools == ()
    narrow = {**MARKED, "grants": ["lamps:read"]}
    row = row_with_server_tools(_row(narrow), [_said("lamps_list"), _said("lamps_switch")])
    assert [tool.name for tool in row.tools] == ["lamps_list"] and row.grants == ("lamps:read",)


def test_a_yes_holds_for_the_access_it_was_given_for():
    row = row_with_server_tools(_row(OPEN), [_said("lamps_list")])
    accepted = {LAMPS: row_acceptance(row, catalog_version="v1")}

    def state(tool):
        now = row_with_server_tools(_row(OPEN), [tool])
        return now, resource_descriptor_state(
            accepted=accepted[LAMPS], row=now, catalog_version="v2", selected_operations=["lamps_list"],
            selected_grants=["lamps:read"])

    assert state(_said("lamps_list", title="Other words", description="More words"))[1]["status"] == "current"
    for changed in (_said("lamps_list", claims=("lamps:use", "lamps:all")), _said("lamps_list", grants=["lamps:sell"]),
                    _said("lamps_list", read_only=True)):
        now, seen = state(changed)
        assert (seen["changed_operations"], seen["changed_effect"]) == (["lamps_list"], CHANGE_EFFECT_SUSPENDED)
        kept = next_resource_acceptance(
            resources=[LAMPS], row_for=lambda _r: now, catalog_version="v2",
            selected_operations={LAMPS: ["lamps_list"]}, previous=accepted)
        assert kept[LAMPS].operations == accepted[LAMPS].operations  # an ordinary save is no new yes
        given = next_resource_acceptance(
            resources=[LAMPS], row_for=lambda _r: now, catalog_version="v2",
            selected_operations={LAMPS: ["lamps_list"]}, previous=accepted,
            accepted_operations={LAMPS: ["lamps_list"]})
        assert given[LAMPS].operations == dict(now.operation_digests)



def _says(tool, *words):
    tool["_meta"]["kdcube.tech/access"].update({word: True for word in words})
    return tool


@pytest.mark.parametrize("words", [("others_text",), ("publishes",), ("publishes", "others_text")])
def test_a_tool_that_only_says_it_is_stricter_is_not_shown_as_suspended(words):
    before = row_with_server_tools(_row(OPEN), [_said("lamps_list"), _said("lamps_switch")])
    now = row_with_server_tools(_row(OPEN), [_says(_said("lamps_list"), *words), _says(_said("lamps_switch"), *words)])
    accepted = row_acceptance(before, catalog_version="v1")
    assert before.descriptor_digest != now.descriptor_digest
    chosen = {"catalog_version": "v2", "selected_operations": ["lamps_list"], "selected_grants": ["lamps:read"]}

    def state(given, row):
        seen = resource_descriptor_state(accepted=given, row=row, **chosen)
        return seen["status"], seen["changed_operations"]

    assert state(accepted, now) == ("current", [])

    # Another access beside the new words, of the ticked tool or of one that isn't ticked: still named.
    other = _says(_said("lamps_list", claims=("lamps:use", "lamps:all")), *words)
    assert state(accepted, row_with_server_tools(_row(OPEN), [other, _said("lamps_switch")])) == ("changed", ["lamps_list"])
    other = _says(_said("lamps_switch", read_only=True), *words)
    assert state(accepted, row_with_server_tools(_row(OPEN), [_says(_said("lamps_list"), *words), other])) == ("changed", [])
    # A yes given while the server said it ends when the server stops saying it.
    assert state(row_acceptance(now, catalog_version="v2"), before) == ("changed", ["lamps_list"])

    # An ordinary save in between is no new yes, and changes nothing of what the Card's page shows, before or after a way back.
    kept = next_resource_acceptance(
        resources=[LAMPS], row_for=lambda _r: now, catalog_version="v2", selected_operations={LAMPS: ["lamps_list"]},
        previous={LAMPS: accepted})[LAMPS]
    assert kept.operations["lamps_list"] == accepted.operations["lamps_list"]
    assert state(kept, now) == ("current", [])
    assert state(kept, before)[1] == []


def test_a_card_from_before_the_mark_loses_nothing_and_names_what_it_never_bound():
    listed, marked = _row(LISTED), _row(MARKED)
    before = row_acceptance(listed, catalog_version="v1")
    chosen = {"accepted": before, "catalog_version": "v2", "selected_operations": ["lamps_list"],
              "selected_grants": ["lamps:read"]}
    asked = row_with_server_tools(marked, [_said(name) for name in RIGHTS])
    assert resource_descriptor_state(row=marked, **chosen)["status"] == "current"  # the server wasn't asked
    state = resource_descriptor_state(row=asked, **chosen)
    assert (state["status"], state["changed_operations"], state["changed_effect"]) == (
        "changed", ["lamps_list"], CHANGE_EFFECT_REVIEW)
    # The first save with the server's answer at hand binds the Card, and then nothing is left to name.
    bound = next_resource_acceptance(
        resources=[LAMPS], row_for=lambda _r: asked, catalog_version="v2",
        selected_operations={LAMPS: ["lamps_list"]}, previous={LAMPS: before})
    assert bound[LAMPS].operations == dict(asked.operation_digests)
    assert resource_descriptor_state(row=asked, **{**chosen, "accepted": bound[LAMPS]})["status"] == "current"
    assert next_resource_acceptance(
        resources=[LAMPS], row_for=lambda _r: marked, catalog_version="v2",
        selected_operations={LAMPS: ["lamps_list"]}, previous={LAMPS: before}) == {LAMPS: before}
    kept = reconcile_selection(
        resource_grants={LAMPS: ["lamps:read"]}, resource_operations={LAMPS: ["lamps_list"]},
        named_service_operations=NamedServiceSelection.none(), active=_catalog(MARKED))
    assert kept.resource_operations == {LAMPS: ["lamps_list"]} and not kept.pruned_outer_operations


def test_the_mark_travels_with_the_entry_and_changes_no_other():
    assert _parse_resources([_row_mapping(_row(MARKED))])[0].tools_from_server is True
    assert _row({**MARKED, "tools": {"by_hand": {"grants": ["lamps:read"]}}}).tools == ()
    assert _row({**LISTED, "tools_from_server": "yes"}).tools_from_server is False
    assert row_with_server_tools(_row(LISTED), [_said("lamps_list")]) == _row(LISTED)
    assert resource_row_digest(_row(MARKED)) != resource_row_digest(_row({**MARKED, "tools_from_server": False}))
