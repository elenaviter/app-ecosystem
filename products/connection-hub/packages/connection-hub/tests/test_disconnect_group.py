"""An account disconnect is ONE Card group transaction; the account goes only after its COMMIT.

On the real Card store, the real Hub participant and coordinator, the real
effect applier with the ``account_delete`` target over a locked account store,
and the S1 account fence. The decision store is the package's in-memory one.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from service_foundation.coordination.durable_decision_log import Coordinator

from connection_hub.delegated_credentials.automation_access import AutomationAccessService
from connection_hub.delegated_credentials.cards import account_fence as fence
from connection_hub.delegated_credentials.cards import transaction_store as tx
from connection_hub.delegated_credentials.cards.card_participant import (
    PARTICIPANT, DecisionStorePort, HubCardParticipant, LocalCardIntentSource,
)
from connection_hub.delegated_credentials.controls.snapshot import (
    CONTROL_SNAPSHOT_MODE_EXACT, CONTROL_SNAPSHOT_PROPERTY, CONTROL_SNAPSHOT_SCHEMA, CONTROL_SNAPSHOT_STATE_EXACT,
)
from connection_hub.delegated_credentials.cards.effect_targets import compose_card_effects
from connection_hub.delegated_credentials.cards.model import CREDENTIALLESS_CARD_SOURCE, CardAuthority, CardCredentialHandles, ControlCardBinding
from test_card_participant import _Store, _Verifier
from test_card_service import SUBJECT_HASH
from test_card_transaction_store import _setup
from test_account_incarnation import GRANTOR as _UNUSED, _AccountLocks  # noqa: F401
from test_account_store import _MemoryUserConfiguration
from connection_hub.delegated_to_kdcube.models import ConnectedAccount
from connection_hub.delegated_to_kdcube.store import DelegatedToKdcubeStore

PROVIDER, ACCOUNT = "google", "acct-1"


class _Persistence:
    def __init__(self, store, service):
        self.store, self.card_service = store, service

    async def load(self, access_id, *, subject_hash):
        current = await self.store.read_current_authority(subject_hash=subject_hash, access_id=access_id)
        return None if current is None else (current[1], CardCredentialHandles(access_id=access_id))

    async def list_active(self, *, subject_hash, now=None):
        cards = []
        for access_id in await self.store.list_card_ids(subject_hash=subject_hash):
            current = await self.store.read_current_authority(subject_hash=subject_hash, access_id=access_id)
            if current is not None:
                cards.append(current[1])
        return cards


class _Grants:
    async def set_card_credentials_expiry(self, *a, **k):
        return "applied"


def _written_as_before(monkeypatch):
    """What is written now lacks a field that Cards got later: read again and written as today, its checksum would be another one."""
    whole = CardAuthority.to_dict
    monkeypatch.setattr(CardAuthority, "to_dict", lambda card: {
        name: value for name, value in whole(card).items() if name != "entry_resource"})


async def _world(tmp_path, *, bound=False, before=None):
    store, service, card, _ = await _setup(tmp_path)
    grantor = card.grantor_subject
    decisions = _Store()
    tx.bind_transaction_decisions(store, DecisionStorePort(decisions))
    accounts = DelegatedToKdcubeStore(user_id=grantor, backend=_MemoryUserConfiguration(),
                                      account_lock=_AccountLocks())
    compose_card_effects(card_service=service, card_store=store, grant_store=_Grants(), policies=None,
                         accounts_for=lambda subject: accounts if subject == grantor else None)
    intents = LocalCardIntentSource(store)
    hub = HubCardParticipant(service=service, store=store, intents=intents, decisions=decisions)
    host = object.__new__(AutomationAccessService)
    host._persistence = _Persistence(store, service)
    host._caller_writers = None
    host._issuers = SimpleNamespace(is_managed=lambda kind: kind == "project")
    host.bind_card_coordinator(Coordinator(decisions, {PARTICIPANT: hub}, _Verifier()),
                               intents=intents, decisions=decisions)
    host.bind_account_stores(lambda subject: accounts if subject == grantor else None)
    binding = replace(card, card_revision=card.card_revision + 1,
                      account_scope={PROVIDER: {ACCOUNT: ("mail.read",)}},
                      control_card=(ControlCardBinding(control_id="c-1", issuer_ref="work:project:one",
                                                       issuer_kind="project", control_revision=1)
                                    if bound else None))
    with pytest.MonkeyPatch.context() as then:
        if before is not None:
            before(then)
        await service.commit(binding, subject_hash=SUBJECT_HASH, expected_revision=card.card_revision)
    connected = await accounts.upsert_account(ConnectedAccount(account_id=ACCOUNT, provider_id=PROVIDER,
                                                               claims=("mail.read",)))
    return host, store, decisions, accounts, binding, connected, grantor


async def _current(store, card):
    return (await store.read_current_authority(subject_hash=SUBJECT_HASH, access_id=card.access_id))[1]


@pytest.mark.asyncio
async def test_the_disconnect_prunes_every_binding_and_deletes_the_account_under_one_decision(tmp_path):
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path)
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER,
                                                          account_id=ACCOUNT)
    assert result["ok"] is True and result["removed"] is True and result["bindings_cleared_grants"] == [card.access_id]
    assert decisions.decisions == ["committed"]
    assert PROVIDER not in (await _current(store, card)).account_scope
    assert await accounts.get_account(ACCOUNT) is None
    # The fence and the incarnation hold are gone once the group finished.
    assert not (fence._dir(store, PROVIDER, ACCOUNT) / "fence.json").exists()
    assert await accounts._prop(accounts.account_delete_hold_key(ACCOUNT)) is None
    reconnected = await accounts.upsert_account(ConnectedAccount(account_id=ACCOUNT, provider_id=PROVIDER))
    assert reconnected.incarnation != connected.incarnation


@pytest.mark.asyncio
async def test_a_card_written_by_an_earlier_version_loses_the_account_too(tmp_path):
    host, store, decisions, accounts, card, _, grantor = await _world(tmp_path, before=_written_as_before)
    pointer, read = await store.read_current_authority(subject_hash=SUBJECT_HASH, access_id=card.access_id)
    assert read.content_hash() != pointer.content_hash, "else this Card isn't one from before"
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER, account_id=ACCOUNT)
    assert result["ok"] is True and result["removed"] is True, result
    assert PROVIDER not in (await _current(store, card)).account_scope
    assert await accounts.get_account(ACCOUNT) is None


@pytest.mark.asyncio
async def test_a_disconnect_that_could_not_be_undone_is_undone_by_recovery_and_then_works(tmp_path, monkeypatch):
    """What an earlier version left: the disconnect is decided as aborted, and nobody could finish that."""
    host, store, decisions, accounts, card, _, grantor = await _world(tmp_path, before=_written_as_before)
    with monkeypatch.context() as earlier:
        async def another(**names):
            read = await store.read_revision(**names)
            return read, read.content_hash()   # as it was compared then

        earlier.setattr(store, "read_revision_as_written", another)
        result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER, account_id=ACCOUNT)
    assert result["error"] == "card_transaction_pending" and decisions.decisions == ["aborted"]
    assert (fence._dir(store, PROVIDER, ACCOUNT) / "fence.json").exists(), "the account is still held"
    await host._card_coordinator[0].finish(_transaction_id(decisions))   # recovery
    assert not (fence._dir(store, PROVIDER, ACCOUNT) / "fence.json").exists()
    assert (await _current(store, card)).account_scope == card.account_scope and await accounts.get_account(ACCOUNT) is not None
    begin = decisions.begin   # each disconnect has its own transaction; this store would give both the same
    monkeypatch.setattr(decisions, "begin", lambda draft, **_: begin(draft, transaction_id="7" * 64))
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER, account_id=ACCOUNT)
    assert result["ok"] is True and result["removed"] is True, result
    assert await accounts.get_account(ACCOUNT) is None


@pytest.mark.asyncio
async def test_a_control_bound_binding_refuses_the_whole_disconnect_and_changes_nothing(tmp_path):
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path, bound=True)
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER,
                                                          account_id=ACCOUNT)
    assert result["error"] == "card_transactions_direct_write_refused" and result["removed"] is False
    assert result["held_by"] == [card.label], "its owner hears where"
    assert result["held"] == [{"name": card.label, "access_id": card.access_id, "kind": "connection", "any_account": False,
                               "by": "other", "issuer_ref": "work:project:one"}]
    assert decisions.decisions == [] and await accounts.get_account(ACCOUNT) is not None
    assert (await _current(store, card)).account_scope == card.account_scope


@pytest.mark.asyncio
async def test_a_binding_added_while_the_fence_is_taken_aborts_retryably(tmp_path, monkeypatch):
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path)
    real = host._account_binding_members
    calls = []

    async def members(*args):
        calls.append(1)
        found = await real(*args)
        if len(calls) == 2:  # the re-list after the fence sees a changed set
            return found + found
        return found

    monkeypatch.setattr(host, "_account_binding_members", members)
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER,
                                                          account_id=ACCOUNT)
    assert result == {"ok": False, "error": "account_binding_not_pruned", "reason": "card_account_binding_changed",
                      "removed": False, "retryable": True, "status": 409}
    assert decisions.decisions == ["aborted"] and await accounts.get_account(ACCOUNT) is not None
    assert not (fence._dir(store, PROVIDER, ACCOUNT) / "fence.json").exists()  # the ABORT released it


@pytest.mark.asyncio
async def test_a_reconnect_after_the_plan_moves_the_incarnation_and_the_stage_aborts(tmp_path, monkeypatch):
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path)
    real = host._persistence.card_service.reserve_accounts

    async def reserve_then_reconnect(accounts_, *, transaction_id):
        await real(accounts_, transaction_id=transaction_id)
        await accounts.upsert_account(ConnectedAccount(account_id=ACCOUNT, provider_id=PROVIDER))

    monkeypatch.setattr(host._persistence.card_service, "reserve_accounts", reserve_then_reconnect)
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER,
                                                          account_id=ACCOUNT)
    assert result["removed"] is False and result["retryable"] is True and decisions.decisions == ["aborted"]
    assert await accounts.get_account(ACCOUNT) is not None  # the reconnection survives
    assert (await _current(store, card)).account_scope == card.account_scope


@pytest.mark.asyncio
async def test_without_card_transactions_the_caller_keeps_its_ordered_path(tmp_path):
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path)
    del host._card_coordinator
    assert await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER,
                                                        account_id=ACCOUNT) is None
    assert decisions.decisions == [] and await accounts.get_account(ACCOUNT) is not None


@pytest.mark.asyncio
async def test_no_binding_card_takes_the_effects_only_transaction_not_the_ordered_path(tmp_path):
    """A disconnect with no bindings uses the same durable decision as other effects-only requests."""
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path)
    other = await accounts.upsert_account(ConnectedAccount(account_id="acct-2", provider_id=PROVIDER))
    assert other.incarnation
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER,
                                                          account_id="acct-2")
    assert result["removed"] is True and result["bindings_cleared"] == 0
    assert decisions.decisions == ["committed"] and await accounts.get_account("acct-2") is None


def _transaction_id(decisions):
    return next(iter(decisions.rows.values())).transaction_id


@pytest.mark.asyncio
async def test_a_crash_after_commit_before_the_deletion_answers_pending_and_recovery_finishes(tmp_path, monkeypatch):
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path)
    real = accounts.disconnect_incarnation
    failures = []

    async def failing_once(*args, **kwargs):
        if not failures:
            failures.append(1)
            raise RuntimeError("account store unreachable")
        return await real(*args, **kwargs)

    monkeypatch.setattr(accounts, "disconnect_incarnation", failing_once)
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER,
                                                          account_id=ACCOUNT)
    assert result == {"ok": False, "error": "card_transaction_pending", "removed": False, "retryable": True,
                      "status": 503}
    assert decisions.decisions == ["committed"] and await accounts.get_account(ACCOUNT) is not None
    # COMMIT is recorded and the deletion is not: the fence still refuses every new binding.
    with pytest.raises(fence.AccountFenceRefused, match="card_account_reserved"):
        await fence.mark_binding(store, [(PROVIDER, ACCOUNT)], mark_id="direct-x", kind="direct",
                                 subject_hash=SUBJECT_HASH, access_id="another-card")
    coordinator = host._card_coordinator[0]
    await coordinator.finish(_transaction_id(decisions))  # recovery
    assert await accounts.get_account(ACCOUNT) is None
    assert not (fence._dir(store, PROVIDER, ACCOUNT) / "fence.json").exists()


@pytest.mark.asyncio
async def test_a_crash_after_the_deletion_before_the_fence_release_finishes_on_replay(tmp_path, monkeypatch):
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path)
    service = host._persistence.card_service
    real = service.release_accounts
    failures = []

    async def failing_once(transaction_id):
        if not failures:
            failures.append(1)
            raise RuntimeError("process died before the release")
        return await real(transaction_id)

    monkeypatch.setattr(service, "release_accounts", failing_once)
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER,
                                                          account_id=ACCOUNT)
    assert result["removed"] is False and result["error"] == "card_transaction_pending"
    assert await accounts.get_account(ACCOUNT) is None  # the deletion was applied and pinned
    assert (fence._dir(store, PROVIDER, ACCOUNT) / "fence.json").exists()  # still fenced
    later = await accounts.upsert_account(ConnectedAccount(account_id=ACCOUNT, provider_id=PROVIDER))
    coordinator = host._card_coordinator[0]
    await coordinator.finish(_transaction_id(decisions))  # recovery replays: pinned outcome, then release
    assert not (fence._dir(store, PROVIDER, ACCOUNT) / "fence.json").exists()
    assert (await accounts.get_account(ACCOUNT)).incarnation == later.incarnation  # the reconnection survives


@pytest.mark.asyncio
async def test_a_failure_recording_the_intent_aborts_with_a_finite_answer(tmp_path, monkeypatch):
    """A begun transaction whose intent was not recorded is aborted, not left."""
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path)
    intents = host._card_coordinator[1]

    async def failing(intent):
        raise RuntimeError("intent store unavailable")

    monkeypatch.setattr(intents, "record", failing)
    result = await host.disconnect_account_in_transaction(grantor_subject=grantor, provider_id=PROVIDER,
                                                          account_id=ACCOUNT)
    assert result["removed"] is False and result["retryable"] is True and result["status"] == 503
    assert decisions.decisions == ["aborted"] and await accounts.get_account(ACCOUNT) is not None
    assert not (fence._dir(store, PROVIDER, ACCOUNT) / "fence.json").exists()


# ── The person looked at the list and confirmed it ──


async def _limited(tmp_path, *, scope=None, issuer="application", managed=False, ref="limit:one"):
    """The person's Card under a Control that they or the project hold; both may name the account."""
    host, store, decisions, accounts, card, connected, grantor = await _world(tmp_path)
    service = host._persistence.card_service
    control = replace(card, access_id="c-1", label="My limit", source=CREDENTIALLESS_CARD_SOURCE, delegate_subject="", expires_at=0,
                      issuer_kind=issuer, issuer_ref=ref, card_revision=1, client_id="",
                      account_scope={PROVIDER: {ACCOUNT: ("mail.read",)}} if scope is None else scope,
                      properties={CONTROL_SNAPSHOT_PROPERTY: {
                          "schema": CONTROL_SNAPSHOT_SCHEMA, "mode": CONTROL_SNAPSHOT_MODE_EXACT,
                          "state": CONTROL_SNAPSHOT_STATE_EXACT, "basis_catalog_version": "1"}})
    await service.commit(control, subject_hash=SUBJECT_HASH, expected_revision=0)
    bound = replace(card, card_revision=card.card_revision + 1, label="CLI", control_card=ControlCardBinding(
        control_id="c-1", issuer_ref=control.issuer_ref, issuer_kind=issuer, control_revision=1))
    await service.commit(bound, subject_hash=SUBJECT_HASH, expected_revision=card.card_revision)
    host._issuers = SimpleNamespace(is_managed=lambda kind: kind == "somebody")
    host._managed_project_control = lambda **_: managed
    names = {"grantor_subject": grantor, "provider_id": PROVIDER, "account_id": ACCOUNT}
    return host, store, decisions, accounts, bound, control, names


