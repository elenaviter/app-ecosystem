from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from connection_hub.invocation_policy import (
    POLICY_ALWAYS,
    POLICY_ONCE,
    SURFACE_OUTER,
    BundleStorageInvocationPolicyStore,
    InvocationAuthority,
    InvocationPolicyConflict,
    InvocationPolicyService,
    canonical_request_digest,
)
from connection_hub.invocation_policy.models import InvocationPolicyRecordError


class _Locks:
    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def __call__(self, *, lock_path, **_kwargs):
        lock = self._locks.setdefault(str(lock_path), asyncio.Lock())
        async with lock:
            yield {}


def _service(tmp_path, locks=None):
    return InvocationPolicyService(
        store=BundleStorageInvocationPolicyStore(tmp_path),
        mutation_lock=locks or _Locks(),
    )


def _authority(*, operation="search", account_id=""):
    return InvocationAuthority(
        access_id="access_demo",
        resource="urn:connection-hub:remote-mcp:mcp_0123456789abcdef01234567",
        surface=SURFACE_OUTER,
        operation=operation,
        provider_id="slack" if account_id else "",
        account_id=account_id,
    )


@pytest.mark.asyncio
async def test_absent_policy_is_reusable_and_legacy_calls_need_no_invocation_id(tmp_path):
    decision = await _service(tmp_path).begin(
        owner_subject="user-1",
        authority=_authority(),
        card_revision=3,
    )

    assert decision.allowed is True
    assert decision.dispatch is True
    assert decision.policy is None
    assert decision.invocation is None


@pytest.mark.asyncio
async def test_once_requires_an_invocation_id_and_consumes_one_new_request(tmp_path):
    service = _service(tmp_path)
    authority = _authority()
    policy = await service.set_policy(
        owner_subject="user-1",
        authority=authority,
        mode=POLICY_ONCE,
        now=100,
    )
    missing = await service.begin(
        owner_subject="user-1",
        authority=authority,
    )
    first = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=canonical_request_digest({"query": "failed jobs"}),
        card_revision=4,
        authority_revision="connector:7",
        now=101,
    )
    second = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-2",
        request_digest=canonical_request_digest({"query": "other"}),
        now=102,
    )

    assert policy.remaining == 1
    assert missing.reason == "delegated_invocation_id_required"
    assert first.allowed is True and first.dispatch is True
    assert first.policy is not None and first.policy.remaining == 0
    assert first.invocation is not None
    assert first.invocation.card_revision == 4
    assert first.invocation.authority_revision == "connector:7"
    assert second.allowed is False
    assert second.reason == "delegated_invocation_limit_exhausted"


@pytest.mark.asyncio
async def test_completed_request_replays_result_and_changed_arguments_conflict(tmp_path):
    service = _service(tmp_path)
    authority = _authority()
    digest = canonical_request_digest({"query": "failed jobs"})
    await service.set_policy(
        owner_subject="user-1", authority=authority, mode=POLICY_ONCE, now=100
    )
    await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=digest,
        now=101,
    )
    await service.complete(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=digest,
        result={"records": [1, 2]},
        now=102,
    )

    replay = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=digest,
        now=103,
    )
    conflict = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=canonical_request_digest({"query": "changed"}),
        now=104,
    )

    assert replay.allowed is True
    assert replay.dispatch is False
    assert replay.replay is True
    assert replay.result == {"records": [1, 2]}
    assert conflict.allowed is False
    assert conflict.reason == "delegated_invocation_id_conflict"


@pytest.mark.asyncio
async def test_concurrent_once_requests_have_one_winner(tmp_path):
    locks = _Locks()
    service = _service(tmp_path, locks)
    authority = _authority()
    await service.set_policy(
        owner_subject="user-1", authority=authority, mode=POLICY_ONCE, now=100
    )

    async def attempt(index: int):
        return await service.begin(
            owner_subject="user-1",
            authority=authority,
            invocation_id=f"invoke-{index}",
            request_digest=canonical_request_digest({"index": index}),
            now=101,
        )

    decisions = await asyncio.gather(*(attempt(index) for index in range(12)))

    winners = [item for item in decisions if item.allowed and item.dispatch]
    assert len(winners) == 1
    assert all(
        item.reason == "delegated_invocation_limit_exhausted"
        for item in decisions
        if item not in winners
    )


