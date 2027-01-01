from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.cards.model import (
    CARD_KIND_AGENT, CARD_KIND_AUTOMATION, CARD_KIND_CONNECTOR, ControlCardBinding,
)
from connection_hub.delegated_credentials.automation_access import oauth_card_kind
from connection_hub.delegated_credentials.card_succession import _is_agents_card
from connection_hub.delegated_to_kdcube.models import ConnectedAccount
from hub_services import hub_service

_loan = hub_service("project_account_loan")
call_name = _loan.call_name
_use = hub_service("project_account_use")
LenderRole = _use.LenderRole
ProjectAccountDoor = _use.ProjectAccountDoor
ProjectAccountRefused = _use.ProjectAccountRefused
project_of = _use.project_of
same_account = _use.same_account
switched_on = _use.switched_on

A, B = "a" * 32, "b" * 32
READ, EDIT = "docs:read", "docs:write"
DOOR = "*/public/mcp/services*"
# What the client says about itself when an agent signs in on a person's machine: the kind comes from there, never by hand.
PB = {"kdcube_app_id": "board@1-0", "kdcube_credential_use": "multi_resource", "kdcube_authorization_profile": "worker"}
PB_KIND = oauth_card_kind({"client_metadata": PB}, "https://host/public/mcp/board")


def account(**changes):
    return replace(ConnectedAccount(account_id="acc-1", provider_id="google", external_subject="10042",
                                    email="team@library.example", claims=(READ, EDIT), credential_id="key-1",
                                    incarnation="first"), **changes)


class World:
    """Ana lets the library use two accounts, A for reading and B for writing. Ben's agent calls."""

    def __init__(self):
        self.listed = {"library"}
        self.loans = {one: {"loan_id": one, "project_ref": "library", "lender_subject": "ana", "provider_id": "google",
                            "account_id": number, "incarnation": "first", "rights": (right,), "rights_allowed": (right,),
                            "lender_term": "term-1", "ended_at": None, "end_reason": None}
                      for one, number, right in ((A, "acc-1", READ), (B, "acc-2", EDIT))}
        self.accounts = {"acc-1": account(), "acc-2": account(account_id="acc-2")}
        self.role = LenderRole(True, "term-1")
        self.card = self.card_of("library")
        self.control = SimpleNamespace(resource_grants={DOOR: (READ, EDIT)}, composition_mode="and", properties={})
        self.asks, self.choice = False, None
        self.rows, self.read_others, self.broken = [], [], set()

    @staticmethod
    def card_of(project, *, kind="application", card_kind=PB_KIND, source="oauth"):
        return SimpleNamespace(access_id="agent", card_kind=card_kind, source=source, grantor_subject="ben", properties={}, resource_grants={},
                               control_card=ControlCardBinding(control_id="c", issuer_ref=project, issuer_kind=kind))

    def answers(self, name):
        if name in self.broken:
            raise RuntimeError("team@library.example secret-key")

    async def read(self, *, project_ref, loan_id):
        self.answers("loans")
        loan = self.loans.get(loan_id)
        return dict(loan) if loan and loan["project_ref"] == project_ref else None

    async def open_in_project(self, project_ref):
        return [loan for loan in self.loans.values() if loan["project_ref"] == project_ref and not loan["ended_at"]]

    async def end(self, *, project_ref, loan_id, ended_by, reason):
        self.answers("end")
        self.loans[loan_id].update(ended_at="now", end_reason=reason)

    async def write(self, *, loan, refused="", letters=False, what="", **row):
        self.answers("trace")
        self.rows.append((loan["loan_id"], row["right"], refused))
        self.read_others += [(row["right"], what, *letters)] if letters else []

    async def asks_each_time(self, found, right):
        self.answers("policy")
        return self.asks

    async def chosen(self, card):
        self.answers("switch")
        return self.choice

    async def composition(self, access_id, client_id):
        self.answers("card")
        return self.card and SimpleNamespace(caller_card=self.card, control_card=self.control)

    async def lender_role(self, project_ref, subject, caller, *, agent_card):
        self.answers("role")
        assert (project_ref, subject, caller, agent_card) == ("library", "ana", "ben", self.card.access_id)
        return self.role

    async def account(self, subject, provider_id, account_id):
        self.answers("account")
        assert subject == "ana"   # never the agent's owner
        return self.accounts.get(account_id)

    def door(self, offered=None):
        return ProjectAccountDoor(loans=self, trace=self, composition=self.composition, lender_role=self.lender_role,
                                  account=self.account, claim_of=lambda provider, right: right,
                                  chosen=self.chosen, asks_each_time=self.asks_each_time, offered=offered,
                                  counts_for=self.listed.__contains__)

    def use(self, loan=A, claim=READ, offered=None, **changes):
        call = {"access_id": "card-ben", "client_id": "agent-ben", "account_id": call_name(loan),
                "provider_id": "google", "claim": claim, "operation": "object.get", **changes}
        return asyncio.run(self.door(offered).use(**call))

    def refuses(self, reason, retryable=False, **call):
        with pytest.raises(ProjectAccountRefused) as caught:
            self.use(**call)
        assert (caught.value.reason, caught.value.retryable) == (reason, retryable)
        assert "library.example" not in str(caught.value) and "secret" not in str(caught.value)


