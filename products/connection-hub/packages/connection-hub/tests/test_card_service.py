# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import os
import hashlib
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from connection_hub.delegated_credentials.cards.identity import CARD_KIND_AUTOMATION
from connection_hub.delegated_credentials.cards.model import (
    CARD_AUTHORITY_SCHEMA,
    CARD_AUTHORITY_SCHEMA_V1,
    CARD_AUTHORITY_SCHEMA_V6,
    CARD_STATE_ACTIVE,
    CARD_STATE_REVOKED,
    CardAuthority,
    CardCurrentPointer,
    CardRecordError,
    NamedServiceSelection,
    card_authority_payload_hash,
    card_revision_name,
    only_renews,
)
from connection_hub.delegated_credentials.cards.service import (
    CARD_LOCK_WAIT_SECONDS,
    CardConflict,
    CardMutationLockTimeout,
    DelegatedCardService,
    replace_state,
)
from connection_hub.delegated_credentials.cards.store import (
    BundleStorageDelegatedCardStore,
    CardStorageError,
)
from connection_hub.delegated_credentials.durable_io import write_json_atomic

SUBJECT_HASH = hashlib.sha256(b"platform-user-1").hexdigest()
ACCESS_ID = "aut_abc123"
NOW = 1_780_000_000


class _Cache:
    def __init__(self) -> None:
        self.indexed: list[str] = []

    async def claim_transition(self, *args, **kwargs) -> bool:
        return True

    async def reconcile_projection(self, *args, **kwargs) -> bool:
        return False

    async def commit_projection(self, *args, **kwargs) -> bool:
        return True

    async def commit_tombstone(self, *args, **kwargs) -> bool:
        return True

    async def index_add(self, *, access_id: str, **kwargs) -> None:
        self.indexed.append(access_id)

    async def index_remove(self, *, access_id: str, **kwargs) -> None:
        if access_id in self.indexed:
            self.indexed.remove(access_id)

    async def finalize_removal(self, *args, **kwargs) -> None:
        return None

    async def read(self, *args, **kwargs):
        return None


def _authority() -> CardAuthority:
    return CardAuthority(
        access_id=ACCESS_ID,
        client_id="automation:abc",
        grantor_subject="platform-user-1",
        delegate_subject="integration:automation:abc",
        source="manual",
        card_kind=CARD_KIND_AUTOMATION,
        label="CI bot",
        card_revision=1,
        catalog_version="catalog-v1",
        state=CARD_STATE_ACTIVE,
        resource_grants={"https://example.test/mcp": ("messages:read",)},
        resource_operations={"https://example.test/mcp": ("messages.search",)},
        named_service_operations=NamedServiceSelection.none(),
        created_at=NOW,
        expires_at=NOW + 3600,
    )


def test_state_change_preserves_entry_door_and_client_metadata() -> None:
    authority = CardAuthority.from_mapping(
        {
            **_authority().to_dict(),
            "entry_resource": "https://example.test/mcp",
            "client_metadata": {
                "kdcube_agent_id": "codex:session-1",
                "kdcube_machine_id": "machine-1",
            },
        }
    )

    revoked = replace_state(authority, "revoked")

    assert revoked.entry_resource == "https://example.test/mcp"
    assert revoked.client_metadata == authority.client_metadata