@pytest.mark.asyncio
async def test_with_the_confirmed_list_the_account_leaves_a_limited_card_and_the_persons_own_limit(tmp_path):
    host, store, decisions, accounts, card, control, names = await _limited(tmp_path)
    look = await host.account_uses(**names)
    assert look["used_by"] == ["CLI", "My limit"] and look["connections"] == 2
    assert (await host.disconnect_account_in_transaction(**names))["held_by"] == ["CLI", "My limit"], "without the list as before"
    assert await host.account_disconnect_refusal(**names, uses=look["uses"]) is None
    result = await host.disconnect_account_in_transaction(**names, uses=look["uses"])
    assert result["removed"] is True and decisions.decisions == ["committed"] and await accounts.get_account(ACCOUNT) is None
    for before in (card, control):
        after = await _current(store, before)
        assert after.account_scope == {} and after.card_revision == before.card_revision + 1
        assert replace(after, account_scope=before.account_scope, card_revision=before.card_revision) == before, "nothing else"


@pytest.mark.asyncio
async def test_a_limit_that_does_not_name_it_is_held_as_it_was_read(tmp_path):
    host, store, decisions, accounts, card, control, names = await _limited(tmp_path, scope={}, issuer="somebody")
    look = await host.account_uses(**names)
    assert look["used_by"] == ["CLI"]
    reads = await host._controls_above([(card, card)])
    assert reads == ({"subject_hash": SUBJECT_HASH, "access_id": "c-1", "revision": 1},)
    assert (await host.disconnect_account_in_transaction(**names, uses=look["uses"]))["removed"] is True
    assert await _current(store, control) == control