@pytest.fixture
def world():
    return World()


def test_an_agent_of_another_person_reads_through_the_lenders_account(world):
    used = world.use()
    assert (used.lender_subject, used.account_id, used.claim) == ("ana", "acc-1", READ)
    assert world.rows == [(A, READ, "")]


def test_one_account_for_reading_and_one_for_writing(world):
    assert world.use(B, EDIT).account_id == "acc-2"
    world.refuses("lender_must_allow", loan=A, claim=EDIT)
    world.loans[A]["rights_allowed"] = (READ, EDIT)
    world.refuses("project_account_right_not_given", loan=A, claim=EDIT)
    world.refuses("lender_must_allow", loan=A, claim="docs:delete")


def test_the_card_of_another_project_opens_nothing_and_learns_nothing(world):
    world.card, world.listed = world.card_of("choir"), {"library", "choir"}
    world.refuses("project_account_loan_not_found")
    assert world.rows == []
    world.card = world.card_of("library", kind="agent")
    world.refuses("agent_card_has_no_project")
    world.card.control_card = None
    world.refuses("agent_card_has_no_project")
    world.card = None
    world.refuses("agent_card_not_valid")


def test_a_call_without_an_agent_or_a_record_is_refused(world):
    for call in ({"access_id": ""}, {"client_id": ""}):
        world.refuses("project_account_needs_an_agent", **call)
    for name in ("", "acc-1", "pa_x"):
        world.refuses("project_account_loan_invalid", account_id=name)
    world.refuses("project_account_of_another_service", provider_id="slack")


def test_a_card_its_owner_limited_at_the_service_opens_nothing_there(world):
    world.card.resource_grants = {"board": ("work",)}   # it doesn't name the service: nothing was limited
    assert world.use().account_id == "acc-1"
    world.card.resource_grants = {DOOR: (EDIT,)}   # read at each call, so a limit set after the yes holds at once
    world.refuses("agent_card_is_limited")
    world.card.resource_grants = {DOOR: (READ,)}
    assert world.use().account_id == "acc-1"


def test_taking_the_last_right_away_is_noticed_before_the_card_is_saved(world):
    world.control.resource_grants, world.card.resource_grants = {DOOR: (READ, EDIT), "board": ("work",)}, {
        DOOR: (READ,), "board": ("work",)}
    loses = lambda grants: asyncio.run(world.door(frozenset({READ})).loses_a_service(
        access_id="card-ben", client_id="agent-ben", grants=grants))
    assert loses({"board": ["work"]}) and loses({DOOR: [], "board": ["work"]})
    assert not loses({DOOR: [EDIT]})      # one of two: the Card itself says so
    assert not loses({DOOR: [READ]})      # the board's own rights are no matter of these accounts
    world.card.resource_grants = {"board": ("work",)}
    assert not loses({})                  # it never named the service
    world.broken = {"card"}
    with pytest.raises(ProjectAccountRefused):
        loses({})


