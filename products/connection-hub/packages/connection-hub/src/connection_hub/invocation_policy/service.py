# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Atomic policy consumption and request-bound replay behavior."""

from __future__ import annotations

import pathlib
import time
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import replace
from typing import Any, Awaitable, Callable, Protocol

from connection_hub.invocation_policy.models import (
    INVOCATION_COMPLETED,
    INVOCATION_RESERVED,
    POLICY_ALWAYS,
    POLICY_AVAILABLE,
    POLICY_CHANGE_COMMITTED,
    POLICY_CHANGE_PREPARED,
    POLICY_CONSUMED,
    POLICY_MODES,
    POLICY_ONCE,
    REQUEST_PERMIT_AVAILABLE,
    REQUEST_PERMIT_CONSUMED,
    InvocationAuthority,
    InvocationDecision,
    InvocationPolicy,
    InvocationPolicyChange,
    InvocationPolicyRecordError,
    InvocationRecord,
    RequestBoundPermit,
    validated_invocation_id,
    validated_request_digest,
)
from connection_hub.invocation_policy.store import (
    MUTATION_LOCK_FILENAME,
    InvocationPolicyStore,
    owner_hash_for,
)
from connection_hub.concurrency import bounded_gather
from connection_hub.delegated_credentials.resource_operations import resource_matches

POLICY_LOCK_WAIT_SECONDS = 30.0


class InvocationPolicyMutationLock(Protocol):
    def __call__(
        self,
        *,
        lock_path: pathlib.Path,
        resource_id: str,
        operation: str,
        wait_seconds: float,
    ) -> AbstractAsyncContextManager[Any]: ...


