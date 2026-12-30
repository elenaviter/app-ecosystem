# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Only the Card's owner adds or widens a connected account on it; whoever else may edit the Card takes away."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from connection_hub.card_save_codes import CARD_SAVE_CODES
from connection_hub.delegated_credentials.cards import participant_card_version
from connection_hub.delegated_credentials.controls.effective import compose_card_authority_selection
from connection_hub.delegated_credentials.owner_only_accounts import (
    ACCOUNT_OWNER_ONLY, account_owner_only_refusal, widens_accounts,
)
from test_account_scope_policy import _card, _control

READ, SEND = "mail:read", "mail:send"
HELD = {"mail": {"team": [READ, SEND]}, "docs": {"team": [READ]}}

WIDER = {
    "another account": {"mail": {"team": [READ], "private": [READ]}},
    "an account of another service": {"chat": {"private": [READ]}},
    "the account swapped": {"mail": {"private": [READ, SEND]}},
    "one taken away, one added": {"docs": {"private": [READ]}},
    "a right more": {"docs": {"team": [READ, SEND]}},
    "a right swapped": {"docs": {"team": [SEND]}},
    "every account": {"mail": {"*": [READ]}},
    "every right": {"mail": {"team": ["*"]}},
    "no rights named, which means every right": {"mail": {"team": []}},
    "the old list form, which means every right": {"mail": ["team"]},
}
NARROWER = {
    "unchanged": HELD,
    "a right less": {"mail": {"team": [READ]}, "docs": {"team": [READ]}},
    "an account less": {"docs": {"team": [READ]}},
    "none left": {},
}


def refusal(before, after, actor="another-admin"):
    return account_owner_only_refusal(original=SimpleNamespace(grantor_subject="owner", account_scope=before),
                                      account_scope=after, actor_subject=actor)


@pytest.mark.parametrize("after", WIDER.values(), ids=WIDER)
def test_somebody_else_adds_and_widens_nothing(after):
    assert refusal(HELD, after) == ACCOUNT_OWNER_ONLY
    assert refusal({}, after) == ACCOUNT_OWNER_ONLY
    assert refusal(HELD, after, actor="") == ACCOUNT_OWNER_ONLY, "an unknown person is not the owner"
    assert refusal(HELD, after, actor="owner") is None


@pytest.mark.parametrize("after", NARROWER.values(), ids=NARROWER)
def test_somebody_else_may_take_away(after):
    assert refusal(HELD, after) is None


def test_every_account_and_every_right_cover_a_named_one():
    assert not widens_accounts({"mail": {"*": [READ]}}, {"mail": {"team": [READ]}})
    assert widens_accounts({"mail": {"*": [READ]}}, {"mail": {"team": [READ, SEND]}})
    assert not widens_accounts({"mail": {"team": ["*"]}}, {"mail": {"team": [SEND]}})
    assert widens_accounts({"mail": {"*": [READ], "team": [SEND]}}, {"mail": {"team": [READ]}}), "team couldn't read"


def test_taking_away_an_entry_that_holds_less_than_every_account_widens():
    before = {"mail": {"*": [READ, SEND], "private": [READ]}}
    assert widens_accounts(before, {"mail": {"*": [READ, SEND]}})
    assert refusal(before, {"mail": {"*": [READ, SEND]}}) == ACCOUNT_OWNER_ONLY
    assert not widens_accounts(before, {"mail": {"*": [READ]}})
    assert not widens_accounts(before, {"mail": {"private": [READ]}})
    assert not widens_accounts(before, {})


def test_an_either_one_control_adds_accounts_only_to_its_own_owners_cards():
    card = _card(account_scope={"docs": {"account-1": [READ]}})
    adds = dict(composition_mode="or")
    own = dataclasses.replace(_control(card, **adds), account_scope={"mail": {"private": [READ]}})
    others = dataclasses.replace(own, grantor_subject="somebody-else")

    assert compose_card_authority_selection(card, own).account_scope == {
        "docs": {"account-1": (READ,)}, "mail": {"private": (READ,)}}
    assert compose_card_authority_selection(card, others).account_scope == {"docs": {"account-1": (READ,)}}


