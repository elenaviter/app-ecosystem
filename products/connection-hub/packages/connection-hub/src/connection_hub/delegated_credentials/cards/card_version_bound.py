# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Bound-stage owning lock composition. Never plan a new stage outside its fences."""
from __future__ import annotations

from typing import Any, Mapping

from .model import CardAuthority
from .store import VERSION_RECORD_KEY
from .model import card_revision_name
from ..durable_io import read_json_or_none
from .transaction_store import (
    CardTransactionRefused, _answer, _published_by_links, _require_binding,
    card_version_effects_complete, card_version_stage, read_card_version_marker,
)


async def stage_bound(service: Any, *, txn: str, request_digest: str, evidence: Mapping[str, Any],
                      build: Any, active_catalog: Any, now: Any, binding: Any,
                      request_id: str, actor: Any, catalog: Any) -> dict[str, Any]:
    """The signed dependency set is complete or new planning refuses, before any write.

    No lock-set expansion is attempted. A newly discovered dependency changes
    the full binding and is refused by build(), then the caller may preview anew.
    Stored staging uncertainty belongs to existing outcome/rollback recovery;
    it is never replanned using an expired or refreshed token.
    """
    expected = [*evidence["members"], *evidence["reads"]]
    keys = [(row["card"]["subject_hash"], row["card"]["access_id"]) for row in expected]
    if len(set(keys)) != len(keys):
        raise CardTransactionRefused("save_preview_invalid")
    links = [{"subject_hash": row["card"]["subject_hash"], "access_id": row["card"]["access_id"],
              "version": row["base_version"] + 1, "checksum": row["candidate_checksum"]}
             for row in evidence["members"]]
    async with service._txn_section(txn), service._card_version_sections(keys):
        marker = await read_card_version_marker(service._store, txn)
        if marker is not None:
            _require_binding(marker, binding)
            if (marker.get("request_digest") != request_digest or marker.get("at") != now.isoformat()
                    or marker.get("stage_evidence") != {"binding_id": evidence["binding_id"],
                                                         "request_digest": request_digest}):
                raise CardTransactionRefused("stage_txn_conflict")
            recorded_keys = {(m["subject_hash"], m["access_id"])
                             for m in marker["members"] + marker.get("reads", [])}
            if recorded_keys != set(keys):
                raise CardTransactionRefused("stage_txn_conflict")
            if marker["state"] == "rolled_back":
                raise CardTransactionRefused("txn_closed")
            if marker["state"] == "staging":
                raise CardTransactionRefused("effects_pending")
            if marker["state"] == "published":
                # A partially finished PUBLISH is not a successful historical outcome.
                if not card_version_effects_complete(marker):
                    raise CardTransactionRefused("effects_pending")
                # The authoritative outcome path checks remaining reservation cleanup too.
                from .transaction_store import card_version_outcome
                result = await card_version_outcome(service._store, txn=txn, binding=binding)
                return {"kind": "outcome", **result}
            for row in marker["members"]:
                raw = await read_json_or_none(service._store.revision_path(subject_hash=row["subject_hash"],
                    access_id=row["access_id"], revision_name=row["revision_name"]))
                if not isinstance(raw, dict):
                    raise CardTransactionRefused("effects_pending")
                raw.pop(VERSION_RECORD_KEY, None)
                stored = CardAuthority.from_mapping(raw)
                if stored.content_hash() != row["content_hash"]:
                    raise CardTransactionRefused("effects_pending")
            return {"kind": "staged", "members": _answer(marker)}
        # Completed PUBLISH removes its marker, but each immutable version keeps the exact bound
        # stage identity. It remains replayable even after a later Card version becomes current.
        found = []
        for row in links:
            name = card_revision_name(card_revision=row["version"], content_hash=row["checksum"],
                                      updated_at=now, txn=txn)
            record = await service._store.read_version_record(subject_hash=row["subject_hash"],
                                                               access_id=row["access_id"], revision_name=name)
            if record is None:
                continue
            if (record.get("txn") != txn or record.get("binding") != binding
                    or record.get("stage_evidence") != {"binding_id": evidence["binding_id"],
                                                         "request_digest": request_digest}):
                raise CardTransactionRefused("stage_txn_conflict")
            found.append(row)
        if found:
            if len(found) != len(links) or not await _published_by_links(
                    service._store, txn=txn, links=links, at=now, binding=binding):
                raise CardTransactionRefused("effects_pending")
            from .transaction_store import card_version_outcome
            result = await card_version_outcome(service._store, txn=txn, binding=binding, links=links, at=now)
            return {"kind": "outcome", **result}
        material = await build()  # current clock, full planner, catalog, policy, content and effect checks
        members = [(m["subject_hash"], m["access_id"], m["base_version"], CardAuthority.from_mapping(m["value"]))
                   for m in material["members"]]
        reads = [(r["card"]["subject_hash"], r["card"]["access_id"], r["version"])
                 for r in material["reads"]]
        if {(m[0], m[1]) for m in members} | {(r[0], r[1]) for r in reads} != set(keys):
            raise CardTransactionRefused("save_preview_stale")
        answer = await card_version_stage(
            service._store, txn=txn, request_digest=request_digest, catalog=catalog, members=members,
            now=now, effects=material["effects"], request_id=request_id, actor=actor,
            prepare=material["prepare"], binding=binding, active_catalog=active_catalog, reads=reads,
            stage_evidence={"binding_id": evidence["binding_id"], "request_digest": request_digest},
            before_admission=material["before_admission"])
        return {"kind": "staged", "members": answer}