@pytest.mark.asyncio
async def test_request_bound_once_only_dispatches_the_approved_request(tmp_path):
    service = _service(tmp_path)
    authority = _authority(operation="applications.reload")
    approved_digest = canonical_request_digest({"application_id": "app-a"})
    await service.set_policy(
        owner_subject="user-1", authority=authority, mode=POLICY_ONCE, now=100
    )
    permit = await service.issue_request_permit(
        owner_subject="user-1",
        authority=authority,
        invocation_id="approved-invocation",
        request_digest=approved_digest,
        card_revision=7,
        authority_revision="catalog-11",
        ttl_seconds=60,
        now=101,
    )

    competing = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="competing-invocation",
        request_digest=canonical_request_digest({"application_id": "app-b"}),
        card_revision=7,
        authority_revision="catalog-11",
        require_request_permit=True,
        now=102,
    )
    approved = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="approved-invocation",
        request_digest=approved_digest,
        card_revision=7,
        authority_revision="catalog-11",
        require_request_permit=True,
        now=103,
    )

    assert permit.state == "available"
    assert competing.allowed is False
    assert competing.reason == "delegated_request_permit_required"
    assert approved.allowed is True and approved.dispatch is True
    assert approved.request_permit is not None
    assert approved.request_permit.state == "consumed"
    assert approved.invocation is not None
    assert approved.invocation.request_permit_revision == permit.revision


@pytest.mark.asyncio
async def test_request_bound_permit_fails_closed_on_digest_expiry_and_revision_drift(
    tmp_path,
):
    service = _service(tmp_path)
    authority = _authority(operation="applications.reload")
    digest = canonical_request_digest({"application_id": "app-a"})
    await service.set_policy(
        owner_subject="user-1", authority=authority, mode=POLICY_ONCE, now=100
    )
    await service.issue_request_permit(
        owner_subject="user-1",
        authority=authority,
        invocation_id="approved-invocation",
        request_digest=digest,
        card_revision=7,
        authority_revision="catalog-11",
        ttl_seconds=10,
        now=101,
    )

    moved_digest = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="approved-invocation",
        request_digest=canonical_request_digest({"application_id": "app-b"}),
        card_revision=7,
        authority_revision="catalog-11",
        require_request_permit=True,
        now=102,
    )
    moved_revision = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="approved-invocation",
        request_digest=digest,
        card_revision=8,
        authority_revision="catalog-11",
        require_request_permit=True,
        now=102,
    )
    expired = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="approved-invocation",
        request_digest=digest,
        card_revision=7,
        authority_revision="catalog-11",
        require_request_permit=True,
        now=112,
    )

    assert moved_digest.reason == "delegated_request_permit_mismatch"
    assert moved_revision.reason == "delegated_request_permit_stale"
    assert expired.reason == "delegated_request_permit_expired"


@pytest.mark.asyncio
async def test_request_bound_operation_requires_policy_but_explicit_always_is_reusable(
    tmp_path,
):
    service = _service(tmp_path)
    authority = _authority(operation="applications.reload")
    missing = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=canonical_request_digest({"application_id": "app-a"}),
        card_revision=2,
        authority_revision="catalog-3",
        require_request_permit=True,
        now=100,
    )
    await service.set_policy(
        owner_subject="user-1", authority=authority, mode=POLICY_ALWAYS, now=101
    )
    first = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=canonical_request_digest({"application_id": "app-a"}),
        card_revision=2,
        authority_revision="catalog-3",
        require_request_permit=True,
        now=102,
    )
    second = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-2",
        request_digest=canonical_request_digest({"application_id": "app-b"}),
        card_revision=2,
        authority_revision="catalog-3",
        require_request_permit=True,
        now=103,
    )

    assert missing.reason == "delegated_request_policy_required"
    assert first.allowed is True and first.dispatch is True
    assert second.allowed is True and second.dispatch is True


