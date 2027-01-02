# SPDX-License-Identifier: MIT

"""One agent takes over from another: its new Card is no wider than the old one's, and an old Card grounds only one."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.automation_access import (
    DELEGATED_SESSION_MAX_TTL_SECONDS, AutomationAccessService, oauth_card_kind, record_from_card,
)
from connection_hub.delegated_credentials.card_succession import (
    CardSuccessionRefused, PostgresCardSuccession, SucceedingCard, succeeding_selection,
)
from connection_hub.delegated_credentials.cards.model import CardAuthority, ControlCardBinding, NamedServiceSelection
from connection_hub.delegated_credentials.controls.effective import ControlCardMismatch
from connection_hub.delegated_credentials.controls.model import control_card_id_for_issuer, new_credentialless_card
from connection_hub.delegated_credentials.controls.project_mcp_family import ProjectFamilyPolicy

HERE, FURTHER = "work:project:here", "work:project:further"
HOLDER, OWNER, DOOR = "user:holder", "user:owner", "https://app.example.test/mcp"
PROFILE = {"resource_grants": {DOOR: ["app:use", "app:write"]},
           "resource_operations": {DOOR: ["plan.read", "plan.write", "mail.send"]}, "named_service_operations": {}}


# What the client says of an agent at its sign-in, and the kind of Card this registration gets: never written here by hand.
SIGN_IN = {"kdcube_credential_use": "multi_resource", "kdcube_authorization_profile": "worker"}
AGENT_KIND = oauth_card_kind({"client_metadata": SIGN_IN}, DOOR)


def control(*, issuer=FURTHER, operations=("plan.read", "plan.write", "mail.send")):
    seed = CardAuthority(
        access_id="seed", client_id="seed", grantor_subject=HOLDER, delegate_subject="caller", source="manual",
        card_kind="automation", resource_grants={DOOR: ("app:use", "app:write")}, resource_operations={DOOR: operations},
        named_service_operations=NamedServiceSelection.exact({}), identity_scope="grantor", expires_at=2000000000)
    return new_credentialless_card(
        grantor_subject=HOLDER, catalog_version="catalog",
        control_id=control_card_id_for_issuer("application", issuer, grantor_subject=HOLDER), issuer_ref=issuer,
        issuer_kind="application", initial_selection=seed, composition_mode="and", properties={}, now=1)


def agent(access_id, parent, *, owner=OWNER, operations=("plan.read", "plan.write", "mail.send"), kind=AGENT_KIND,
          machine="studio", session="new-session", scope="", source="oauth"):
    return CardAuthority(
        access_id=access_id, client_id=f"client-{access_id}", grantor_subject=owner, delegate_subject="agent",
        source=source, card_kind=kind, card_revision=3, resource_grants={DOOR: ("app:use", "app:write")},
        resource_operations={DOOR: operations}, named_service_operations=NamedServiceSelection.exact({}),
        identity_scope="grantor", created_at=1, expires_at=2000000000, scope_ref=scope,
        client_metadata={"client_metadata": {**SIGN_IN, "kdcube_machine_id": machine, "kdcube_agent_session_id": session}},
        control_card=ControlCardBinding(
            control_id=parent.access_id, issuer_ref=parent.issuer_ref, issuer_kind="application",
            control_revision=parent.card_revision, holder_subject=HOLDER))


class Hub:
    """The access service over its stored Cards; an ended Card isn't stored as active, as in the real store."""

    def __init__(self, **cards):
        self.first, self.further = control(issuer=HERE), control()
        self.cards = {"new": agent("new", self.first), "old": agent("old", self.further, session="old-session",
                                                                 scope=FURTHER), **cards}
        self.policies = []
        self.service = AutomationAccessService.__new__(AutomationAccessService)
        self.service._project_resource_families = ProjectFamilyPolicy.from_declaration([])
        self.service._load_record = self.service._load_for_call = self._load
        self.service._invocation_policies = self
        self.fixed_ends, self.service._store = {}, self

    async def _load(self, access_id, *, grantor_subject):
        for card in (*self.cards.values(), self.first, self.further):
            if card is not None and (card.access_id, card.grantor_subject) == (access_id, grantor_subject):
                return record_from_card(card)

    async def card_credentials_fixed_end(self, access_id):
        return self.fixed_ends.get(access_id)

    async def list_for_card(self, *, owner_subject, access_id):
        assert owner_subject == OWNER
        return [policy for policy in self.policies if policy.authority.access_id == access_id]

    def select(self, **changes):
        async def read(access_id):
            return await self.service.held_card(grantor_subject=OWNER, access_id=access_id)
        return asyncio.run(succeeding_selection(read, **{
            "owner_subject": OWNER, "project_ref": FURTHER, "proof_access_id": "new", "predecessor_access_id": "old",
            "machine": "studio", "runtime_session_id": "new-session", "resource": DOOR, "proposal": PROFILE, **changes}))

    def refused(self, **changes):
        with pytest.raises(CardSuccessionRefused) as refusal:
            self.select(**changes)
        return str(refusal.value)


