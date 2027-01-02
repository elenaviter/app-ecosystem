"""Inside a project nobody is asked on the road of the named services, so nothing goes out to somebody there."""

from __future__ import annotations

import dataclasses
import time
from types import SimpleNamespace

import pytest

from connection_hub.authority_registry import CredentialEnvelope
from connection_hub.delegated_credentials.automation_access import AutomationAccessService, record_from_card
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_AGENT
from connection_hub.delegated_credentials.cards.model import CARD_STATE_ACTIVE, CardAuthority, ControlCardBinding, NamedServiceSelection
from connection_hub.delegated_credentials.catalog import check_view
from connection_hub.delegated_credentials.catalog.authorization import ActiveCatalogCapabilities
from connection_hub.delegated_credentials.catalog.descriptors import resource_row_digest
from connection_hub.delegated_credentials.catalog.models import CatalogDocument
from connection_hub.delegated_credentials.controls.attribution import ResolvedCardComposition
from connection_hub.delegated_credentials.controls.project_invitation import PROJECT_INVITATION_CONTROL_ISSUER_KIND
from connection_hub.delegated_credentials.controls.project_person import PROJECT_PERSON_CONTROL_ISSUER_KIND
from connection_hub.delegated_credentials.controls.project_person_composition import PROJECT_CONTROL_ISSUER_KIND
from connection_hub.delegated_credentials.oauth.config import oauth_delegated_config_from_connections
from connection_hub.delegated_credentials.project_decision import INSIDE_A_PROJECT, PROJECT_ISSUER_KIND, under_project
from connection_hub.delegated_credentials.project_identity_lifecycle import PROJECT_PERSON_MY_CARD_ISSUER_KIND
from connection_hub.named_service_admission import evaluate_managed_named_service, managed_catalog_operations, snapshot_from_grant

HERE = "https://app.example/services"
MARKS = {"object.action.send": {"sends": True}, "object.action.wall": {"publishes": True}, "object.action.keep": {"sends": False}}
LETTERS = ("object.search", "object.action.send", "object.action.wall", "object.action.keep", "object.action.new", "object.action", "object.upsert",
           "provider.about", "provider.operation")


def connections(marks):
    space = lambda names: {"tools": {"act": {"operations": {name: {"grants": ["paper:use"], **marks.get(name, {})} for name in names}}}}
    return {"delegated_credentials": {"oauth": {"resources": [{
        "resource": HERE, "grants": ["paper:use"], "tools": {"act": {"grants": ["paper:use"]}},
        "named_services": {"namespaces": {"letters": space(LETTERS), "notes": space(["object.action.write", "object.upsert"])}}}]}}}


def whole(marks):
    return ActiveCatalogCapabilities(CatalogDocument.build(connections(marks)))


def as_checked(marks):
    fields = check_view.check_view_fields(CatalogDocument.build(connections(marks)), redis_run_id="run")
    index = check_view.parse_index(fields[check_view.INDEX_FIELD], current_run_id="run")
    return ActiveCatalogCapabilities(check_view.CheckCatalog(index, {
        n: check_view.parse_row(index, n, fields[check_view.row_field(n)]) for n in index.positions_for([HERE])}))


def person():
    return SimpleNamespace(issuer_kind=PROJECT_ISSUER_KIND, control_card=None)


def composition(where):
    control = SimpleNamespace(issuer_kind="application", control_card=None)
    old, below = (SimpleNamespace(issuer_kind="project", control_card=above) for above in (None, control))
    under = lambda above, project=None: ResolvedCardComposition(caller_card=SimpleNamespace(control_card=above), effective_card=None,
                                                                control_card=above, project_control=project)
    return {"alone": lambda: under(None),
            "project": lambda: under(control, control),
            "project's Card is missing": lambda: ResolvedCardComposition(caller_card=SimpleNamespace(control_card=person()), effective_card=None),
            "a person's Control, the project above it": lambda: under(below, control),
            "a person's old Control that names no project": lambda: under(old)}[where]()


def caller(catalog, where):
    """Everything is ticked by hand on the Card, and the Cards above it allow it."""
    tree = connections({})["delegated_credentials"]["oauth"]["resources"][0]["named_services"]
    return snapshot_from_grant(
        catalog=catalog, resource=HERE, request_resource=HERE, outer_operation="act", card_composition=composition(where),
        credential=CredentialEnvelope(subject="integration:agent:erin"),
        grant_record={"registry_access_id": "a", "client_id": "agent", "grantor_subject": "erin", "card_revision": 1, "catalog_version": "v",
                      "resource_grants": {HERE: ["paper:use"]}, "named_services": tree})


def ask(snapshot, operation, namespace="letters"):
    return evaluate_managed_named_service(snapshot, namespace=namespace, operation=operation)


@pytest.mark.parametrize("form", [whole, as_checked])
@pytest.mark.parametrize("where", ["project", "project's Card is missing", "a person's Control, the project above it",
                                   "a person's old Control that names no project"])
