"""W1165: deleting a project revokes every resident Card that names it, under the host's project.delete decision.

A resident Card is the OAuth automation Card a machine's relay got from a project admin's device approval, to
serve one project's PM Center. No field the Hub vouches for names its project, so the project host names it from
its own record, and the Hub retires only a Card that is exactly a resident Card: OAuth, automation, no Control,
no scope, and every resource it holds declaring the ``resident`` profile.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.card_lifecycle_plan import PROJECT_RETIREMENT_PROVENANCE
from connection_hub.delegated_credentials.cards.card_group import validate_group_candidate
from connection_hub.delegated_credentials.cards.lifecycle_plan_operation import UPDATE_STEPS
from connection_hub.delegated_credentials.cards.model import CARD_STATE_ACTIVE, CARD_STATE_REVOKED, CardAuthority
from connection_hub.delegated_credentials.cards.service import replace_state
from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.delegated_credentials.project_authorization import PROJECT_DELETE
from test_w578_card_lifecycle_plan import CREATOR, PROJECT, REQUEST, _authorization, _Host, _p, plan_card_lifecycle

GRANTOR = "admin-who-approved"
BOARD = "problem-board"
OTHER_SERVICE = "mail"


def _resident(**changes) -> CardAuthority:
    value = CardAuthority(
        access_id="aut_resident", client_id="dcr-client-1", grantor_subject=GRANTOR, delegate_subject="dcr-client-1",
        source="oauth", card_kind="automation", label="studio · Problem Board resident · " + PROJECT,
        card_revision=3, catalog_version="catalog-v1", state=CARD_STATE_ACTIVE,
        resource_grants={BOARD: ("work:read",)},
        client_metadata={"kdcube_authorization_profile": "resident", "kdcube_project_ref": PROJECT})
    return dataclasses.replace(value, **changes)


class _CatalogHost(_Host):
    """The W578 host, with catalog rows: the board declares the resident profile, another service does not."""

    def __init__(self, *authorities: CardAuthority) -> None:
        super().__init__(*authorities)
        self.rows = {
            BOARD: SimpleNamespace(resource=BOARD, authorization_profiles=(
                SimpleNamespace(name="worker"), SimpleNamespace(name="Resident"))),
            OTHER_SERVICE: SimpleNamespace(resource=OTHER_SERVICE, authorization_profiles=(
                SimpleNamespace(name="worker"),)),
        }

    async def _catalog_config(self, active, *, owner_subject):
        return {"owner": owner_subject}

    def _configured_resource(self, key, *, config):
        return self.rows.get(key)


def _retire(card: CardAuthority, **changes) -> dict:
    value = {"kind": "retire_resident_card", "target_subject": PROJECT, "access_id": card.access_id,
             "subject_hash": subject_hash_for(card.grantor_subject), "original_revision": 0}
    value.update(changes)
    return value


async def _plan(host, updates, **auth):
    return await plan_card_lifecycle(host, project_ref=PROJECT, creations=[], updates=updates,
                                     actor_subject=CREATOR, actor_kind="caller", request_id=REQUEST,
                                     authorization=_authorization([], updates, **auth))


def test_a_resident_card_is_retired_only_by_the_project_delete_operation():
    assert UPDATE_STEPS["retire_resident_card"] == PROJECT_DELETE == UPDATE_STEPS["retire_project_control"]


@pytest.mark.asyncio
async def test_the_resident_card_is_revoked_with_only_its_state_and_an_audit_changing():
    card = _resident()
    host = _CatalogHost(card)
    result = await _plan(host, [_retire(card)])
    assert result["ok"] is True, result
    [member] = result["plan"]["candidate_value"]["cards"]
    assert member["access_id"] == card.access_id and member["action"] == "revoke"
    after = CardAuthority.from_mapping(member["candidate"])
    assert after.state == CARD_STATE_REVOKED and after.card_revision == card.card_revision + 1
    audit = member["candidate"]["provenance"][PROJECT_RETIREMENT_PROVENANCE]
    assert audit["project_ref"] == PROJECT and audit["actor_subject"] == CREATOR and audit["request_id"] == REQUEST
    for field in ("resource_grants", "grantor_subject", "client_id", "card_kind", "client_metadata"):
        assert getattr(after, field) == getattr(card, field)
    validate_group_candidate(result["plan"]["candidate_value"], reads=result["plan"]["reads"])
    assert host.writes == 0


@pytest.mark.asyncio
async def test_it_is_fenced_at_the_recorded_revision_when_one_is_given():
    card = _resident()
    host = _CatalogHost(card)
    assert (await _plan(host, [_retire(card, original_revision=card.card_revision)]))["ok"] is True
    stale = await _plan(host, [_retire(card, original_revision=card.card_revision + 1)])
    assert stale["error"] == "card_plan_original_revision_changed"


@pytest.mark.asyncio
async def test_a_card_reaching_a_service_without_the_resident_profile_is_never_retired():
    card = _resident(resource_grants={BOARD: ("work:read",), OTHER_SERVICE: ("mail:send",)})
    result = await _plan(_CatalogHost(card), [_retire(card)])
    assert result["ok"] is False and result["error"] == "resident_card_not_exact"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"card_kind": "agent"},
    {"source": "manual"},
    {"client_metadata": {"kdcube_authorization_profile": "worker"}},
    {"client_metadata": {}},
    {"resource_grants": {}},
    {"resource_grants": {"unknown-resource": ("x",)}},
])
async def test_anything_that_is_not_exactly_a_resident_card_is_refused(changes):
    card = _resident(**changes)
    result = await _plan(_CatalogHost(card), [_retire(card)])
    assert result["ok"] is False and result["error"] == "resident_card_not_exact"


@pytest.mark.asyncio
async def test_the_project_control_is_never_retired_as_a_resident_card():
    p = _p()
    result = await _plan(_CatalogHost(p), [_retire(p)])
    assert result["ok"] is False and result["error"] == "resident_card_not_exact"


@pytest.mark.asyncio
async def test_the_target_must_be_the_project_itself_and_no_parent_is_named():
    card = _resident()
    host = _CatalogHost(card)
    for changes in ({"target_subject": "another-project"}, {"parent": {"access_id": "x", "holder_subject": "y"}}):
        result = await _plan(host, [_retire(card, **changes)])
        assert result == {"ok": False, "error": "card_plan_update_invalid", "status": 400}


@pytest.mark.asyncio
async def test_a_card_named_with_another_grantor_is_not_found():
    card = _resident()
    result = await _plan(_CatalogHost(card), [_retire(card, subject_hash=subject_hash_for("someone-else"))])
    assert result["ok"] is False and result["error"] == "card_plan_update_target_absent"


@pytest.mark.asyncio
async def test_a_card_already_revoked_any_way_is_already_applied():
    # A replay of this retirement, and a Card its person revoked in Connection Hub, both hold no access: neither
    # blocks the retirement, and neither is written again.
    card = _resident()
    revoked = replace_state(card, CARD_STATE_REVOKED)
    stamped = dataclasses.replace(revoked, provenance={
        PROJECT_RETIREMENT_PROVENANCE: {"schema": "connection-hub.project-retirement.v1", "project_ref": PROJECT,
                                        "actor_subject": CREATOR, "request_id": REQUEST, "at": 1}})
    for ended in (stamped, revoked):
        assert await _plan(_CatalogHost(ended), [_retire(ended)]) == {
            "ok": False, "error": "card_plan_already_applied", "status": 409}


@pytest.mark.asyncio
async def test_a_card_its_person_revoked_does_not_hold_back_the_others():
    ended = replace_state(_resident(), CARD_STATE_REVOKED)
    live = _resident(access_id="aut_resident_2", client_id="dcr-client-2", delegate_subject="dcr-client-2")
    result = await _plan(_CatalogHost(ended, live), [_retire(ended), _retire(live)])
    assert result["ok"] is True, result
    assert [member["access_id"] for member in result["plan"]["candidate_value"]["cards"]] == ["aut_resident_2"]


@pytest.mark.asyncio
async def test_p_then_the_resident_cards_retire_in_one_plan():
    from connection_hub.delegated_credentials.project_authorization import ProjectControlLocator

    p = _p()
    first, second = _resident(), _resident(access_id="aut_resident_2", client_id="dcr-client-2",
                                           delegate_subject="dcr-client-2")
    host = _CatalogHost(p, first, second)
    updates = [{"kind": "retire_project_control", "target_subject": PROJECT, "access_id": p.access_id,
                "subject_hash": subject_hash_for(p.grantor_subject), "original_revision": p.card_revision},
               _retire(first), _retire(second)]
    locator = ProjectControlLocator(control_id=p.access_id, holder_subject=p.grantor_subject)
    result = await _plan(host, updates, locator_overrides={f"update:{index}": locator for index in range(3)})
    assert result["ok"] is True, result
    assert [member["access_id"] for member in result["plan"]["candidate_value"]["cards"]] == [
        p.access_id, first.access_id, second.access_id]
    assert all(CardAuthority.from_mapping(member["candidate"]).state == CARD_STATE_REVOKED
               for member in result["plan"]["candidate_value"]["cards"])