def test_the_new_card_gets_the_profile_when_the_old_one_holds_all_of_it():
    assert Hub().select() == {
        "resource_grants": {DOOR: ["app:use", "app:write"]},
        "resource_operations": {DOOR: ["mail.send", "plan.read", "plan.write"]}, "named_service_operations": {},
        "account_scope": {}, "invocation_policies": {DOOR: dict.fromkeys(["mail.send", "plan.read", "plan.write"], "always")}}


def test_an_agent_on_a_persons_machine_and_a_hosted_one_can_take_over():
    assert AGENT_KIND == "automation"
    hub = Hub()
    hub.cards.update(new=agent("new", hub.first, kind="agent", source="agent"),
                     old=agent("old", hub.further, kind="agent", source="agent", session="old-session", scope=FURTHER))
    assert hub.select()["resource_grants"] == {DOOR: ["app:use", "app:write"]}


def test_a_right_the_old_card_lost_is_not_given():
    hub = Hub()
    hub.cards["old"] = agent("old", hub.further, operations=("plan.read", "admin.all"), scope=FURTHER)
    assert hub.select()["resource_operations"] == {DOOR: ["plan.read"]}, "its own Card is narrower now"
    hub = Hub()
    hub.further = control(operations=("mail.send",))
    assert hub.select()["resource_operations"] == {DOOR: ["mail.send"]}, "the project narrowed it since"
    hub.further = control(operations=("admin.all",))
    assert hub.refused() == "card_succession_nothing_to_give"


def test_an_operation_allowed_once_is_not_given_a_second_time():
    hub = Hub()

    def policy(operation, state):
        return SimpleNamespace(mode="once", state=state, authority=SimpleNamespace(
            access_id="old", surface="outer", resource=DOOR, operation=operation))
    hub.policies = [policy("plan.write", "active"), policy("mail.send", "consumed")]
    assert hub.select()["invocation_policies"] == {DOOR: {"plan.read": "always"}}


@pytest.mark.parametrize("change", [
    {"new": None}, {"new": {"owner": "user:other"}}, {"new": {"machine": "laptop"}}, {"new": {"session": "another"}},
    {"new": {"kind": "connector"}}, {"new": {"source": "manual"}},
])
def test_the_proof_is_an_active_card_of_this_agent_on_this_machine_and_of_the_same_person(change):
    hub = Hub()
    hub.cards["new"] = change["new"] and agent("new", hub.first, **change["new"])
    assert hub.refused() == "card_succession_proof_refused"


def test_the_ceiling_is_an_active_card_of_the_same_person_in_that_project():
    for change in (None, {"owner": "user:other"}, {"kind": "connector"}, {"source": "manual"}):
        hub = Hub()
        hub.cards["old"] = change and agent("old", hub.further, **change)
        assert hub.refused() == "card_succession_predecessor_refused", change
    hub = Hub()
    hub.cards["old"] = agent("old", hub.first)
    assert hub.refused() == "card_succession_predecessor_refused", "a Card of another project is no ground"
    hub.cards["old"] = agent("old", hub.further)
    assert hub.select()["resource_grants"], "its first project's Card carries no scope of its own"
    assert hub.refused(predecessor_access_id="new") == "card_succession_request_invalid"


def test_a_ceiling_that_cannot_be_read_gives_nothing():
    hub = Hub()
    hub.cards["old"] = agent("old", control(issuer=FURTHER))
    hub.further = control(issuer=HERE)
    with pytest.raises(ControlCardMismatch):
        hub.select()

    async def broken(*_, **__):
        raise RuntimeError("policy store")
    hub = Hub()
    hub.list_for_card = broken
    hub.service._invocation_policies = SimpleNamespace(list_for_card=broken)
    with pytest.raises(RuntimeError):
        hub.select()
    hub = Hub()
    hub.service._store = SimpleNamespace(card_credentials_fixed_end=broken)
    with pytest.raises(RuntimeError):
        hub.select()