@pytest.mark.parametrize(("saved", "renews"), [
    ({"expires_at": NOW + 7200, "last_issued_at": NOW + 60, "last_four": "9f2c"}, True),
    ({"expires_at": NOW + 3600, "last_four": "9f2c"}, True),
    ({"expires_at": NOW + 1800}, False),
    ({"expires_at": NOW + 7200, "state": "revoked"}, False),
    ({"expires_at": NOW + 7200, "label": "another name"}, False),
    ({"expires_at": NOW + 7200, "resource_grants": {"https://example.test/mcp": ["messages:read", "messages:send"]}}, False),
    ({"expires_at": NOW + 7200, "resource_operations": {"https://example.test/mcp": []}}, False),
    ({"expires_at": NOW + 7200, "properties": {"role": "worker"}}, False),
])
@pytest.mark.asyncio
async def test_only_a_new_key_and_a_later_end_is_a_renewal(tmp_path, saved, renews):
    """W2538: a save that changes any right, name or state is a change, and is announced as before."""
    said = []

    class _Hearing(_Cache):
        async def claim_transition(self, *args, renewed=False, **kwargs) -> bool:
            said.append(renewed)
            return True

        async def commit_projection(self, *args, renewed=False, **kwargs) -> bool:
            said.append(renewed)
            return True

    @asynccontextmanager
    async def mutation_lock(**_kwargs):
        yield {}

    service = DelegatedCardService(store=BundleStorageDelegatedCardStore(tmp_path), cache=_Hearing(),
                                   mutation_lock=mutation_lock)
    await service.commit(_authority(), subject_hash=SUBJECT_HASH, expected_revision=0, now=NOW)
    after = CardAuthority.from_mapping({**_authority().to_dict(), "card_revision": 2, **saved})
    await service.commit(after, subject_hash=SUBJECT_HASH, expected_revision=1, now=NOW + 60)
    assert said == [False, False, renews, renews]


def test_an_ended_card_that_gets_a_new_key_is_a_change() -> None:
    held = _authority()
    after = CardAuthority.from_mapping({**held.to_dict(), "card_revision": 2, "expires_at": NOW + 9000})
    assert only_renews(held, after, now=NOW + 60)
    assert not only_renews(held, after, now=NOW + 3600)


@pytest.mark.skipif(os.environ.get("W661_BCORE_PG_MODE") == "1",
                    reason="asserts the exact host-lock arguments; the PG-mode harness wraps the host lock")
@pytest.mark.asyncio
async def test_service_uses_host_lock_and_commits_authority(tmp_path):
    calls = []

    @asynccontextmanager
    async def mutation_lock(**kwargs):
        calls.append(kwargs)
        yield {"owner": "test"}

    store = BundleStorageDelegatedCardStore(tmp_path)
    cache = _Cache()
    service = DelegatedCardService(
        store=store,
        cache=cache,
        mutation_lock=mutation_lock,
    )

    pointer = await service.commit(
        _authority(), subject_hash=SUBJECT_HASH, expected_revision=0, now=NOW
    )

    assert pointer.card_revision == 1
    assert cache.indexed == [ACCESS_ID]
    assert calls == [
        {
            "lock_path": store.card_path(
                subject_hash=SUBJECT_HASH, access_id=ACCESS_ID
            )
            / ".mutation.lock",
            "resource_id": f"delegated-card:{ACCESS_ID}",
            "operation": "delegated-card-mutation",
            "wait_seconds": CARD_LOCK_WAIT_SECONDS,
        }
    ]


@pytest.mark.asyncio
async def test_revoke_commits_the_supplied_audited_revision(tmp_path) -> None:
    @asynccontextmanager
    async def mutation_lock(**kwargs):
        yield {"owner": "test"}

    store = BundleStorageDelegatedCardStore(tmp_path)
    service = DelegatedCardService(
        store=store,
        cache=_Cache(),
        mutation_lock=mutation_lock,
    )
    authority = _authority()
    await service.commit(
        authority,
        subject_hash=SUBJECT_HASH,
        expected_revision=0,
        now=NOW,
    )
    audited = replace(
        replace_state(authority, CARD_STATE_REVOKED),
        provenance={"project_person_control_audit": {"action": "revoked"}},
    )

    pointer = await service.revoke(
        subject_hash=SUBJECT_HASH,
        access_id=ACCESS_ID,
        expected_revision=authority.card_revision,
        revoked_authority=audited,
    )

    current = await store.read_current_authority(
        subject_hash=SUBJECT_HASH,
        access_id=ACCESS_ID,
    )
    assert pointer is not None and pointer.card_revision == 2
    assert current is not None and current[1] == audited