def test_a_control_that_only_limits_gives_no_account_and_one_that_adds_does():
    private = {"mail": {"private": [READ]}}

    def control(mode, scope, *, after, after_mode=None):
        original = SimpleNamespace(grantor_subject="owner", card_kind="control", composition_mode=mode, account_scope=scope)
        return account_owner_only_refusal(original=original, account_scope=after, actor_subject="another-admin",
                                          composition_mode=after_mode)

    assert control("and", {}, after=private) is None
    assert control("or", {}, after=private) == ACCOUNT_OWNER_ONLY
    assert control("and", private, after=private, after_mode="or") == ACCOUNT_OWNER_ONLY, "switched to adding"
    assert control("or", private, after=private, after_mode="or") is None, "nothing new"
    assert control("or", private, after={}) is None


def test_the_refusal_is_named_to_the_person():
    assert ACCOUNT_OWNER_ONLY in CARD_SAVE_CODES
    assert ACCOUNT_OWNER_ONLY in participant_card_version._NAMED_PLANNER_REFUSALS


@pytest.mark.asyncio
async def test_a_direct_save_through_the_project_takes_away_and_adds_nothing():
    from connection_hub.delegated_credentials.project_agent_card_access import AgentCardDecision, ProjectAgentCardAccess
    from test_card_profile_lever import USER, _worker_card
    from test_oauth_dcr_client_independence import DECLARED_RESOURCE, GRANTOR

    service, _, card = await _worker_card()
    selection = dict(resource_grants={DECLARED_RESOURCE: ["work:observe"]},
                     resource_operations={DECLARED_RESOURCE: ["project.plan.item"]})
    given = await service.update_access(USER, access_id=card.access_id, account_scope=HELD, **selection)
    assert given["ok"] is True, given
    assert set(given["access"]["account_scope"]) == {"mail", "docs"}, "the owner gives"

    class Port:
        async def authorize_agent_card(self, *, access_id, project_ref, action):
            return AgentCardDecision(allowed=True, via="project_admin", grantor_subject=GRANTOR, access_id=access_id,
                                     project_ref=project_ref, action=action)

    path = ProjectAgentCardAccess(service, Port())
    admin = {"user_id": "second-admin", "roles": ["kdcube:role:registered"]}
    where = dict(access_id=card.access_id, project_ref="urn:project:one")
    for name, wider in WIDER.items():
        refused = await path.update(admin, account_scope=wider, **where, **selection)
        assert (refused["ok"], refused["error"], refused["status"]) == (False, ACCOUNT_OWNER_ONLY, 403), name

    left_out = await path.update(admin, **where, **selection)
    assert left_out["access"]["account_scope"] == given["access"]["account_scope"], "an edit that names no account keeps them"
    more = await path.add_operations(admin, operations=["worker.heartbeat"], **where)
    assert more["access"]["account_scope"] == given["access"]["account_scope"], "an added operation brings no account"
    less = await path.update(admin, account_scope={"docs": {"team": [READ]}}, **where, **selection)
    assert less["ok"] is True and set(less["access"]["account_scope"]) == {"docs"}


@pytest.mark.asyncio
async def test_another_person_adds_no_account_to_somebodys_own_card():
    from service_foundation.coordination.durable_decision_log import DecisionRefused
    from test_existing_card_selection_plan import ACTOR, TARGET, _Host, _cards, _propose

    _, _, card = _cards()
    assert card.grantor_subject == TARGET != ACTOR, "the person is the owner"
    grants = {"resource_grants": {"service-a": ["work:admin"]}}
    with pytest.raises(DecisionRefused) as refused:
        await _propose(_Host(), card, {**grants, "account_scope": {"mail": {"private": [READ]}}})
    assert ACCOUNT_OWNER_ONLY in str(refused.value.code if hasattr(refused.value, "code") else refused.value)
    held = dataclasses.replace(card, account_scope={"mail": {"team": (READ,)}})
    left = await _propose(_Host(), held, {**grants, "account_scope": {}})
    assert not left["member"]["candidate"].get("account_scope")