@pytest.mark.asyncio
async def test_resetting_once_creates_a_new_policy_revision_and_permit(tmp_path):
    service = _service(tmp_path)
    authority = _authority()
    first_policy = await service.set_policy(
        owner_subject="user-1", authority=authority, mode=POLICY_ONCE, now=100
    )
    await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=canonical_request_digest({"request": 1}),
        now=101,
    )
    reset = await service.set_policy(
        owner_subject="user-1",
        authority=authority,
        mode=POLICY_ONCE,
        expected_revision=first_policy.revision,
        now=102,
    )
    next_call = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-2",
        request_digest=canonical_request_digest({"request": 2}),
        now=103,
    )

    assert reset.revision == 2
    assert reset.remaining == 1
    assert next_call.allowed is True


@pytest.mark.asyncio
async def test_reusable_policy_tracks_request_idempotency_without_becoming_consumed(tmp_path):
    service = _service(tmp_path)
    authority = _authority()
    policy = await service.set_policy(
        owner_subject="user-1", authority=authority, mode=POLICY_ALWAYS, now=100
    )
    digest = canonical_request_digest({"query": "failed jobs"})
    begin = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=digest,
        now=101,
    )
    await service.complete(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-1",
        request_digest=digest,
        result={"ok": True},
        now=102,
    )
    second_request = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-2",
        request_digest=canonical_request_digest({"query": "another"}),
        now=103,
    )

    assert begin.allowed is True
    assert second_request.allowed is True
    current = await service.get(owner_subject="user-1", authority=authority)
    assert current == policy
    assert current is not None and current.remaining is None


@pytest.mark.asyncio
async def test_policy_survives_service_recomposition(tmp_path):
    authority = _authority(account_id="account-1")
    first = _service(tmp_path)
    await first.set_policy(
        owner_subject="user-1", authority=authority, mode=POLICY_ONCE, now=100
    )

    second = _service(tmp_path)
    policies = await second.list_for_card(
        owner_subject="user-1", access_id=authority.access_id
    )

    assert len(policies) == 1
    assert policies[0].authority == authority
    assert policies[0].mode == POLICY_ONCE


@pytest.mark.asyncio
async def test_operation_policy_applies_across_card_approved_accounts(tmp_path):
    service = _service(tmp_path)
    general = _authority()
    account_call = _authority(account_id="account-1")
    await service.set_policy(
        owner_subject="user-1",
        authority=general,
        mode=POLICY_ONCE,
        now=100,
    )

    first = await service.begin(
        owner_subject="user-1",
        authority=account_call,
        invocation_id="invoke-account-1",
        request_digest=canonical_request_digest({"channel": "C1"}),
        now=101,
    )
    second = await service.begin(
        owner_subject="user-1",
        authority=_authority(account_id="account-2"),
        invocation_id="invoke-account-2",
        request_digest=canonical_request_digest({"channel": "C2"}),
        now=102,
    )

    assert first.allowed is True
    assert first.policy is not None
    assert first.policy.authority == general
    assert first.invocation is not None
    assert first.invocation.authority == account_call
    assert second.allowed is False
    assert second.reason == "delegated_invocation_limit_exhausted"


@pytest.mark.asyncio
async def test_account_policy_overrides_operation_policy(tmp_path):
    service = _service(tmp_path)
    general = _authority()
    account_call = _authority(account_id="account-1")
    await service.set_policy(
        owner_subject="user-1",
        authority=general,
        mode=POLICY_ONCE,
        now=100,
    )
    await service.set_policy(
        owner_subject="user-1",
        authority=account_call,
        mode=POLICY_ALWAYS,
        now=101,
    )

    account_decision = await service.begin(
        owner_subject="user-1",
        authority=account_call,
        invocation_id="invoke-account-1",
        request_digest=canonical_request_digest({"channel": "C1"}),
        now=102,
    )
    other_account_decision = await service.begin(
        owner_subject="user-1",
        authority=_authority(account_id="account-2"),
        invocation_id="invoke-account-2",
        request_digest=canonical_request_digest({"channel": "C2"}),
        now=103,
    )

    assert account_decision.allowed is True
    assert account_decision.policy is not None
    assert account_decision.policy.authority == account_call
    assert account_decision.policy.mode == POLICY_ALWAYS
    assert other_account_decision.allowed is True
    assert other_account_decision.policy is not None
    assert other_account_decision.policy.authority == general
    assert other_account_decision.policy.remaining == 0