def test_an_end_that_a_person_may_have_chosen_gives_nothing():
    hub, now = Hub(), int(time.time())
    for left in (-60, 60, DELEGATED_SESSION_MAX_TTL_SECONDS - 60):
        hub.fixed_ends = {"old": now + left}
        assert hub.refused() == "card_succession_predecessor_ends", left
    hub.fixed_ends = {"old": now + DELEGATED_SESSION_MAX_TTL_SECONDS + 60}
    assert hub.select()["resource_grants"], "later than a person can choose: the first end of its approval"
    hub.fixed_ends = {"new": now + 60}
    assert hub.select()["resource_grants"], "the proof is no ceiling"


def test_one_old_card_is_the_ground_for_one_new_card(create_pool):
    dsn = os.getenv("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("requires a disposable PostgreSQL database")

    async def check():
        pool = await create_pool(dsn)
        store = PostgresCardSuccession(pool=pool, tenant=f"succession_{uuid.uuid4().hex[:12]}", project="test")
        try:
            await store.ensure_schema()
            await store.ensure_schema()

            async def claim(receipt, *, old="old", proof="new", instead_of=""):
                return await store.claim(predecessor_access_id=old, proof_access_id=proof, receipt=receipt,
                                         instead_of=instead_of)

            async def lapse():
                await pool.execute(f"UPDATE {store._table} SET claimed_at=NOW() - INTERVAL '11 minutes'")

            won = await asyncio.gather(*(claim(f"r{n}", proof=f"new{n}") for n in range(8)))
            assert won.count(True) == 1, "two agents at once: one of them"
            winner = f"r{won.index(True)}"
            assert await store.held_by(predecessor_access_id="old") == winner
            assert await claim(winner, proof=f"new{won.index(True)}"), "the same decision again"

            assert await claim("a", old="second") and not await claim("b", old="second", instead_of="a")
            await lapse()
            assert not await claim("b", old="second"), "it must name the decision it takes over from"
            assert await claim("b", old="second", proof="another", instead_of="a"), "the first agent ended without a Card"
            assert not await claim("a", old="second", instead_of="a"), "and the first one is too late now"

            await store.given(predecessor_access_id="second", receipt="b")
            await lapse()
            assert not await claim("c", old="second", instead_of="b")
            assert await claim("b", old="second", proof="another")

            def gives(access_id):
                return SucceedingCard(access_id=access_id, project_ref=FURTHER, owner_subject=OWNER, machine="studio",
                                      runtime="claude-code", account_fingerprint="f" * 64)

            async def give(receipt, access_id, *, old="third", instead_of=""):
                return await store.claim(predecessor_access_id=old, proof_access_id="new", receipt=receipt,
                                         instead_of=instead_of, succeeding=gives(access_id))
            assert await give("d", "card-d")
            assert await store.given_card(access_id="card-d") is None, "only asked for, not approved"
            await lapse()
            assert await give("e", "card-e", instead_of="d")
            await store.given(predecessor_access_id="third", receipt="d")
            assert await store.given_card(access_id="card-e") is None, "a late word of the earlier decision gives nothing"
            await store.given(predecessor_access_id="third", receipt="e")
            assert await give("e", "card-other"), "the same decision again changes nothing"
            assert await store.given_card(access_id="card-e") == gives("card-e")
            assert await store.given_card(access_id="card-d") is await store.given_card(access_id="card-other") is None
            assert not await give("f", "card-e", old="fourth"), "one new Card has one predecessor"
            assert await store.held_by(predecessor_access_id="fourth") == "", "and the refusal takes nothing"
            assert await give("g", "card-g", old="fifth")
            await lapse()
            assert not await give("h", "card-g", old="sixth"), "also when the first request lapsed"
            assert await give("i", "card-g", old="fifth", instead_of="g"), "it may ask for the first one again"
            assert await store.given_card(access_id="old") is None
        finally:
            await pool.execute(f"DROP SCHEMA IF EXISTS {store._schema} CASCADE")
            await pool.close()
    asyncio.run(check())