@pytest.mark.asyncio
async def test_another_list_than_the_confirmed_one_asks_again_and_changes_nothing(tmp_path):
    host, store, decisions, accounts, card, control, names = await _limited(tmp_path)
    result = await host.disconnect_account_in_transaction(**names, uses="0" * 64)
    assert result["error"] == "account_uses_changed" and result["used_by"] == ["CLI", "My limit"]
    assert result["uses"] == (await host.account_uses(**names))["uses"]
    assert decisions.decisions == [] and await accounts.get_account(ACCOUNT) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("scope, more, where", [
    ({PROVIDER: {ACCOUNT: ("mail.read",)}}, {"issuer": "somebody"}, {"by": "other", "any_account": False}),
    ({PROVIDER: {ACCOUNT: ("mail.read",)}}, {"issuer": "kdcube_agent_descriptor"}, {"by": "program", "any_account": False}),
    ({PROVIDER: {ACCOUNT: ("mail.read",)}}, {"managed": True}, {"by": "other", "any_account": False}),
    ({PROVIDER: {ACCOUNT: ("mail.read",)}}, {"managed": True, "ref": "work:project:one"},
     {"by": "other", "any_account": False, "issuer_ref": "work:project:one"}),
    ({PROVIDER: {ACCOUNT: ("mail.read",)}, "*": {"*": ("mail.send",)}}, {}, {"by": "person", "any_account": True}),
    ({PROVIDER: {ACCOUNT: ("mail.read",), "*": ("mail.send",)}}, {}, {"by": "person", "any_account": True})])