@pytest.mark.asyncio
async def test_selector_policy_governs_concrete_resource_and_records_exact_effect(
    tmp_path,
):
    service = _service(tmp_path)
    selector = InvocationAuthority(
        access_id="access_demo",
        resource=(
            "urn:kdcube:management:secret:tenant-a:project-a:"
            "platform:_:platform.services.*"
        ),
        surface=SURFACE_OUTER,
        operation="kdcube.management.secret.write",
    )
    concrete = InvocationAuthority(
        access_id="access_demo",
        resource=(
            "urn:kdcube:management:secret:tenant-a:project-a:"
            "platform:_:platform.services.brave.api_key"
        ),
        surface=SURFACE_OUTER,
        operation="kdcube.management.secret.write",
    )
    policy = await service.set_policy(
        owner_subject="user-1",
        authority=selector,
        mode=POLICY_ALWAYS,
        now=100,
    )

    decision = await service.begin(
        owner_subject="user-1",
        authority=concrete,
        policy_authority=selector,
        invocation_id="secret-write-1",
        request_digest=canonical_request_digest({"value": "opaque"}),
        require_request_permit=True,
        now=101,
    )

    assert decision.allowed is True
    assert decision.dispatch is True
    assert decision.policy == policy
    assert decision.invocation is not None
    assert decision.invocation.authority == concrete


@pytest.mark.asyncio
async def test_selector_policy_cannot_cross_resource_or_authority_boundary(tmp_path):
    service = _service(tmp_path)
    concrete = _authority(operation="secret.write")
    unrelated = InvocationAuthority(
        access_id=concrete.access_id,
        resource="urn:kdcube:management:secret:tenant-a:project-a:platform:_:platform.mail.*",
        surface=concrete.surface,
        operation=concrete.operation,
    )

    with pytest.raises(InvocationPolicyRecordError, match="policy_authority_invalid"):
        await service.begin(
            owner_subject="user-1",
            authority=concrete,
            policy_authority=unrelated,
        )


@pytest.mark.asyncio
async def test_explicit_policy_requirement_denies_missing_secret_policy(tmp_path):
    service = _service(tmp_path)
    authority = InvocationAuthority(
        access_id="access_demo",
        resource=(
            "urn:kdcube:management:secret:tenant-a:project-a:"
            "platform:_:platform.services.brave.api_key"
        ),
        surface=SURFACE_OUTER,
        operation="kdcube.management.secret.value.write",
    )

    decision = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="secret-write-without-policy",
        request_digest=canonical_request_digest({"value": "opaque"}),
        require_explicit_policy=True,
    )

    assert decision.allowed is False
    assert decision.dispatch is False
    assert decision.reason == "delegated_invocation_policy_required"


@pytest.mark.asyncio
async def test_replay_survives_later_account_policy_override(tmp_path):
    service = _service(tmp_path)
    general = _authority()
    account_call = _authority(account_id="account-1")
    digest = canonical_request_digest({"channel": "C1"})
    await service.set_policy(
        owner_subject="user-1",
        authority=general,
        mode=POLICY_ONCE,
        now=100,
    )
    await service.begin(
        owner_subject="user-1",
        authority=account_call,
        invocation_id="invoke-account-1",
        request_digest=digest,
        now=101,
    )
    await service.complete(
        owner_subject="user-1",
        authority=account_call,
        invocation_id="invoke-account-1",
        request_digest=digest,
        result={"ok": True},
        now=102,
    )
    await service.set_policy(
        owner_subject="user-1",
        authority=account_call,
        mode=POLICY_ALWAYS,
        now=103,
    )

    replay = await service.begin(
        owner_subject="user-1",
        authority=account_call,
        invocation_id="invoke-account-1",
        request_digest=digest,
        now=104,
    )

    assert replay.allowed is True
    assert replay.dispatch is False
    assert replay.replay is True
    assert replay.result == {"ok": True}


