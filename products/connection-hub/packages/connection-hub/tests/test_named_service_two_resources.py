# SPDX-License-Identifier: MIT
"""One named-service namespace on two resources: each action is decided for the resource it was chosen for."""

from __future__ import annotations

import dataclasses
import itertools

import pytest

from connection_hub.delegated_credentials.cards.model import NamedServiceSelection
from connection_hub.delegated_credentials.catalog.authorization import (
    CAPABILITY_NAMED_SERVICE_OPERATION, ActiveCatalogCapabilities, CapabilityRequest, card_permits_capability,
)
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.controls.attribution import ResolvedCardComposition
from connection_hub.authority_registry import CredentialEnvelope
from connection_hub.delegated_credentials.named_service_policy import (
    configured_named_service_operations, merge_named_service_configs, named_service_policy_for_resource,
)
from connection_hub.named_service_admission import (
    evaluate_managed_named_service, managed_catalog_operations, snapshot_from_grant,
)

from test_control_hierarchy import OTHER, RESOURCE, binding, caller, control, resolve

OFFERED = {"namespaces": {"space": {"tools": {"call": {"operations": {"get": {}, "put": {}}}}}}}
CHOSEN = {RESOURCE: {"space": ["get"]}, OTHER: {"space": ["put"]}}


def _tree(selection, order=(RESOURCE, OTHER)):
    tree = {}
    for resource in order:
        tree = merge_named_service_configs(tree, named_service_policy_for_resource(
            named_services=OFFERED, resource=resource, selection=selection, grants=()))
    return tree


def _with(card, selection, **changes):
    return dataclasses.replace(card, named_services=_tree(selection),
                               named_service_operations=NamedServiceSelection.exact(selection), **changes)


def _snapshot(card, resource, *, tree=None):
    catalog = ActiveCatalogCapabilities(CatalogDocument.build({"delegated_credentials": {"oauth": {"resources": [
        {"resource": name, "grants": ["read"], "tools": {"inspect": {}}, "named_services": OFFERED}
        for name in (RESOURCE, OTHER)]}}}))
    return snapshot_from_grant(
        catalog=catalog, grant_record={"named_services": tree if tree is not None else card.named_services},
        credential=CredentialEnvelope(subject="x"), resource=resource, request_resource=resource,
        card_composition=ResolvedCardComposition(caller_card=card, control_card=None, effective_card=card))


def _allowed(card):
    """What the door, the list it shows and the refusal's explanation say, for each resource and action."""
    out = set()
    for resource, operation in itertools.product((RESOURCE, OTHER), ("get", "put")):
        snapshot = _snapshot(card, resource)
        door = evaluate_managed_named_service(snapshot, namespace="space", operation=operation).allowed
        assert door == (operation in managed_catalog_operations(snapshot).get("space", set()))
        assert door == card_permits_capability(card, CapabilityRequest(
            kind=CAPABILITY_NAMED_SERVICE_OPERATION, resource=resource, surface="named_service", namespace="space",
            operation=operation))
        if door:
            out.add((resource, operation))
    return out


@pytest.mark.parametrize("order", [(RESOURCE, OTHER), (OTHER, RESOURCE)])
def test_the_policies_of_two_resources_keep_the_operations_of_both(order):
    assert configured_named_service_operations(_tree(CHOSEN, order)) == {"space": {"get", "put"}}


def test_joining_keeps_what_each_level_had():
    first = {"title": "one", "namespaces": {"a:": {"label": "A", "tools": {"t": {"grants": ["x"], "operations": {"p": {"n": 1}}}}}}}
    second = {"title": "two", "more": 1, "namespaces": {
        "a:": {"tools": {"t": {"operations": {"p": {"m": 2}, "q": {}}}, "u": {}}}, "b": {"tools": {}}}}
    kept = repr((first, second))
    assert merge_named_service_configs(first, second) == {"title": "one", "more": 1, "namespaces": {
        "a:": {"label": "A", "tools": {"t": {"grants": ["x"], "operations": {"p": {"m": 2}, "q": {}}}, "u": {}}},
        "b": {"tools": {}}}}
    assert repr((first, second)) == kept


async def test_an_action_is_allowed_only_where_it_was_chosen_also_under_two_controls():
    parent = _with(control("parent", [RESOURCE, OTHER]), CHOSEN)
    child = _with(control("child", [RESOURCE, OTHER]), CHOSEN, control_card=binding(parent))
    for person, controls in (
        (_with(caller([RESOURCE, OTHER], parent), CHOSEN), {("owner", "parent"): parent}),
        (_with(caller([RESOURCE, OTHER], child), CHOSEN), {("owner", "parent"): parent, ("owner", "child"): child}),
    ):
        assert _allowed(person) == {(RESOURCE, "get"), (OTHER, "put")}
        effective = (await resolve(person, controls)).effective_card
        assert _allowed(effective) == {(RESOURCE, "get"), (OTHER, "put")}


def test_a_card_stored_before_with_the_last_policy_only_allows_nothing_it_did_not_choose():
    parent = control("parent", [RESOURCE, OTHER])
    stored = dataclasses.replace(
        _with(caller([RESOURCE, OTHER], parent), CHOSEN), named_services=_tree({OTHER: CHOSEN[OTHER]}, (OTHER,)))
    assert _allowed(stored) == {(OTHER, "put")}  # "get" comes back when the Card is saved again


def test_every_other_selection_is_decided_by_the_tree_as_before():
    parent = control("parent", [RESOURCE, OTHER])
    person = dataclasses.replace(caller([RESOURCE, OTHER], parent), named_services=OFFERED)
    for selection in (NamedServiceSelection.all(), NamedServiceSelection.unknown()):
        assert len(_allowed(dataclasses.replace(person, named_service_operations=selection))) == 4
    one = NamedServiceSelection.exact({"https://*.example.test/mcp": {"Space:": ["get"]}})
    assert _allowed(dataclasses.replace(person, named_service_operations=one)) == {(RESOURCE, "get"), (OTHER, "get")}