@pytest.mark.asyncio
async def test_revoke_refuses_a_supplied_revision_that_changes_authority(tmp_path) -> None:
    @asynccontextmanager
    async def mutation_lock(**kwargs):
        yield {"owner": "test"}

    store = BundleStorageDelegatedCardStore(tmp_path)
    service = DelegatedCardService(
        store=store,
        cache=_Cache(),
        mutation_lock=mutation_lock,
    )
    authority = _authority()
    await service.commit(
        authority,
        subject_hash=SUBJECT_HASH,
        expected_revision=0,
        now=NOW,
    )
    invalid = replace(
        replace_state(authority, CARD_STATE_REVOKED),
        label="Rewritten while revoking",
        provenance={"project_person_control_audit": {"action": "revoked"}},
    )

    with pytest.raises(CardConflict, match="revoked_authority_invalid"):
        await service.revoke(
            subject_hash=SUBJECT_HASH,
            access_id=ACCESS_ID,
            expected_revision=authority.card_revision,
            revoked_authority=invalid,
        )

    current = await store.read_current_authority(
        subject_hash=SUBJECT_HASH,
        access_id=ACCESS_ID,
    )
    assert current is not None and current[1] == authority


@pytest.mark.asyncio
async def test_store_reads_the_first_immutable_revision_as_migration_basis(
    tmp_path,
) -> None:
    @asynccontextmanager
    async def mutation_lock(**kwargs):
        yield {"owner": "test"}

    store = BundleStorageDelegatedCardStore(tmp_path)
    service = DelegatedCardService(
        store=store,
        cache=_Cache(),
        mutation_lock=mutation_lock,
    )
    initial = _authority()
    await service.commit(initial, subject_hash=SUBJECT_HASH, expected_revision=0, now=NOW)
    await service.commit(
        CardAuthority.from_mapping(
            {
                **initial.to_dict(),
                "card_revision": 2,
                "catalog_version": "catalog-v2",
                "resource_operations": {
                    "https://example.test/mcp": ["messages.search", "messages.send"]
                },
                "operations": ["messages.search", "messages.send"],
            }
        ),
        subject_hash=SUBJECT_HASH,
        expected_revision=1,
        now=NOW + 1,
    )

    basis = await store.read_initial_authority(
        subject_hash=SUBJECT_HASH,
        access_id=ACCESS_ID,
    )

    assert basis == initial


@pytest.mark.asyncio
async def test_store_refuses_an_ambiguous_initial_revision(tmp_path) -> None:
    store = BundleStorageDelegatedCardStore(tmp_path)
    initial = _authority()
    first_time = datetime.fromtimestamp(NOW, tz=timezone.utc)
    first_name = card_revision_name(
        card_revision=1,
        content_hash=initial.content_hash(),
        updated_at=first_time,
    )
    await write_json_atomic(
        store.revision_path(
            subject_hash=SUBJECT_HASH,
            access_id=ACCESS_ID,
            revision_name=first_name,
        ),
        initial.to_dict(),
    )
    competing = CardAuthority.from_mapping(
        {**initial.to_dict(), "label": "Competing uncommitted revision"}
    )
    competing_name = card_revision_name(
        card_revision=1,
        content_hash=competing.content_hash(),
        updated_at=datetime.fromtimestamp(NOW + 1, tz=timezone.utc),
    )
    await write_json_atomic(
        store.revision_path(
            subject_hash=SUBJECT_HASH,
            access_id=ACCESS_ID,
            revision_name=competing_name,
        ),
        competing.to_dict(),
    )

    with pytest.raises(CardStorageError) as exc:
        await store.read_initial_authority(
            subject_hash=SUBJECT_HASH,
            access_id=ACCESS_ID,
        )

    assert str(exc.value) == "initial_revision_ambiguous"