@pytest.mark.asyncio
async def test_prepared_card_policy_change_is_fail_closed_until_commit(tmp_path):
    service = _service(tmp_path)
    authority = _authority(operation="restart")
    prepared = await service.prepare_policy_change(
        owner_subject="user-1",
        authority=authority,
        mode=POLICY_ONCE,
        change_id="grant-restart-1",
        now=100,
    )

    blocked = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-restart-1",
        request_digest=canonical_request_digest({"service": "api"}),
        now=101,
    )
    policy = await service.commit_policy_change(
        owner_subject="user-1",
        authority=authority,
        change_id="grant-restart-1",
        now=102,
    )
    committed_again = await service.commit_policy_change(
        owner_subject="user-1",
        authority=authority,
        change_id="grant-restart-1",
        now=103,
    )
    allowed = await service.begin(
        owner_subject="user-1",
        authority=authority,
        invocation_id="invoke-restart-1",
        request_digest=canonical_request_digest({"service": "api"}),
        now=104,
    )

    assert prepared.state == "prepared"
    assert blocked.allowed is False
    assert blocked.reason == "delegated_invocation_policy_changing"
    assert blocked.retryable is True
    assert policy.mode == POLICY_ONCE
    assert policy.remaining == 1
    assert committed_again == policy
    assert allowed.allowed is True
    assert allowed.policy is not None and allowed.policy.remaining == 0


@pytest.mark.asyncio
async def test_a_card_transactions_prepared_change_blocks_an_unrelated_policy_writer(tmp_path):
    """A Card transaction's marker (``<tx>:<authority key>``) still blocks; W749 supersedes only direct saves."""
    service = _service(tmp_path)
    authority = _authority(operation="restart")
    await service.prepare_policy_change(
        owner_subject="user-1",
        authority=authority,
        mode=POLICY_ONCE,
        change_id=f"tx-1:{authority.key}",
        now=100,
    )

    with pytest.raises(InvocationPolicyConflict) as raised:
        await service.set_policy(
            owner_subject="user-1",
            authority=authority,
            mode=POLICY_ALWAYS,
            now=101,
        )

    assert raised.value.reason == "invocation_policy_change_in_progress"


@pytest.mark.asyncio
async def test_general_prepared_change_blocks_account_calls_without_override(tmp_path):
    service = _service(tmp_path)
    general = _authority(operation="upload")
    account = _authority(operation="upload", account_id="account-1")
    await service.prepare_policy_change(
        owner_subject="user-1",
        authority=general,
        mode=POLICY_ONCE,
        change_id="grant-upload-1",
        now=100,
    )

    blocked = await service.begin(
        owner_subject="user-1",
        authority=account,
        invocation_id="invoke-upload-1",
        request_digest=canonical_request_digest({"name": "report.csv"}),
        now=101,
    )
    await service.set_policy(
        owner_subject="user-1",
        authority=account,
        mode=POLICY_ALWAYS,
        now=102,
    )
    overridden = await service.begin(
        owner_subject="user-1",
        authority=account,
        invocation_id="invoke-upload-1",
        request_digest=canonical_request_digest({"name": "report.csv"}),
        now=103,
    )

    assert blocked.reason == "delegated_invocation_policy_changing"
    assert overridden.allowed is True
    assert overridden.policy is not None
    assert overridden.policy.authority == account