async def test_a_limit_of_somebody_else_or_for_all_accounts_keeps_it_and_says_where_it_is_changed(tmp_path, scope, more, where):
    host, store, decisions, accounts, card, control, names = await _limited(tmp_path, scope=scope, **more)
    uses = (await host.account_uses(**names))["uses"]
    result = await host.disconnect_account_in_transaction(**names, uses=uses)
    assert result["error"] == "card_transactions_direct_write_refused" and result["held_by"] == ["My limit"]
    assert result["held"] == [{"name": "My limit", "access_id": "c-1", "kind": "limit", "issuer_ref": "limit:one", **where}]
    assert decisions.decisions == [] and await _current(store, card) == card and await _current(store, control) == control


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["first", "commit", "never"])
async def test_who_governs_the_binding_is_asked_and_told(tmp_path, monkeypatch, when):
    from connection_hub.delegated_credentials import automation_access as module
    host, store, decisions, accounts, card, control, names = await _limited(tmp_path, scope={})
    told = []

    async def gate():
        if when == "commit":
            raise module.CallerWriteRefused("not_now")

    async def enlisted(candidate, *, expected_revision, caller_write):
        assert (candidate.access_id, expected_revision, caller_write.action, caller_write.actor_subject) == (
            card.access_id, card.card_revision, "prune", names["grantor_subject"])
        if when == "first":
            raise module.CallerWriteRefused("not_yours")
        return gate, SimpleNamespace(change_digest=module.change_digest(candidate.to_dict()))

    async def outcome(_registry, request, *, state, card_revision):
        told.append(state)

    monkeypatch.setattr(host, "_enlisted_gate", enlisted, raising=False)
    monkeypatch.setattr(module, "caller_write_outcome", outcome)
    result = await host.disconnect_account_in_transaction(**names, uses=(await host.account_uses(**names))["uses"])
    if when == "never":
        assert result["removed"] is True and told == ["committed"]
        return
    assert result["removed"] is False and await accounts.get_account(ACCOUNT) is not None and await _current(store, card) == card
    assert told == ([] if when == "first" else ["refused"])
    assert result.get("held_by") == (["CLI"] if when == "first" else None)
    if when == "first":
        assert result["held"] == [{"name": "CLI", "access_id": card.access_id, "kind": "connection", "any_account": False, "by": "person",
                                   "issuer_ref": "limit:one"}]