@pytest.mark.asyncio
async def test_lock_timeout_is_a_card_conflict(tmp_path):
    @asynccontextmanager
    async def mutation_lock(**kwargs):
        raise CardMutationLockTimeout("busy")
        yield

    service = DelegatedCardService(
        store=BundleStorageDelegatedCardStore(tmp_path),
        cache=_Cache(),
        mutation_lock=mutation_lock,
    )

    with pytest.raises(CardConflict) as exc:
        await service.commit(
            _authority(), subject_hash=SUBJECT_HASH, expected_revision=0, now=NOW
        )

    assert exc.value.reason == "card_mutation_lock_timeout"


def test_v1_card_keeps_flat_authority_and_next_write_is_resource_qualified() -> None:
    legacy = _authority().to_dict()
    legacy["schema"] = CARD_AUTHORITY_SCHEMA_V1
    legacy["resource_grants"] = {
        "https://a.example/mcp": ["messages:read"],
        "https://b.example/mcp": ["messages:read"],
    }
    legacy["operations"] = ["search"]
    legacy.pop("resource_operations")

    migrated = CardAuthority.from_mapping(legacy)

    assert migrated.resource_operations == {
        "https://a.example/mcp": ("search",),
        "https://b.example/mcp": ("search",),
    }
    rewritten = migrated.to_dict()
    assert rewritten["schema"] == CARD_AUTHORITY_SCHEMA
    assert rewritten["resource_operations"] == {
        "https://a.example/mcp": ["search"],
        "https://b.example/mcp": ["search"],
    }


def test_v7_requires_explicit_kind_while_v6_is_classified_for_migration() -> None:
    current = _authority().to_dict()
    current.pop("card_kind")
    with pytest.raises(CardRecordError, match="card_kind_invalid"):
        CardAuthority.from_mapping(current)

    current["schema"] = CARD_AUTHORITY_SCHEMA_V6
    migrated = CardAuthority.from_mapping(current)
    assert migrated.card_kind == CARD_KIND_AUTOMATION
    assert migrated.to_dict()["card_kind"] == CARD_KIND_AUTOMATION


@pytest.mark.asyncio
async def test_v1_current_pointer_hash_is_verified_before_projection(tmp_path) -> None:
    store = BundleStorageDelegatedCardStore(tmp_path)
    legacy = _authority().to_dict()
    legacy["schema"] = CARD_AUTHORITY_SCHEMA_V1
    legacy["resource_grants"] = {
        "https://a.example/mcp": ["messages:read"],
        "https://b.example/mcp": ["messages:read"],
    }
    legacy["operations"] = ["search"]
    legacy.pop("resource_operations")
    content_hash = card_authority_payload_hash(legacy)
    updated_at = datetime.fromtimestamp(NOW, tz=timezone.utc)
    revision_name = card_revision_name(
        card_revision=1,
        content_hash=content_hash,
        updated_at=updated_at,
    )
    migrated = CardAuthority.from_mapping(legacy)
    pointer = CardCurrentPointer.for_revision(
        migrated,
        revision_name=revision_name,
        content_hash=content_hash,
        updated_at=updated_at,
    )
    await write_json_atomic(
        store.revision_path(
            subject_hash=SUBJECT_HASH,
            access_id=ACCESS_ID,
            revision_name=revision_name,
        ),
        legacy,
    )
    await write_json_atomic(
        store.current_path(subject_hash=SUBJECT_HASH, access_id=ACCESS_ID),
        pointer.to_dict(),
    )

    loaded = await store.read_current_authority(
        subject_hash=SUBJECT_HASH,
        access_id=ACCESS_ID,
    )

    assert loaded is not None
    assert loaded[1].resource_operations == {
        "https://a.example/mcp": ("search",),
        "https://b.example/mcp": ("search",),
    }