def test_in_a_project_nothing_goes_out_and_reading_goes_on(form, where):
    agent = caller(form(MARKS), where)
    for operation in ("object.action.send", "object.action.wall", "object.action.new", "object.action", "object.upsert", "provider.operation"):
        answer = ask(agent, operation)
        assert not answer.allowed and answer.denial["error"]["code"] == "named_service_only_through_the_project", operation
        assert "the project's own services" in answer.denial["error"]["message"]
        assert answer.denial["ret"]["recovery"]["request_user_consent"] is False
    for operation in ("object.search", "object.action.keep", "provider.about"):
        assert ask(agent, operation).allowed, operation
    for operation in ("object.action.write", "object.upsert"):
        assert ask(agent, operation, "notes").allowed, "a service that writes to nobody is as before"
    assert managed_catalog_operations(agent) == {"letters": {"object.search", "object.action.keep", "provider.about"},
                                                 "notes": {"object.action.write", "object.upsert"}}


@pytest.mark.parametrize("form", [whole, as_checked])
def test_outside_a_project_all_is_as_before(form):
    agent = caller(form(MARKS), "alone")
    assert all(ask(agent, operation).allowed for operation in LETTERS)
    assert managed_catalog_operations(agent)["letters"] == set(LETTERS)


@pytest.mark.parametrize("where", ["alone", "project"])
def test_without_a_word_in_the_settings_nothing_changes(where):
    agent = caller(whole({}), where)
    assert all(ask(agent, operation).allowed for operation in LETTERS)


def test_a_typo_only_closes():
    agent = caller(whole({"object.action.send": {"sends": "yes"}, "object.action.wall": {"publishes": "no"}}), "project")
    assert not ask(agent, "object.action.send").allowed and not ask(agent, "object.action.wall").allowed


def test_a_word_ends_no_yes_from_before():
    row = lambda marks: oauth_delegated_config_from_connections(connections(marks)).resource_config(HERE)
    assert resource_row_digest(row(MARKS)) == resource_row_digest(row({}))


@pytest.mark.asyncio
@pytest.mark.parametrize("above", ["project", "somebody else"])
async def test_an_app_that_asks_with_the_number_of_a_card_hears_the_same(above):
    document = CatalogDocument.build(connections(MARKS)); tree = connections({})["delegated_credentials"]["oauth"]["resources"][0]["named_services"]

    async def active():
        return document

    binding = ControlCardBinding(control_id="control-1", issuer_ref="work:one", issuer_label="One", manage_url="", control_revision=1,
                                 issuer_kind=PROJECT_ISSUER_KIND if above == "project" else "agent-descriptor")
    caller = CardAuthority(
        access_id="a", client_id="agent", grantor_subject="erin", delegate_subject="integration:agent:erin", source="agent",
        card_kind=CARD_KIND_AGENT, card_revision=1, catalog_version=document.version, state=CARD_STATE_ACTIVE,
        resource_grants={HERE: ("paper:use",)}, resource_operations={HERE: ("act",)}, named_services=tree,
        named_service_operations=NamedServiceSelection.exact({HERE: {"letters": LETTERS}}), control_card=binding, expires_at=int(time.time()) + 600)
    control = dataclasses.replace(caller, access_id="control-1", control_card=None, issuer_kind=binding.issuer_kind, issuer_ref="work:one")
    service = AutomationAccessService(redis=None, tenant="t", project="p", catalog_resolver=SimpleNamespace(resolve_active=active),
                                      config=oauth_delegated_config_from_connections(document.connections), grant_store=object())

    async def load(access_id, **_):
        return record_from_card(caller)

    async def hierarchy(_record):
        return SimpleNamespace(effective_control_card=control, effective_card=caller)

    async def as_it_is(composition, *_):
        return composition.effective_card, None

    service._load_for_call = load
    service._load_record, service._control_hierarchy, service._narrow_for_turn = load, hierarchy, as_it_is

    async def asks(operation):
        return await service.agent_namespace_grant_state(grantor_subject="erin", client_id="agent", namespace="letters",
                                                         operation=operation, access_id="a")

    sent = await asks("object.action.send")
    assert (await asks("object.search"))["granted"] is True
    if above == "project":
        assert sent["granted"] is False and sent["not_granted"]["error"]["code"] == "named_service_only_through_the_project"
    else:
        assert sent["granted"] is True


def test_every_kind_of_card_made_inside_a_project_counts():
    """The words stand in ``project_decision`` a second time, for it is read by the modules that own them."""
    assert INSIDE_A_PROJECT == {PROJECT_CONTROL_ISSUER_KIND, PROJECT_PERSON_CONTROL_ISSUER_KIND, PROJECT_PERSON_MY_CARD_ISSUER_KIND,
                                PROJECT_INVITATION_CONTROL_ISSUER_KIND}
    for kind in INSIDE_A_PROJECT:
        above = SimpleNamespace(issuer_kind=kind, control_card=None)
        assert under_project(ResolvedCardComposition(caller_card=SimpleNamespace(control_card=above), effective_card=None)), kind
    for kind in ("", "person", "agent-descriptor", "kdcube_agent_descriptor"):
        above = SimpleNamespace(issuer_kind=kind, control_card=None)
        assert not under_project(ResolvedCardComposition(caller_card=SimpleNamespace(control_card=above), effective_card=None)), kind