@pytest.mark.asyncio
async def test_one_press_removes_an_account_that_two_projects_use_and_a_new_link_asks_again(tmp_path):
    """A link counts in the confirmed list, isn't named, and is left to whoever ends it, its own Card too."""
    host, store, decisions, accounts, card, control, names = await _limited(tmp_path)
    service, links = host._persistence.card_service, ("connection-hub-loan:1", "connection-hub-loan:2")
    lent = [replace(card, access_id=f"loan-{n}", client_id=link, label="Loan", control_card=None, card_revision=1)
            for n, link in enumerate(links, 1)]
    await service.commit(lent[0], subject_hash=SUBJECT_HASH, expected_revision=0)
    earlier = await host.account_uses(**names, links=links[:1])
    await service.commit(lent[1], subject_hash=SUBJECT_HASH, expected_revision=0)
    refused = await host.disconnect_account_in_transaction(**names, uses=earlier["uses"], links=links)
    assert refused["error"] == "account_uses_changed" and decisions.decisions == []
    look = await host.account_uses(**names, links=links)
    assert (await host.account_uses(**names, links=(*links, "connection-hub-loan:3")))["uses"] != look["uses"], "also one without a Card"
    await service.commit(replace(lent[1], account_scope={}, card_revision=2), subject_hash=SUBJECT_HASH, expected_revision=1)
    assert (await host.account_uses(**names, links=links))["uses"] == look["uses"], "a link's Card comes and goes, the link is the same"
    await service.commit(replace(lent[1], card_revision=3), subject_hash=SUBJECT_HASH, expected_revision=2)
    lent[1] = replace(lent[1], card_revision=3)
    assert look == {key: refused[key] for key in look} and look["used_by"] == ["CLI", "My limit"] and look["connections"] == 2
    assert await host.account_disconnect_refusal(**names, uses=look["uses"], links=links) is None
    result = await host.disconnect_account_in_transaction(**names, uses=look["uses"], links=links)
    assert result["removed"] is True and await accounts.get_account(ACCOUNT) is None
    assert [await _current(store, one) for one in lent] == lent, "their record ends them"