def test_only_a_listed_project_uses_accounts_and_the_list_is_read_at_each_call(world):
    assert world.use().account_id == "acc-1"
    world.listed = {"choir", "librar", "library/"}   # taken off between two calls; no part of a name counts
    world.refuses("project_accounts_off")
    choices = lambda: asyncio.run(world.door().choices(access_id="card-ben", client_id="agent-ben", right=READ))
    with pytest.raises(ProjectAccountRefused, match="project_accounts_off"):
        choices()
    assert world.loans[A]["ended_at"] is None        # nothing ended, so it works again when the project is back
    world.control.resource_grants, world.card.resource_grants = {DOOR: (READ,)}, {DOOR: (READ,)}
    assert asyncio.run(world.door().loses_a_service(   # a limit is kept there too: the project may be listed later
        access_id="card-ben", client_id="agent-ben", grants={}))
    world.listed = {"library"}
    assert world.use().account_id == "acc-1" and len(choices()) == 1


def test_a_no_said_before_the_project_is_listed_holds_when_it_is(world):
    world.listed, world.choice = {"choir"}, False
    world.refuses("project_accounts_off")
    world.listed = {"library"}
    world.refuses("project_accounts_off_for_this_agent")


def test_the_owner_switches_it_off_for_their_agent(world):
    world.choice = False
    world.refuses("project_accounts_off_for_this_agent")
    world.choice = None
    assert world.use().account_id == "acc-1"
    world.card.source = "manual"   # a Card a person made by hand is no agent's: it needs their yes
    world.refuses("project_accounts_off_for_this_agent")
    world.choice = True
    assert world.use().account_id == "acc-1"
    world.card.source, world.choice = "oauth", None
    world.broken = {"switch"}   # a choice that can't be read is not a yes
    world.refuses("agent_card_unavailable", retryable=True)
    assert project_of(SimpleNamespace()) == ""


@pytest.mark.parametrize("card_kind,source,on", [
    (PB_KIND, "oauth", True), (CARD_KIND_AGENT, "agent", True), (CARD_KIND_AUTOMATION, "manual", False),
    (CARD_KIND_CONNECTOR, "oauth", False), ("", "", False)])
def test_whose_card_is_an_agents_is_said_in_one_place(card_kind, source, on):
    assert switched_on(card_kind=card_kind, source=source, chosen=None) is on
    assert switched_on(card_kind=card_kind, source=source, chosen=True) is True
    assert switched_on(card_kind=card_kind, source=source, chosen=False) is False
    seen = _is_agents_card(SimpleNamespace(card_kind=card_kind, source=source))
    assert seen is on   # the rule an agent's successor is found by


def test_the_project_stays_the_upper_limit_and_a_question_for_each_call_refuses(world):
    world.asks = True
    world.refuses("project_account_asks_each_time")
    world.control.resource_grants = {DOOR: ("services:use",)}
    world.refuses("project_does_not_allow_this")


def test_a_lender_who_is_no_longer_admin_ends_it_and_it_does_not_come_back(world):
    world.role = LenderRole(False)
    world.refuses("lender_no_longer_admin")
    world.role = LenderRole(True, "term-1")
    world.refuses("project_account_loan_ended")


def test_admin_again_with_no_call_in_between_does_not_revive_it(world):
    world.role = LenderRole(True, "term-3")
    world.refuses("lender_no_longer_admin")
    assert world.loans[A]["end_reason"] == "lender_no_longer_admin"