@pytest.mark.asyncio
async def test_an_aborted_card_change_releases_only_its_own_prepared_marker(tmp_path):
    # W582: FINISH(aborted) releases the policy prepared at STAGE; idempotent,
    # and never undoes a commit or another change's marker.
    service = _service(tmp_path)
    authority = _authority(operation="restart")
    await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                        change_id="tx-a:restart", now=100)
    assert await service.release_policy_change(owner_subject="user-1", authority=authority,
                                               change_id="tx-other:restart") is False
    blocked = await service.begin(owner_subject="user-1", authority=authority, invocation_id="i-1",
                                  request_digest=canonical_request_digest({"s": 1}), now=101)
    assert blocked.reason == "delegated_invocation_policy_changing"
    assert await service.release_policy_change(owner_subject="user-1", authority=authority,
                                               change_id="tx-a:restart") is True
    assert await service.release_policy_change(owner_subject="user-1", authority=authority,
                                               change_id="tx-a:restart") is False  # idempotent
    after = await service.begin(owner_subject="user-1", authority=authority, invocation_id="i-2",
                                request_digest=canonical_request_digest({"s": 1}), now=102)
    assert after.reason != "delegated_invocation_policy_changing"
    # A committed marker is never released.
    await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                        change_id="tx-b:restart", now=103)
    policy = await service.commit_policy_change(owner_subject="user-1", authority=authority,
                                                change_id="tx-b:restart", now=104)
    assert await service.release_policy_change(owner_subject="user-1", authority=authority,
                                               change_id="tx-b:restart") is False
    assert (await service.commit_policy_change(owner_subject="user-1", authority=authority,
                                               change_id="tx-b:restart", now=105)) == policy


# W749: an earlier direct save never blocks a new attempt (operator, 11 Oct 17:49Z, verbatim:
# "i do not want anything that was prepared and stuck to get in my way"). A Card transaction's marker is
# unchanged here (W750).


@pytest.mark.asyncio
async def test_a_new_change_supersedes_a_direct_saves_prepared_marker_and_the_old_commit_is_refused(tmp_path):
    service = _service(tmp_path)
    authority = _authority(operation="restart")
    await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                        change_id="edit:card:restart:pre-fix", now=100)
    fresh = await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                                change_id="edit:card:restart:retry", now=101)  # no age bound
    assert fresh.change_id == "edit:card:restart:retry"
    with pytest.raises(InvocationPolicyConflict) as superseded:
        await service.commit_policy_change(owner_subject="user-1", authority=authority,
                                           change_id="edit:card:restart:pre-fix")
    assert superseded.value.reason == "invocation_policy_change_missing"
    policy = await service.commit_policy_change(owner_subject="user-1", authority=authority,
                                                change_id="edit:card:restart:retry")
    assert (policy.mode, policy.revision) == (POLICY_ONCE, 1)


@pytest.mark.asyncio
async def test_a_card_transactions_marker_is_not_superseded_by_a_new_change(tmp_path):
    service = _service(tmp_path)
    authority = _authority(operation="restart")
    await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                        change_id=f"tx-1:{authority.key}", now=100)
    with pytest.raises(InvocationPolicyConflict) as raised:
        await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                            change_id="edit:card:restart:new", now=100 + 86400)
    assert raised.value.reason == "invocation_policy_change_in_progress"


@pytest.mark.asyncio
async def test_the_same_change_id_asking_another_mode_stays_a_conflict(tmp_path):
    service = _service(tmp_path)
    authority = _authority(operation="restart")
    await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                        change_id="edit-1", now=100)
    with pytest.raises(InvocationPolicyConflict):
        await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ALWAYS,
                                            change_id="edit-1", now=101)


@pytest.mark.asyncio
async def test_a_direct_set_supersedes_a_direct_saves_prepared_marker(tmp_path):
    service = _service(tmp_path)
    authority = _authority(operation="restart")
    await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                        change_id="live-delete-once", now=100)
    policy = await service.set_policy(owner_subject="user-1", authority=authority, mode=POLICY_ALWAYS, now=101)
    assert policy.mode == POLICY_ALWAYS
    assert await service.get_policy_change(owner_subject="user-1", authority=authority) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["set_policy", "prepare_policy_change"])