@pytest.mark.asyncio
async def test_a_link_nobody_named_is_a_card_like_any_other(tmp_path):
    host, store, decisions, accounts, card, control, names = await _limited(tmp_path)
    look = await host.account_uses(**names)
    await host._persistence.card_service.commit(
        replace(card, access_id="loan-3", client_id="connection-hub-loan:3", label="Loan", control_card=None, card_revision=1),
        subject_hash=SUBJECT_HASH, expected_revision=0)
    result = await host.disconnect_account_in_transaction(**names, uses=look["uses"])
    assert result["error"] == "account_uses_changed" and await accounts.get_account(ACCOUNT) is not None


@pytest.mark.asyncio
async def test_the_settings_of_a_project_name_the_accounts_that_the_question_before_a_removal_counts(tmp_path):
    host, _, _, _, card, control, names = await _limited(tmp_path, managed=True, ref="work:project:one")
    service, owner = host._persistence.card_service, {"grantor_subject": names["grantor_subject"]}
    assert await host.accounts_in_settings(**owner) == [("work:project:one", PROVIDER, ACCOUNT)], "the setting once, and never the Card under it"
    anyone = replace(control, account_scope={PROVIDER: {"*": ("mail.read",)}, "*": {"*": ("mail.read",)}}, card_revision=control.card_revision + 1)
    await service.commit(anyone, subject_hash=SUBJECT_HASH, expected_revision=control.card_revision)
    assert await host.accounts_in_settings(**owner) == [], "any account names none, as in the question"
    assert (await host.account_uses(**names))["used_by"] == ["CLI"]
    assert await host.accounts_in_settings(grantor_subject="somebody-else") == []