def test_no_answer_is_a_no_and_ends_nothing(world, caplog):
    caplog.set_level(logging.DEBUG)
    for broken, reason in (("card", "agent_card_unavailable"), ("loans", "project_account_unavailable"),
                           ("policy", "agent_card_unavailable"), ("role", "lender_role_unavailable"), ("account", "project_account_unavailable"),
                           ("trace", "project_account_trace_unavailable")):
        world.broken = {broken}
        world.refuses(reason, retryable=True)
    world.broken, world.role = set(), LenderRole(True)
    world.refuses("lender_role_unavailable", retryable=True)
    assert world.loans[A]["ended_at"] is None
    assert "library.example" not in caplog.text and "secret-key" not in caplog.text


def test_the_account_must_be_the_one_that_was_chosen(world):
    world.accounts["acc-1"] = account(status="reconnect_required")
    world.refuses("lender_must_sign_in_again")
    world.accounts["acc-1"] = account(claims=())
    world.refuses("lender_must_allow_at_the_provider")
    world.accounts["acc-1"] = account(incarnation="second")   # signed in again, same fixed id
    assert world.use().account_id == "acc-1"
    held = world.accounts.pop("acc-1")   # a store that is away for a moment answers the same
    world.refuses("project_account_unavailable", retryable=True)
    assert world.loans[A]["ended_at"] is None
    world.accounts["acc-1"] = held
    assert world.use().account_id == "acc-1"
    world.accounts["acc-1"] = replace(held, external_subject=held.email, incarnation="third")   # an address may be somebody else's by now
    world.refuses("lender_must_allow_again")
    assert world.loans[A]["ended_at"] is None, "the row stays, and nothing gets through it"


def test_an_address_is_no_fixed_id():
    loan = {"account_id": "acc-1", "provider_id": "google", "incarnation": "first"}
    for subject in ("team@library.example", "TEAM@library.example", "other@library.example", ""):
        assert same_account(loan, account(external_subject=subject))
        assert not same_account(loan, account(external_subject=subject, incarnation="second"))
    assert not same_account(loan, account(account_id="acc-9"))
    assert not same_account({**loan, "incarnation": ""}, account(incarnation="", external_subject=""))


def test_every_decision_leaves_a_row_with_its_refusal(world):
    world.use()
    world.refuses("lender_must_allow", claim=EDIT)
    assert world.rows == [(A, READ, ""), (A, EDIT, "lender_must_allow")]


def test_what_others_wrote_is_kept_for_the_agent_that_read_it_and_writing_is_not(world):
    """Documents count like letters: what somebody wrote in one could make the agent send or post something."""
    world.use(loan=B, claim=EDIT)
    assert world.read_others == []
    world.use()
    assert world.read_others == [(READ, "text", "client:agent-ben")]


def test_a_pause_refuses_with_its_day_and_ends_nothing(world):
    world.role = LenderRole(True, "term-1", "2027-01-03")
    with pytest.raises(ProjectAccountRefused) as caught:
        world.use()
    assert (caught.value.reason, caught.value.paused_until) == ("project_account_paused", "2027-01-03")
    assert world.rows == [(A, READ, "project_account_paused")] and world.loans[A]["ended_at"] is None
    world.role = LenderRole(True, "term-1")
    assert world.use().account_id == "acc-1"


def test_a_suspended_agent_is_refused_and_no_yes_ends(world):
    world.role = LenderRole(True, "term-1", agent_suspended=True)
    world.refuses("agent_suspended")
    assert world.rows == [(A, READ, "agent_suspended")] and world.loans[A]["ended_at"] is None
    world.role = LenderRole(True, "term-1")
    assert world.use().account_id == "acc-1", "restored: as before, without a new yes"


@pytest.mark.parametrize("control", [{"composition_mode": "or"},
                                     {"properties": {"service_composition_modes": {"named_services": "or"}}}])
def test_a_control_that_widens_a_card_opens_no_account(world, control):
    vars(world.control).update(control)
    world.refuses("project_account_not_with_either_one")


def test_only_the_rights_that_are_offered_are_used(world):
    assert world.use(offered=frozenset({READ})).claim == READ
    world.refuses("project_account_right_not_offered", loan=B, claim=EDIT, offered=frozenset({READ}))