async def test_a_refused_new_change_leaves_the_old_marker_and_policy_untouched(tmp_path, writer):
    """CodeApp's W749 finding 2: the new change is validated before anything is superseded."""
    service = _service(tmp_path)
    authority = _authority(operation="restart")
    await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                        change_id="edit:card:restart:old", now=100)
    arguments = dict(owner_subject="user-1", authority=authority, mode=POLICY_ALWAYS, expected_revision=99, now=700)
    if writer == "prepare_policy_change":
        arguments["change_id"] = "edit:card:restart:new"
    with pytest.raises(InvocationPolicyConflict) as refused:
        await getattr(service, writer)(**arguments)
    assert refused.value.reason == "invocation_policy_revision_moved"
    kept = await service.get_policy_change(owner_subject="user-1", authority=authority)
    assert (kept.change_id, kept.state) == ("edit:card:restart:old", "prepared")
    assert await service.get(owner_subject="user-1", authority=authority) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck_id", ["live-delete-once", "edit:person-my-card:project.control.initialize:mv3vm"])
async def test_any_marker_not_owned_by_a_card_transaction_is_superseded(tmp_path, stuck_id):
    """EMain 18:09Z: classify by ownership, not by prefix. The two live stuck ids are not ``<tx>:<authority key>``."""
    service = _service(tmp_path)
    authority = _authority(operation="restart")
    await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                        change_id=stuck_id, now=100)
    fresh = await service.prepare_policy_change(owner_subject="user-1", authority=authority, mode=POLICY_ONCE,
                                                change_id="edit:card:restart:next", now=101)
    assert (fresh.change_id, fresh.state) == ("edit:card:restart:next", "prepared")


@pytest.mark.asyncio
async def test_policies_for_many_cards_read_only_cards_that_have_a_policy(tmp_path):
    """The Card list reads policies per owner, not one listing per Card.

    The result is what ``list_for_card`` gives for each Card; a Card without a
    policy folder costs no read.
    """
    import dataclasses

    service = _service(tmp_path)
    first = _authority(account_id="account-1")
    second = dataclasses.replace(_authority(operation="fetch"), access_id="access_other")
    await service.set_policy(owner_subject="user-1", authority=first, mode=POLICY_ONCE, now=100)
    await service.set_policy(owner_subject="user-1", authority=second, mode=POLICY_ALWAYS, now=100)
    # Another owner's policy on an id this owner also lists stays out.
    await service.set_policy(
        owner_subject="user-2",
        authority=dataclasses.replace(first, access_id="access_without_policy"),
        mode=POLICY_ALWAYS,
        now=100,
    )

    store = BundleStorageInvocationPolicyStore(tmp_path)
    read_cards: list[str] = []
    original = store.list_policies

    async def counting_list_policies(*, owner_hash, access_id):
        read_cards.append(access_id)
        return await original(owner_hash=owner_hash, access_id=access_id)

    store.list_policies = counting_list_policies  # type: ignore[method-assign]
    counted = InvocationPolicyService(store=store, mutation_lock=_Locks())

    wanted = ["access_demo", "access_without_policy", "access_other"]
    listed = await counted.list_for_cards(owner_subject="user-1", access_ids=wanted)

    assert list(listed) == wanted
    for access_id in wanted:
        assert listed[access_id] == await service.list_for_card(
            owner_subject="user-1", access_id=access_id
        )
    assert [policy.authority for policy in listed["access_demo"]] == [first]
    assert [policy.authority for policy in listed["access_other"]] == [second]
    assert listed["access_without_policy"] == []
    assert sorted(read_cards) == ["access_demo", "access_other"]


@pytest.mark.asyncio
async def test_policies_for_many_cards_of_an_owner_with_no_policies(tmp_path):
    listed = await _service(tmp_path).list_for_cards(
        owner_subject="user-1", access_ids=["access_demo"]
    )
    assert listed == {"access_demo": []}