class InvocationPolicyConflict(RuntimeError):
    def __init__(
        self, reason: str, *, current_revision: int = 0,
        transaction_ref: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.current_revision = current_revision
        self.transaction_ref = dict(transaction_ref) if transaction_ref else None


def recovery_transaction_ref(change: InvocationPolicyChange | None) -> dict[str, str] | None:
    """Name only a bounded Card transaction id from a policy marker."""

    if change is None:
        return None
    suffix = ":" + change.authority.key
    if not change.change_id.endswith(suffix):
        return None
    member_id = change.change_id[:-len(suffix)]
    if len(member_id) != 64 or any(char not in "0123456789abcdef" for char in member_id):
        return None
    return {"member_transaction_id": member_id}


def invocation_policy_conflict_response(exc: InvocationPolicyConflict) -> dict[str, Any]:
    """The public refusal body used by the Connection Hub entrypoint."""

    result: dict[str, Any] = {
        "ok": False, "error": exc.reason, "status": 409,
        "current_revision": exc.current_revision,
    }
    if exc.reason == "invocation_policy_earlier_change_undecided":
        result["retryable"] = True
        if exc.transaction_ref is not None:
            result["transaction_ref"] = dict(exc.transaction_ref)
    return result


def _transaction_owned(change: InvocationPolicyChange) -> bool:
    """A Card transaction's marker: its change id is ``<transaction>:<authority key>`` (effect_targets).

    A COMMITTED marker may still have an unacknowledged Card effect. Any other
    PREPARED marker is a direct save's: only its own request can commit it (W749).
    """
    return change.change_id.endswith(":" + change.authority.key)


class InvocationPolicyService:
    def __init__(
        self,
        *,
        store: InvocationPolicyStore,
        mutation_lock: InvocationPolicyMutationLock,
        transaction_settler: Callable[[InvocationPolicyChange, str], Awaitable[bool]] | None = None,
    ) -> None:
        self._store = store
        self._mutation_lock = mutation_lock
        self._transaction_settler = transaction_settler

    def bind_transaction_settler(
        self, settler: Callable[[InvocationPolicyChange, str], Awaitable[bool]]
    ) -> None:
        """Bind the host's durable Card-transaction recovery route."""
        self._transaction_settler = settler

    def _critical_section(self, *, owner_hash: str, authority: InvocationAuthority):
        return self._mutation_lock(
            lock_path=(
                self._store.authority_path(owner_hash=owner_hash, authority=authority)
                / MUTATION_LOCK_FILENAME
            ),
            resource_id=f"invocation-policy:{authority.key}",
            operation="invocation-policy-mutation",
            wait_seconds=POLICY_LOCK_WAIT_SECONDS,
        )

    @staticmethod
    def _policy_authorities(
        authority: InvocationAuthority,
    ) -> tuple[InvocationAuthority, ...]:
        """Return every policy scope that can govern an exact invocation."""
        if not authority.provider_id:
            return (authority,)
        general = InvocationAuthority(
            access_id=authority.access_id,
            resource=authority.resource,
            surface=authority.surface,
            operation=authority.operation,
        )
        return tuple(sorted((authority, general), key=lambda item: item.key))

    @staticmethod
    def _validated_policy_authority(
        authority: InvocationAuthority,
        policy_authority: InvocationAuthority | None,
    ) -> InvocationAuthority:
        selected = policy_authority or authority
        same_boundary = (
            selected.access_id == authority.access_id
            and selected.surface == authority.surface
            and selected.operation == authority.operation
            and selected.provider_id == authority.provider_id
            and selected.account_id == authority.account_id
        )
        if not same_boundary or not resource_matches(
            selected.resource,
            authority.resource,
        ):
            raise InvocationPolicyRecordError("policy_authority_invalid")
        return selected

    async def list_for_card(
        self, *, owner_subject: str, access_id: str
    ) -> list[InvocationPolicy]:
        owner = str(owner_subject or "").strip()
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        return await self._store.list_policies(
            owner_hash=owner_hash_for(owner), access_id=access_id
        )

    async def list_for_cards(
        self, *, owner_subject: str, access_ids: list[str]
    ) -> dict[str, list[InvocationPolicy]]:
        """Policies for many Cards of one owner.

        One listing of the owner's Card folders first: a Card without a folder
        has no policy, so it costs no read. Only Cards that have one are read,
        a few at a time. Each list is what ``list_for_card`` returns.
        """
        owner = str(owner_subject or "").strip()
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        owner_digest = owner_hash_for(owner)
        present = await self._store.list_card_ids_with_policies(owner_hash=owner_digest)
        wanted = [access_id for access_id in dict.fromkeys(access_ids) if access_id in present]
        read = await bounded_gather(
            [
                self._store.list_policies(owner_hash=owner_digest, access_id=access_id)
                for access_id in wanted
            ]
        )
        found = dict(zip(wanted, read))
        return {access_id: list(found.get(access_id, [])) for access_id in access_ids}

    async def get(
        self, *, owner_subject: str, authority: InvocationAuthority
    ) -> InvocationPolicy | None:
        owner = str(owner_subject or "").strip()
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        return await self._store.read_policy(
            owner_hash=owner_hash_for(owner), authority=authority
        )

    async def get_policy_change(
        self, *, owner_subject: str, authority: InvocationAuthority
    ) -> InvocationPolicyChange | None:
        """Return the durable idempotency marker for one policy authority."""

        owner = str(owner_subject or "").strip()
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        return await self._store.read_policy_change(
            owner_hash=owner_hash_for(owner), authority=authority
        )

    async def set_policy(
        self,
        *,
        owner_subject: str,
        authority: InvocationAuthority,
        mode: str,
        expected_revision: int | None = None,
        now: int | None = None,
    ) -> InvocationPolicy:
        owner = str(owner_subject or "").strip()
        selected_mode = str(mode or "").strip().lower()
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        if selected_mode not in POLICY_MODES:
            raise InvocationPolicyRecordError("policy_mode_invalid")
        owner_hash = owner_hash_for(owner)
        moment = int(now if now is not None else time.time())
        settling: InvocationPolicyChange | None = None
        settled = False
        for _ in range(2):
            async with self._critical_section(owner_hash=owner_hash, authority=authority):
                change = await self._store.read_policy_change(owner_hash=owner_hash, authority=authority)
                current = await self._store.read_policy(owner_hash=owner_hash, authority=authority)
                current_revision = current.revision if current is not None else 0
                if expected_revision is not None and int(expected_revision) != current_revision:
                    raise InvocationPolicyConflict(
                        "invocation_policy_revision_moved", current_revision=current_revision
                    )
                stuck = change is not None and change.state == POLICY_CHANGE_PREPARED
                if change is not None and _transaction_owned(change) and settling is None:
                    # A COMMITTED policy marker can still belong to a Card
                    # whose effect acknowledgement and FINISH were interrupted.
                    settling = change
                elif settling is not None and change is not None and (
                    stuck or change.change_id != settling.change_id
                    or change.authority != settling.authority
                    or change.mode != settling.mode
                    or change.expected_policy_revision != settling.expected_policy_revision
                    or change.prepared_at != settling.prepared_at
                    or (settling.state == POLICY_CHANGE_COMMITTED
                        and change.committed_at != settling.committed_at)
                ):
                    # FINISH must have moved this exact marker out of PREPARED.
                    # Preserve any marker another writer placed meanwhile.
                    raise InvocationPolicyConflict(
                        "invocation_policy_earlier_change_undecided",
                        transaction_ref=recovery_transaction_ref(change),
                    )
                else:
                    if change is not None and settling is not None:
                        # This read and delete use the same owner-hash/authority path
                        # under its mutation lock. A newer marker is never retired.
                        if (not settled or change.state != POLICY_CHANGE_COMMITTED
                                or current is None or current.revision != change.policy_revision
                                or current.mode != change.mode):
                            raise InvocationPolicyConflict(
                                "invocation_policy_earlier_change_undecided",
                                transaction_ref=recovery_transaction_ref(change),
                            )
                        await self._store.delete_policy_change(
                            owner_hash=owner_hash, authority=authority,
                        )
                    if stuck:
                        # W749 direct save: validation precedes superseding its marker.
                        await self._store.delete_policy_change(owner_hash=owner_hash, authority=authority)
                    policy = InvocationPolicy(
                        authority=authority, mode=selected_mode, revision=current_revision + 1,
                        state=POLICY_AVAILABLE, updated_at=moment,
                    )
                    await self._store.write_policy(owner_hash=owner_hash, policy=policy)
                    return policy
            if self._transaction_settler is None:
                raise InvocationPolicyConflict("invocation_policy_change_in_progress")
            settled = await self._transaction_settler(settling, owner) is True
            if not settled:
                raise InvocationPolicyConflict(
                    "invocation_policy_earlier_change_undecided",
                    transaction_ref=recovery_transaction_ref(settling),
                )
        raise InvocationPolicyConflict(
            "invocation_policy_earlier_change_undecided",
            transaction_ref=recovery_transaction_ref(settling),
        )

    async def prepare_policy_change(
        self,
        *,
        owner_subject: str,
        authority: InvocationAuthority,
        mode: str,
        change_id: str,
        expected_revision: int | None = None,
        now: int | None = None,
    ) -> InvocationPolicyChange:
        """Place a fail-closed marker before a separate card mutation starts."""
        owner = str(owner_subject or "").strip()
        selected_mode = str(mode or "").strip().lower()
        clean_change_id = validated_invocation_id(change_id)
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        if selected_mode not in POLICY_MODES:
            raise InvocationPolicyRecordError("policy_mode_invalid")
        owner_hash = owner_hash_for(owner)
        moment = int(now if now is not None else time.time())
        settling: InvocationPolicyChange | None = None
        settled = False
        for _ in range(2):
            async with self._critical_section(owner_hash=owner_hash, authority=authority):
                existing = await self._store.read_policy_change(owner_hash=owner_hash, authority=authority)
                if existing is not None and existing.change_id == clean_change_id:
                    if existing.mode == selected_mode:
                        return existing
                    raise InvocationPolicyConflict("invocation_policy_change_in_progress")
                current = await self._store.read_policy(owner_hash=owner_hash, authority=authority)
                current_revision = current.revision if current is not None else 0
                if expected_revision is not None and int(expected_revision) != current_revision:
                    raise InvocationPolicyConflict(
                        "invocation_policy_revision_moved", current_revision=current_revision
                    )
                stuck = existing is not None and existing.state == POLICY_CHANGE_PREPARED
                if existing is not None and _transaction_owned(existing) and settling is None:
                    # The policy may be committed while the Card still has an
                    # unacknowledged effect and cannot yet be served.
                    settling = existing
                elif settling is not None and existing is not None and (
                    stuck or existing.change_id != settling.change_id
                    or existing.authority != settling.authority
                    or existing.mode != settling.mode
                    or existing.expected_policy_revision != settling.expected_policy_revision
                    or existing.prepared_at != settling.prepared_at
                    or (settling.state == POLICY_CHANGE_COMMITTED
                        and existing.committed_at != settling.committed_at)
                ):
                    raise InvocationPolicyConflict(
                        "invocation_policy_earlier_change_undecided",
                        transaction_ref=recovery_transaction_ref(existing),
                    )
                else:
                    if existing is not None and settling is not None:
                        # The exact owner/authority path is locked and the
                        # durable Card effect was proved before this re-read.
                        if (not settled or existing.state != POLICY_CHANGE_COMMITTED
                                or current is None or current.revision != existing.policy_revision
                                or current.mode != existing.mode):
                            raise InvocationPolicyConflict(
                                "invocation_policy_earlier_change_undecided",
                                transaction_ref=recovery_transaction_ref(existing),
                            )
                        await self._store.delete_policy_change(
                            owner_hash=owner_hash, authority=authority,
                        )
                    # W749 direct save: a different PREPARED id is replaced only after validation.
                    change = InvocationPolicyChange(
                        authority=authority, change_id=clean_change_id, mode=selected_mode,
                        state=POLICY_CHANGE_PREPARED, expected_policy_revision=current_revision,
                        prepared_at=moment,
                    )
                    await self._store.write_policy_change(owner_hash=owner_hash, change=change)
                    return change
            if self._transaction_settler is None:
                raise InvocationPolicyConflict("invocation_policy_change_in_progress")
            settled = await self._transaction_settler(settling, owner) is True
            if not settled:
                raise InvocationPolicyConflict(
                    "invocation_policy_earlier_change_undecided",
                    transaction_ref=recovery_transaction_ref(settling),
                )
        raise InvocationPolicyConflict(
            "invocation_policy_earlier_change_undecided",
            transaction_ref=recovery_transaction_ref(settling),
        )

    async def commit_policy_change(
        self,
        *,
        owner_subject: str,
        authority: InvocationAuthority,
        change_id: str,
        now: int | None = None,
    ) -> InvocationPolicy:
        """Publish the selected policy, then make the cross-registry change visible."""
        owner = str(owner_subject or "").strip()
        clean_change_id = validated_invocation_id(change_id)
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        owner_hash = owner_hash_for(owner)
        moment = int(now if now is not None else time.time())
        async with self._critical_section(owner_hash=owner_hash, authority=authority):
            change = await self._store.read_policy_change(
                owner_hash=owner_hash,
                authority=authority,
            )
            if change is None or change.change_id != clean_change_id:
                raise InvocationPolicyConflict("invocation_policy_change_missing")
            current = await self._store.read_policy(
                owner_hash=owner_hash,
                authority=authority,
            )
            current_revision = current.revision if current is not None else 0
            target_revision = change.expected_policy_revision + 1
            if change.state == POLICY_CHANGE_COMMITTED:
                if (
                    current is None
                    or current.revision != change.policy_revision
                    or current.mode != change.mode
                ):
                    raise InvocationPolicyConflict(
                        "invocation_policy_change_commit_moved",
                        current_revision=current_revision,
                    )
                return current
            if current_revision == change.expected_policy_revision:
                current = InvocationPolicy(
                    authority=authority,
                    mode=change.mode,
                    revision=target_revision,
                    state=POLICY_AVAILABLE,
                    updated_at=moment,
                )
                await self._store.write_policy(owner_hash=owner_hash, policy=current)
            elif not (
                current is not None
                and current_revision == target_revision
                and current.mode == change.mode
                and current.state == POLICY_AVAILABLE
            ):
                raise InvocationPolicyConflict(
                    "invocation_policy_change_commit_moved",
                    current_revision=current_revision,
                )
            committed = replace(
                change,
                state=POLICY_CHANGE_COMMITTED,
                policy_revision=target_revision,
                committed_at=moment,
            )
            await self._store.write_policy_change(
                owner_hash=owner_hash,
                change=committed,
            )
            return current

    async def release_policy_change(
        self,
        *,
        owner_subject: str,
        authority: InvocationAuthority,
        change_id: str,
    ) -> bool:
        """W582: drop a PREPARED marker whose Card change was ABORTED; idempotent.

        Only the exact PREPARED marker of ``change_id`` is removed: a committed
        marker, another change's marker or none at all is left as it is (and
        False returned), so a late or repeated release never undoes a commit.
        """
        owner = str(owner_subject or "").strip()
        clean_change_id = validated_invocation_id(change_id)
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        owner_hash = owner_hash_for(owner)
        async with self._critical_section(owner_hash=owner_hash, authority=authority):
            change = await self._store.read_policy_change(owner_hash=owner_hash, authority=authority)
            if change is None or change.change_id != clean_change_id or change.state != POLICY_CHANGE_PREPARED:
                return False
            await self._store.delete_policy_change(owner_hash=owner_hash, authority=authority)
            return True

    async def issue_request_permit(
        self,
        *,
        owner_subject: str,
        authority: InvocationAuthority,
        invocation_id: str,
        request_digest: str,
        card_revision: int,
        authority_revision: str,
        ttl_seconds: int = 600,
        now: int | None = None,
    ) -> RequestBoundPermit:
        """Issue one exact permit under the current available ``once`` policy."""

        owner = str(owner_subject or "").strip()
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        clean_invocation_id = validated_invocation_id(invocation_id)
        clean_request_digest = validated_request_digest(request_digest)
        clean_authority_revision = str(authority_revision or "").strip()
        clean_card_revision = int(card_revision)
        lifetime = int(ttl_seconds)
        if clean_card_revision < 1:
            raise InvocationPolicyRecordError("request_permit_card_revision_invalid")
        if not clean_authority_revision:
            raise InvocationPolicyRecordError(
                "request_permit_authority_revision_missing"
            )
        if lifetime < 1:
            raise InvocationPolicyRecordError("request_permit_ttl_invalid")

        owner_hash = owner_hash_for(owner)
        moment = int(now if now is not None else time.time())
        policy_authorities = self._policy_authorities(authority)
        async with AsyncExitStack() as stack:
            for policy_authority in policy_authorities:
                await stack.enter_async_context(
                    self._critical_section(
                        owner_hash=owner_hash,
                        authority=policy_authority,
                    )
                )

            policy = None
            for policy_authority in policy_authorities:
                change = await self._store.read_policy_change(
                    owner_hash=owner_hash,
                    authority=policy_authority,
                )
                if change is not None and change.state == POLICY_CHANGE_PREPARED:
                    raise InvocationPolicyConflict(
                        "invocation_policy_change_in_progress"
                    )
                candidate = await self._store.read_policy(
                    owner_hash=owner_hash,
                    authority=policy_authority,
                )
                if candidate is not None and (
                    policy is None or candidate.authority == authority
                ):
                    policy = candidate
            if policy is None or policy.mode != POLICY_ONCE:
                raise InvocationPolicyConflict("request_permit_requires_once_policy")
            if policy.state != POLICY_AVAILABLE:
                raise InvocationPolicyConflict("delegated_invocation_limit_exhausted")

            existing = await self._store.read_request_permit(
                owner_hash=owner_hash,
                authority=authority,
                invocation_id=clean_invocation_id,
            )
            if existing is not None:
                same_request = (
                    existing.request_digest == clean_request_digest
                    and existing.card_revision == clean_card_revision
                    and existing.authority_revision == clean_authority_revision
                    and existing.policy_revision == policy.revision
                )
                if not same_request:
                    raise InvocationPolicyConflict("request_permit_identity_moved")
                return existing

            permit = RequestBoundPermit(
                authority=authority,
                invocation_id=clean_invocation_id,
                request_digest=clean_request_digest,
                card_revision=clean_card_revision,
                authority_revision=clean_authority_revision,
                policy_revision=policy.revision,
                revision=1,
                state=REQUEST_PERMIT_AVAILABLE,
                issued_at=moment,
                expires_at=moment + lifetime,
            )
            await self._store.write_request_permit(
                owner_hash=owner_hash,
                permit=permit,
            )
            return permit

    async def begin(
        self,
        *,
        owner_subject: str,
        authority: InvocationAuthority,
        invocation_id: str = "",
        request_digest: str = "",
        card_revision: int = 0,
        authority_revision: str = "",
        require_request_permit: bool = False,
        require_explicit_policy: bool = False,
        policy_authority: InvocationAuthority | None = None,
        now: int | None = None,
    ) -> InvocationDecision:
        owner = str(owner_subject or "").strip()
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        owner_hash = owner_hash_for(owner)
        moment = int(now if now is not None else time.time())
        selected_policy_authority = self._validated_policy_authority(
            authority,
            policy_authority,
        )
        policy_authorities = self._policy_authorities(selected_policy_authority)
        lock_authorities = tuple(
            sorted(
                {
                    *self._policy_authorities(authority),
                    *policy_authorities,
                },
                key=lambda item: item.key,
            )
        )
        async with AsyncExitStack() as stack:
            for lock_authority in lock_authorities:
                await stack.enter_async_context(
                    self._critical_section(
                        owner_hash=owner_hash,
                        authority=lock_authority,
                    )
                )

            exact_policy = await self._store.read_policy(
                owner_hash=owner_hash,
                authority=selected_policy_authority,
            )
            exact_change = await self._store.read_policy_change(
                owner_hash=owner_hash,
                authority=selected_policy_authority,
            )
            if (
                exact_change is not None
                and exact_change.state == POLICY_CHANGE_PREPARED
            ):
                return InvocationDecision(
                    allowed=False,
                    reason="delegated_invocation_policy_changing",
                    dispatch=False,
                    retryable=True,
                    policy=exact_policy,
                )
            policy = exact_policy
            if policy is None and len(policy_authorities) > 1:
                general_authority = next(
                    item
                    for item in policy_authorities
                    if item != selected_policy_authority
                )
                general_change = await self._store.read_policy_change(
                    owner_hash=owner_hash,
                    authority=general_authority,
                )
                if (
                    general_change is not None
                    and general_change.state == POLICY_CHANGE_PREPARED
                ):
                    return InvocationDecision(
                        allowed=False,
                        reason="delegated_invocation_policy_changing",
                        dispatch=False,
                        retryable=True,
                    )
                policy = await self._store.read_policy(
                    owner_hash=owner_hash,
                    authority=general_authority,
                )
            return await self._begin_locked(
                owner_hash=owner_hash,
                authority=authority,
                policy=policy,
                invocation_id=invocation_id,
                request_digest=request_digest,
                card_revision=card_revision,
                authority_revision=authority_revision,
                require_request_permit=require_request_permit,
                require_explicit_policy=require_explicit_policy,
                moment=moment,
            )

    async def _begin_locked(
        self,
        *,
        owner_hash: str,
        authority: InvocationAuthority,
        policy: InvocationPolicy | None,
        invocation_id: str,
        request_digest: str,
        card_revision: int,
        authority_revision: str,
        require_request_permit: bool,
        require_explicit_policy: bool,
        moment: int,
    ) -> InvocationDecision:
        if require_explicit_policy and policy is None:
            return InvocationDecision(
                allowed=False,
                reason="delegated_invocation_policy_required",
                dispatch=False,
            )
        mode = policy.mode if policy is not None else POLICY_ALWAYS
        if require_request_permit and policy is None:
            return InvocationDecision(
                allowed=False,
                reason="delegated_request_policy_required",
                dispatch=False,
            )
        if not str(invocation_id or "").strip():
            if mode == POLICY_ONCE or require_request_permit:
                return InvocationDecision(
                    allowed=False,
                    reason="delegated_invocation_id_required",
                    dispatch=False,
                    policy=policy,
                )
            return InvocationDecision(
                allowed=True,
                reason="delegated_invocation_allowed",
                dispatch=True,
                policy=policy,
            )

        clean_invocation_id = validated_invocation_id(invocation_id)
        clean_request_digest = validated_request_digest(request_digest)
        existing = await self._store.read_invocation(
            owner_hash=owner_hash,
            authority=authority,
            invocation_id=clean_invocation_id,
        )
        if existing is not None:
            if existing.request_digest != clean_request_digest:
                return InvocationDecision(
                    allowed=False,
                    reason="delegated_invocation_id_conflict",
                    dispatch=False,
                    policy=policy,
                    invocation=existing,
                )
            if require_request_permit and (
                existing.card_revision != max(0, int(card_revision))
                or existing.authority_revision
                != str(authority_revision or "").strip()
            ):
                return InvocationDecision(
                    allowed=False,
                    reason="delegated_request_authority_moved",
                    dispatch=False,
                    policy=policy,
                    invocation=existing,
                )
            if existing.state == INVOCATION_COMPLETED:
                return InvocationDecision(
                    allowed=not existing.result_is_error,
                    reason=(
                        "delegated_invocation_replayed"
                        if not existing.result_is_error
                        else "delegated_invocation_terminal_error_replayed"
                    ),
                    dispatch=False,
                    replay=True,
                    policy=policy,
                    invocation=existing,
                )
            return InvocationDecision(
                allowed=False,
                reason="delegated_invocation_outcome_pending",
                dispatch=False,
                replay=True,
                retryable=True,
                policy=policy,
                invocation=existing,
            )

        if (
            policy is not None
            and policy.mode == POLICY_ONCE
            and policy.state == POLICY_CONSUMED
        ):
            return InvocationDecision(
                allowed=False,
                reason="delegated_invocation_limit_exhausted",
                dispatch=False,
                policy=policy,
            )

        request_permit = None
        if require_request_permit and policy is not None and policy.mode == POLICY_ONCE:
            request_permit = await self._store.read_request_permit(
                owner_hash=owner_hash,
                authority=authority,
                invocation_id=clean_invocation_id,
            )
            if request_permit is None:
                return InvocationDecision(
                    allowed=False,
                    reason="delegated_request_permit_required",
                    dispatch=False,
                    policy=policy,
                )
            if request_permit.request_digest != clean_request_digest:
                return InvocationDecision(
                    allowed=False,
                    reason="delegated_request_permit_mismatch",
                    dispatch=False,
                    policy=policy,
                    request_permit=request_permit,
                )
            if request_permit.state != REQUEST_PERMIT_AVAILABLE:
                return InvocationDecision(
                    allowed=False,
                    reason="delegated_request_permit_consumed",
                    dispatch=False,
                    policy=policy,
                    request_permit=request_permit,
                )
            if request_permit.expires_at <= moment:
                return InvocationDecision(
                    allowed=False,
                    reason="delegated_request_permit_expired",
                    dispatch=False,
                    policy=policy,
                    request_permit=request_permit,
                )
            if (
                request_permit.card_revision != max(0, int(card_revision))
                or request_permit.authority_revision
                != str(authority_revision or "").strip()
                or request_permit.policy_revision != policy.revision
            ):
                return InvocationDecision(
                    allowed=False,
                    reason="delegated_request_permit_stale",
                    dispatch=False,
                    policy=policy,
                    request_permit=request_permit,
                )

        policy_id = (
            policy.policy_id
            if policy is not None
            else f"default_{authority.key[:24]}"
        )
        policy_revision = policy.revision if policy is not None else 0
        record = InvocationRecord(
            authority=authority,
            invocation_id=clean_invocation_id,
            request_digest=clean_request_digest,
            policy_id=policy_id,
            policy_revision=policy_revision,
            policy_mode=mode,
            state=INVOCATION_RESERVED,
            card_revision=card_revision,
            authority_revision=str(authority_revision or "").strip(),
            request_permit_revision=(
                request_permit.revision if request_permit is not None else 0
            ),
            created_at=moment,
        )
        # The reservation is written first. A crash before one-use
        # consumption cannot dispatch this invocation and cannot make its
        # retry dispatch; another new invocation may still consume it.
        await self._store.write_invocation(owner_hash=owner_hash, record=record)
        if request_permit is not None:
            request_permit = replace(
                request_permit,
                state=REQUEST_PERMIT_CONSUMED,
                consumed_at=moment,
            )
            await self._store.write_request_permit(
                owner_hash=owner_hash,
                permit=request_permit,
            )
        if policy is not None and policy.mode == POLICY_ONCE:
            policy = replace(
                policy,
                state=POLICY_CONSUMED,
                consumed_invocation_id=clean_invocation_id,
                consumed_request_digest=clean_request_digest,
                consumed_at=moment,
                updated_at=moment,
            )
            await self._store.write_policy(owner_hash=owner_hash, policy=policy)
        return InvocationDecision(
            allowed=True,
            reason="delegated_invocation_allowed",
            dispatch=True,
            policy=policy,
            invocation=record,
            request_permit=request_permit,
        )

    async def complete(
        self,
        *,
        owner_subject: str,
        authority: InvocationAuthority,
        invocation_id: str,
        request_digest: str,
        result: Any,
        result_is_error: bool = False,
        now: int | None = None,
    ) -> InvocationRecord:
        owner = str(owner_subject or "").strip()
        if not owner:
            raise InvocationPolicyRecordError("owner_subject_missing")
        owner_hash = owner_hash_for(owner)
        clean_invocation_id = validated_invocation_id(invocation_id)
        clean_request_digest = validated_request_digest(request_digest)
        moment = int(now if now is not None else time.time())
        async with self._critical_section(owner_hash=owner_hash, authority=authority):
            record = await self._store.read_invocation(
                owner_hash=owner_hash,
                authority=authority,
                invocation_id=clean_invocation_id,
            )
            if record is None:
                raise InvocationPolicyConflict("invocation_reservation_missing")
            if record.request_digest != clean_request_digest:
                raise InvocationPolicyConflict("invocation_request_digest_moved")
            if record.state == INVOCATION_COMPLETED:
                return record
            completed = replace(
                record,
                state=INVOCATION_COMPLETED,
                result=result,
                result_is_error=bool(result_is_error),
                completed_at=moment,
            )
            await self._store.write_invocation(owner_hash=owner_hash, record=completed)
            return completed


__all__ = [
    "POLICY_LOCK_WAIT_SECONDS",
    "InvocationPolicyConflict",
    "InvocationPolicyMutationLock",
    "InvocationPolicyService",
]
