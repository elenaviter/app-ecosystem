"""The OAuth issuance plan holds Card version LINKS, never Card bodies.

Operator rule: "each card has it data ONCE. others LINK". The plan's original is the committed version
current.json names; its candidate is written once as its own txn-tagged version file, hidden behind a
staging tag no transaction has (cards/version_link.py). The stores are real.

DSN- and Redis-gated (CONNECTION_HUB_TEST_POSTGRES_DSN, REDIS_URL).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import importlib.util

import pytest

from connection_hub.delegated_credentials.cards import version_link as links
from connection_hub.delegated_credentials.cards.model import CardAuthority, CardRecordError
from connection_hub.delegated_credentials.oauth.authority_schema import TABLE_ISSUANCE_PLANS
from connection_hub.delegated_credentials.oauth.bearers import bearer_sha256
from connection_hub.delegated_credentials.oauth_issuance import IssuanceRefused
from test_original_issuance import _begin, _card, _reserve, _world

def authority_body(link):
    """Any mapping with a Card's fields is not a link."""
    return {**link, "operations": [], "resource_grants": {}}


_BODY_FIELDS = {"operations", "resource_grants", "resource_operations", "properties", "client_metadata"}


async def _stored(w, plan):
    stored = await w.authority.read_issuance_plan(plan.transaction_id)
    assert stored is not None
    return stored["plan"]


def _assert_no_bodies(value):
    """No Card body anywhere in the stored plan: not in its intent, not as a top-level authority copy."""
    assert not {"operations", "resource_grants", "resource_operations"} & set(value)
    intent = value["intent"]
    for which in ("original", "candidate"):
        item = intent[which]
        assert item is None or links.is_version_link(item), (which, item)
        assert item is None or not set(item) & _BODY_FIELDS


def _owners(plan):
    """A begun plan's candidate owners: its staging tag, or (once lane 3's record adopted it) its
    transaction, member 0 of a first-consent group."""
    from connection_hub.delegated_credentials.cards.transaction_store import member_transaction_id

    return {links.staging_tag("oauth-issuance-candidate", plan.decision_request_id),
            plan.transaction_id, member_transaction_id(plan.transaction_id, 0)}


async def _complete(w, plan):
    tokens = await _reserve(w, plan)
    return await w.service.complete_oauth_issuance(transaction_id=plan.transaction_id,
                                                   expect={s: bearer_sha256(t) for s, t in tokens.items()})


@pytest.mark.asyncio
async def test_a_first_consent_plan_links_a_hidden_candidate_version_and_commits_it(tmp_path):
    async with _world(tmp_path) as w:
        plan = await _begin(w)
        stored = await _stored(w, plan)
        _assert_no_bodies(stored)
        assert stored["intent"]["original"] is None  # group creation: no original
        link = stored["intent"]["candidate"]
        assert link["card_revision"] == plan.candidate_revision == 1
        assert link["content_hash"] == plan.card_content_hash
        tag = links.staging_tag("oauth-issuance-candidate", plan.decision_request_id)
        # The candidate exists ONCE as its own version file, hidden: never a serving read, never current.
        assert await w.store.read_revision(subject_hash=w.subject_hash, access_id=plan.access_id,
                                           revision_name=link["revision_name"]) is None
        assert await _card(w, plan.access_id) is None
        loaded = await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                          link=link, owners=_owners(plan))
        assert loaded.content_hash() == plan.card_content_hash
        result = await _complete(w, plan)
        assert (result.state, result.card_revision) == ("committed", 1)
        assert (await _card(w, plan.access_id)).content_hash() == plan.card_content_hash


@pytest.mark.asyncio
async def test_a_reconsent_plan_links_the_committed_original_by_its_pointer(tmp_path):
    async with _world(tmp_path) as w:
        first = await _begin(w)
        assert (await _complete(w, first)).state == "committed"
        pointer, _authority = await w.store.read_current_authority(subject_hash=w.subject_hash,
                                                                   access_id=first.access_id)
        plan = await _begin(w, request="exchange-2", scopes=["memories:read", "memories:write"])
        stored = await _stored(w, plan)
        _assert_no_bodies(stored)
        assert stored["intent"]["original"] == links.pointer_link(pointer)
        assert (await _complete(w, plan)).state == "committed"
        assert (await _card(w, plan.access_id)).card_revision == plan.candidate_revision


@pytest.mark.asyncio
async def test_a_card_written_by_an_earlier_version_is_issued_anew(tmp_path):
    async with _world(tmp_path) as w:
        whole = CardAuthority.to_dict
        with pytest.MonkeyPatch.context() as then:   # Cards got this field later
            then.setattr(CardAuthority, "to_dict", lambda card: {
                name: value for name, value in whole(card).items() if name != "entry_resource"})
            first = await _begin(w)
            assert (await _complete(w, first)).state == "committed"
        pointer, read = await w.store.read_current_authority(subject_hash=w.subject_hash, access_id=first.access_id)
        assert read.content_hash() != pointer.content_hash, "else this Card is not one from before"
        plan = await _begin(w, request="exchange-2", scopes=["memories:read", "memories:write"])
        assert (await _complete(w, plan)).state == "committed"
        assert (await _card(w, plan.access_id)).card_revision == plan.candidate_revision


@pytest.mark.asyncio
async def test_a_changed_candidate_version_file_is_refused_by_name(tmp_path):
    async with _world(tmp_path) as w:
        plan = await _begin(w)
        link = (await _stored(w, plan))["intent"]["candidate"]
        path = w.store.revision_path(subject_hash=w.subject_hash, access_id=plan.access_id,
                                     revision_name=link["revision_name"])
        payload = json.loads(path.read_text())
        payload["client_label"] = "changed after the plan"
        path.write_text(json.dumps(payload))
        with pytest.raises(IssuanceRefused) as refused:
            await _complete(w, plan)
        assert refused.value.reason == "issuance_plan_card_unavailable"


@pytest.mark.asyncio
async def test_a_legacy_plan_that_stored_bodies_still_completes(tmp_path):
    """A v1 plan in flight across the upgrade keeps working until its decision finishes."""
    async with _world(tmp_path) as w:
        plan = await _begin(w)
        stored = await _stored(w, plan)
        tag = links.staging_tag("oauth-issuance-candidate", plan.decision_request_id)
        body = await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                        link=stored["intent"]["candidate"], owners=_owners(plan))
        legacy = {**stored, "intent": {key: value for key, value in stored["intent"].items() if key != "card_kind"}}
        legacy["intent"]["candidate"] = body.to_dict()
        async with w.pool.acquire() as connection:
            await connection.execute(
                f"UPDATE {w.authority.schema}.{TABLE_ISSUANCE_PLANS} SET plan=($1::text)::jsonb "
                "WHERE decision_request_id=$2", json.dumps(legacy), plan.decision_request_id)
        assert (await _complete(w, plan)).state == "committed"


@pytest.mark.asyncio
async def test_the_version_link_helper_refuses_a_wrong_marker_card_or_shape(tmp_path):
    async with _world(tmp_path) as w:
        plan = await _begin(w)
        link = (await _stored(w, plan))["intent"]["candidate"]
        for bad in ({**link, "extra": 1}, {**link, "card_revision": 0}, {**link, "content_hash": "x" * 64},
                    {**link, "revision_name": "../escape.json"}, authority_body(link)):
            assert not links.is_version_link(bad)
        with pytest.raises(CardRecordError, match="version_link_marker_mismatch"):
            await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id, link=link,
                                     marker=links.staging_tag("another", "request"))
        with pytest.raises(CardRecordError):
            await links.load_version(w.store, subject_hash=w.subject_hash, access_id="another-card", link=link)
        # A retry of the same write (same at, same tag) reuses the one file.
        tag = links.staging_tag("oauth-issuance-candidate", plan.decision_request_id)
        authority = await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                             link=link, owners=_owners(plan))
        with pytest.raises(CardRecordError, match="version_link_marker_mismatch"):  # Spark N2
            await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id, link=link)
        at = datetime(2026, 10, 10, 22, 0, tzinfo=timezone.utc)
        first = await links.write_hidden_version(w.store, subject_hash=w.subject_hash, authority=authority, at=at,
                                                 tag=links.staging_tag("retry", "r"))
        again = await links.write_hidden_version(w.store, subject_hash=w.subject_hash, authority=authority, at=at,
                                                 tag=links.staging_tag("retry", "r"))
        assert first == again


async def _seed_legacy_v1_intent(w, plan):
    """An explicit legacy v1 intent (Card BODIES) for this plan's transaction, as written before intent v2.

    Lane 3 retires a new intent at FINISH, so the purge tests seed the files they purge instead of
    relying on a new intent to remain."""
    stored = await _stored(w, plan)
    tag = links.staging_tag("oauth-issuance-candidate", plan.decision_request_id)
    try:
        body = (await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                         link=stored["intent"]["candidate"], owners={tag},
                                         allow_unmarked=True)).to_dict()
    except CardRecordError:
        body = {"card_revision": plan.candidate_revision, "access_id": plan.access_id}
    path = w.store.root / "card-transactions" / "intents" / f"{plan.transaction_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"transaction_id": plan.transaction_id, "subject_hash": w.subject_hash,
                                "original": None, "candidate": body}))
    return path


@pytest.mark.asyncio
async def test_the_cutover_purge_deletes_only_finished_v1_intents(tmp_path):
    """One-off; a dry run lists, apply deletes; an in-flight v1 intent stays readable."""
    from connection_hub.delegated_credentials.cards.intent_purge import is_v1_intent, purge_finished_v1_intents

    async with _world(tmp_path) as w:
        done = await _begin(w)
        assert (await _complete(w, done)).state == "committed"
        pending = await _begin(w, request="exchange-in-flight")  # begun, never completed
        directory = w.store.root / "card-transactions" / "intents"
        for plan in (done, pending):
            assert is_v1_intent(json.loads((await _seed_legacy_v1_intent(w, plan)).read_text()))
        dry = await purge_finished_v1_intents(w.store, w.decisions)
        assert (dry["applied"], dry["deleted"], dry["kept_in_flight"]) \
            == (False, [done.transaction_id], [pending.transaction_id])
        assert (directory / f"{done.transaction_id}.json").exists()  # a dry run deletes nothing
        applied = await purge_finished_v1_intents(w.store, w.decisions, apply=True)
        assert applied["deleted"] == [done.transaction_id]
        assert not (directory / f"{done.transaction_id}.json").exists()
        assert (directory / f"{pending.transaction_id}.json").exists()
        assert "original" not in json.dumps(applied) and "candidate" not in json.dumps(applied)  # ids only
        again = await purge_finished_v1_intents(w.store, w.decisions, apply=True)
        assert again["deleted"] == []  # idempotent


@pytest.mark.asyncio
async def test_a_hidden_version_is_never_overwritten_and_is_adopted_by_moving_only_its_marker(tmp_path):
    from connection_hub.delegated_credentials.cards.transaction_store import revision_marker_path

    async with _world(tmp_path) as w:
        plan = await _begin(w)
        stored = await _stored(w, plan)
        trusted = await w.service.read_oauth_issuance_plan(transaction_id=plan.transaction_id)
        assert (trusted.operations, trusted.resource_grants) == (plan.operations, plan.resource_grants)  # derived
        link = stored["intent"]["candidate"]
        tag = links.staging_tag("oauth-issuance-candidate", plan.decision_request_id)
        authority = await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                             link=link, owners=_owners(plan))
        at = datetime(2026, 10, 11, 0, 0, tzinfo=timezone.utc)
        other = links.staging_tag("test", "owner")
        first = await links.write_hidden_version(w.store, subject_hash=w.subject_hash, authority=authority,
                                                 at=at, tag=other)
        marker = revision_marker_path(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                      revision_name=first["revision_name"])
        path = w.store.revision_path(subject_hash=w.subject_hash, access_id=plan.access_id,
                                     revision_name=first["revision_name"])
        # A marker naming another owner refuses; nothing is rewritten.
        marker.write_text(json.dumps({"transaction_id": "f" * 64}))
        with pytest.raises(CardRecordError, match="version_link_owner_conflict"):
            await links.write_hidden_version(w.store, subject_hash=w.subject_hash, authority=authority, at=at,
                                             tag=other)
        # A corrupt file refuses; it is never overwritten.
        marker.write_text(json.dumps({"transaction_id": other}))
        original_bytes = path.read_bytes()
        path.write_text(json.dumps({**json.loads(original_bytes), "client_label": "corrupt"}))
        with pytest.raises(CardRecordError, match="revision_content_hash_mismatch"):
            await links.write_hidden_version(w.store, subject_hash=w.subject_hash, authority=authority, at=at,
                                             tag=other)
        path.write_bytes(original_bytes)
        # A replay whose marker is gone (adopted and committed) reuses the file and recreates no marker.
        marker.unlink()
        assert await links.write_hidden_version(w.store, subject_hash=w.subject_hash, authority=authority,
                                                at=at, tag=other) == first
        assert not marker.exists()
        # Adoption: the SAME file, only the marker moves; a retry is accepted; another owner refuses.
        txn = "a" * 64
        candidate_marker = revision_marker_path(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                                revision_name=first["revision_name"])
        candidate_path = w.store.revision_path(subject_hash=w.subject_hash, access_id=plan.access_id,
                                               revision_name=first["revision_name"])
        link, tag = first, other
        candidate_marker.write_text(json.dumps({"transaction_id": other}))  # staged again under its tag
        before = candidate_path.read_bytes()
        for _ in range(2):
            assert await links.adopt_hidden_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                                    link=link, from_tag=tag, to_transaction_id=txn) == link
        assert json.loads(candidate_marker.read_text()) == {"transaction_id": txn}
        assert candidate_path.read_bytes() == before
        with pytest.raises(CardRecordError, match="version_link_owner_conflict"):
            await links.adopt_hidden_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                             link=link, from_tag=tag, to_transaction_id="e" * 64)


@pytest.mark.asyncio
async def test_the_plan_reads_its_candidate_after_adoption_and_after_commit_but_never_a_foreign_owner(tmp_path):
    """r3: lane 3 adopts the candidate (txn, or member 0 of a first-consent group) and FINISH may drop the
    marker; the plan still reads exactly that file. Any other owner refuses."""
    from connection_hub.delegated_credentials.cards.transaction_store import member_transaction_id, revision_marker_path

    async with _world(tmp_path) as w:
        plan = await _begin(w)  # first consent: a group creation
        link = (await _stored(w, plan))["intent"]["candidate"]
        tag = links.staging_tag("oauth-issuance-candidate", plan.decision_request_id)
        member = member_transaction_id(plan.transaction_id, 0)
        await links.adopt_hidden_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id, link=link,
                                         from_tag=tag, to_transaction_id=member)
        trusted = await w.service.read_oauth_issuance_plan(transaction_id=plan.transaction_id)
        assert trusted.operations == plan.operations  # read by the adopted owner
        marker = revision_marker_path(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                      revision_name=link["revision_name"])
        marker.write_text(json.dumps({"transaction_id": "d" * 64}))  # a foreign owner
        with pytest.raises(IssuanceRefused) as refused:
            await w.service.read_oauth_issuance_plan(transaction_id=plan.transaction_id)
        assert refused.value.reason == "issuance_plan_card_unavailable"
        marker.write_text(json.dumps({"transaction_id": member}))
        assert (await _complete(w, plan)).state == "committed"
        marker.unlink(missing_ok=True)  # committed: the marker may go; the plan still reads its candidate
        assert (await w.service.read_oauth_issuance_plan(transaction_id=plan.transaction_id)).operations \
            == plan.operations


@pytest.mark.asyncio
async def test_a_present_json_null_version_or_marker_is_corruption_never_absence(tmp_path):
    """r4: read_json_or_none returns None for an absent file AND a present JSON null; a present
    null is refused and its bytes preserved, never overwritten, never read as "unmarked"."""
    from connection_hub.delegated_credentials.cards.transaction_store import revision_marker_path

    async with _world(tmp_path) as w:
        plan = await _begin(w)
        link = (await _stored(w, plan))["intent"]["candidate"]
        tag = links.staging_tag("oauth-issuance-candidate", plan.decision_request_id)
        authority = await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                             link=link, owners=_owners(plan))
        at = datetime(2026, 10, 11, 0, 30, tzinfo=timezone.utc)
        other = links.staging_tag("test", "null")
        written = await links.write_hidden_version(w.store, subject_hash=w.subject_hash, authority=authority,
                                                   at=at, tag=other)
        path = w.store.revision_path(subject_hash=w.subject_hash, access_id=plan.access_id,
                                     revision_name=written["revision_name"])
        path.write_text("null")
        with pytest.raises(CardRecordError, match="revision_content_hash_mismatch"):
            await links.write_hidden_version(w.store, subject_hash=w.subject_hash, authority=authority, at=at,
                                             tag=other)
        assert path.read_text() == "null"  # preserved, not repaired
        with pytest.raises(CardRecordError, match="revision_content_hash_mismatch"):
            await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id, link=written,
                                     marker=other)
        # A present null marker is not "unmarked": the committed-state read refuses it.
        marker = revision_marker_path(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                                      revision_name=link["revision_name"])
        marker.write_text("null")
        with pytest.raises(CardRecordError, match="version_link_marker_mismatch"):
            await links.load_version(w.store, subject_hash=w.subject_hash, access_id=plan.access_id, link=link,
                                     owners={tag}, allow_unmarked=True)
        assert marker.read_text() == "null"


@pytest.mark.asyncio
async def test_the_purge_apply_obeys_the_card_store_writer_guard(tmp_path):
    """r4: deletion goes through durable_io.unlink_guarded; a refusing guard refuses the purge
    and the intent stays. A dry run stays read-only either way."""
    import os

    from connection_hub.delegated_credentials import durable_io
    from connection_hub.delegated_credentials.cards.intent_purge import purge_finished_v1_intents

    async with _world(tmp_path) as w:
        done = await _begin(w)
        assert (await _complete(w, done)).state == "committed"
        path = await _seed_legacy_v1_intent(w, done)
        before = path.read_bytes()

        def refuse():
            raise PermissionError("writer guard: not the proc")

        durable_io.guard_writes_under(w.store.root, refuse)
        try:
            assert (await purge_finished_v1_intents(w.store, w.decisions))["deleted"] == [done.transaction_id]
            with pytest.raises(PermissionError):
                await purge_finished_v1_intents(w.store, w.decisions, apply=True)
            assert path.read_bytes() == before
        finally:
            durable_io._WRITE_GUARDS.pop(os.path.join(os.path.abspath(os.fspath(w.store.root)), ""), None)
        assert (await purge_finished_v1_intents(w.store, w.decisions, apply=True))["deleted"] == [done.transaction_id]
        assert not path.exists()


def test_a_staging_tag_is_structurally_outside_the_transaction_namespace():
    """r5: ``stg-`` plus a digest of a length-prefixed encoding; never 64-hex, never ambiguous."""
    import re

    tag = links.staging_tag("oauth-issuance-candidate", "a" * 64)
    assert tag.startswith("stg-") and not re.fullmatch(r"[0-9a-f]{64}", tag) and links.is_staging_tag(tag)
    assert links.staging_tag("a:b", "c") != links.staging_tag("a", "b:c")
    assert links.staging_tag("ab", "c") != links.staging_tag("a", "bc")
    with pytest.raises(CardRecordError):
        links.staging_tag("", "x")


@pytest.mark.asyncio
async def test_a_planned_version_stays_hidden_on_every_by_name_read(tmp_path):
    async with _world(tmp_path) as w:
        plan = await _begin(w)
        link = (await _stored(w, plan))["intent"]["candidate"]
        assert await w.store.read_revision(subject_hash=w.subject_hash, access_id=plan.access_id,
                                           revision_name=link["revision_name"]) is None
        assert link["revision_name"] not in [name for name in await w.store.list_revision_names(
            subject_hash=w.subject_hash, access_id=plan.access_id)
            if await w.store.read_revision(subject_hash=w.subject_hash, access_id=plan.access_id,
                                           revision_name=name) is not None]


async def _unbegun_plan(w, request):
    """A stored plan whose decision never began, already past its deadline."""
    from connection_hub.delegated_credentials.oauth_issuance import decision_request_id, original_input_digest
    from connection_hub.delegated_credentials.cards.card_participant import PARTICIPANT
    from test_original_issuance import CLIENT, GRANTOR, RESOURCE, SCOPES

    _c, _i, _d, ttl, store = w.service._issuance_parts()
    request_id = decision_request_id(scope=f"{PARTICIPANT}:oauth-issuance", grantor_subject=GRANTOR,
                                     client_id=CLIENT, original_request_id=request)
    inputs = {"client_label": "Claude Code", "scopes": SCOPES, "operations": None, "resource_grants": None,
              "resource_operations": None, "resource": RESOURCE, "access_id": "", "card_kind": "",
              "identity_scope": "", "account_scope": None, "named_service_operations": None,
              "catalog_version": "", "client_metadata": None, "properties": None, "replace_authority": True,
              "expected_card_revision": None}
    digest = original_input_digest({"grantor_subject": GRANTOR, "client_id": CLIENT, **inputs})
    planned = await w.service._plan_oauth_issuance(store=store, ttl=ttl, request=request_id, input_digest=digest,
                                                   grantor=GRANTOR, client=CLIENT, record_inputs=inputs)
    planned["draft"]["expires_at"] = 1  # its decision can no longer begin: provably unbegun
    await store.put_issuance_plan(decision_request_id=request_id, original_input_digest=digest, plan=planned,
                                  reserved_until=1)
    return request_id, planned


@pytest.mark.asyncio
async def test_the_cleanup_releases_an_unbegun_plans_candidate_once_and_that_plan_never_begins(tmp_path):
    """An unbound plan past its deadline, with no decision in the log, loses its planned file ONCE. The
    plan row stays (flagged), a begin of that request refuses issuance_plan_released, and a rerun releases 0.
    The reservation sweep still releases nothing."""
    async with _world(tmp_path) as w:
        request_id, planned = await _unbegun_plan(w, "never-begun")
        link = planned["intent"]["candidate"]
        path = w.store.revision_path(subject_hash=w.subject_hash, access_id=planned["access_id"],
                                     revision_name=link["revision_name"])
        assert path.exists()
        assert await w.service.expire_oauth_issuance_reservations() == 0
        assert await w.service.release_unbegun_oauth_issuance_plans() == 0  # OFF by default: nothing deleted
        assert path.exists()
        w.service.enable_oauth_candidate_cleanup()
        assert await w.service.release_unbegun_oauth_issuance_plans() == 1
        assert not path.exists() and _version_files(w, planned["access_id"]) == []
        stored = await w.authority.read_issuance_plan_request(request_id)
        assert stored is not None and stored["candidate_released"] is True
        assert await w.service.release_unbegun_oauth_issuance_plans() == 0
        with pytest.raises(IssuanceRefused, match="issuance_plan_released"):
            await _begin(w, request="never-begun")

@pytest.mark.asyncio
async def test_a_pending_decision_never_treats_a_missing_marker_as_committed(tmp_path):
    """No marker is accepted only when the bound decision is COMMITTED in the log."""
    from connection_hub.delegated_credentials.cards.transaction_store import revision_marker_path

    async with _world(tmp_path) as w:
        plan = await _begin(w)
        assert not (await w.decisions.read(plan.transaction_id)).terminal
        link = (await _stored(w, plan))["intent"]["candidate"]
        revision_marker_path(w.store, subject_hash=w.subject_hash, access_id=plan.access_id,
                             revision_name=link["revision_name"]).unlink()
        with pytest.raises(IssuanceRefused, match="issuance_plan_card_unavailable"):
            await w.service.read_oauth_issuance_plan(transaction_id=plan.transaction_id)


def _production_sections(w):
    """In Redis-lock mode the service already holds the real
    Redis lock, so keep it; otherwise serialize like production with the per-key asyncio lock."""
    import os

    if not (os.environ.get("W661_CARD_LOCK_R_MODE") == "1" and os.environ.get("W661_TEST_REDIS_URL")):
        _serialize_card_sections(w)


def _serialize_card_sections(w):
    """The shared test world wires a no-op Card mutation lock; production's is a per-Card flock. Tests that
    race recorders in one process use a per-Card asyncio lock so lane 3's section serializes as in production."""
    import asyncio
    from contextlib import asynccontextmanager

    service = w.store._card_intent_service
    held = {}

    @asynccontextmanager
    async def keyed_lock(*, lock_path, wait_seconds=30.0, **_kwargs):
        from connection_hub.delegated_credentials.cards.service import CardMutationLockTimeout

        lock = held.setdefault(str(lock_path), asyncio.Lock())
        try:
            await asyncio.wait_for(lock.acquire(), timeout=max(0.01, float(wait_seconds)))
        except asyncio.TimeoutError:
            raise CardMutationLockTimeout("card_mutation_lock_timeout") from None
        try:
            yield
        finally:
            lock.release()

    service._mutation_lock = keyed_lock


def _version_files(w, access_id):
    """Every version file of one Card (TEST-only listing, to prove nothing extra exists)."""
    directory = w.store.card_path(subject_hash=w.subject_hash, access_id=access_id) / "revisions"
    return sorted(path.name for path in directory.glob("card_revision_*.json")
                  if not path.name.endswith((".card-transaction.json", ".card-version.json", ".lifecycle.json",
                                             ".issuer-update.json")))


def _staged_files(w, access_id):
    """Every staging-owned candidate file of one Card (a TEST-only listing, to prove nothing extra exists)."""
    directory = w.store.card_path(subject_hash=w.subject_hash, access_id=access_id) / "revisions"
    found = []
    for marker in directory.glob("*.card-transaction.json"):
        owner = json.loads(marker.read_text()).get("transaction_id", "")
        if str(owner).startswith("stg-"):
            found.append(marker.name)
    return sorted(found)


@pytest.mark.asyncio
async def test_a_crash_before_the_plan_is_stored_is_retried_onto_the_same_file(tmp_path, monkeypatch):
    """Spark B2 (a)(c): the attempt row (clock + link) is written first; the retry rebuilds the same
    candidate at the same clock, names the same file and leaves exactly one."""
    async with _world(tmp_path) as w:
        original_put = w.authority.put_issuance_plan

        async def crash(**_kwargs):
            raise RuntimeError("synthetic crash after the candidate file, before the plan row")

        monkeypatch.setattr(w.authority, "put_issuance_plan", crash)
        with pytest.raises(RuntimeError, match="synthetic crash"):
            await _begin(w, request="crashing")
        monkeypatch.setattr(w.authority, "put_issuance_plan", original_put)
        plan = await _begin(w, request="crashing")
        link = (await _stored(w, plan))["intent"]["candidate"]
        assert _version_files(w, plan.access_id) == [link["revision_name"]]  # one file, whoever owns it now
        assert await w.authority.read_plan_attempt(plan.decision_request_id) is None  # gone once stored
        assert (await _complete(w, plan)).state == "committed"


@pytest.mark.asyncio
async def test_concurrent_planners_of_one_request_store_one_plan_and_one_file(tmp_path):
    """Spark B2 (b): the planning section serializes them; the second finds the first's plan."""
    import asyncio

    async with _world(tmp_path) as w:
        _serialize_card_sections(w)
        first, second = await asyncio.gather(_begin(w, request="raced"), _begin(w, request="raced"))
        assert first == second
        link = (await _stored(w, first))["intent"]["candidate"]
        assert _version_files(w, first.access_id) == [link["revision_name"]]


@pytest.mark.asyncio
async def test_an_aborted_decision_answers_its_outcome_after_its_adopted_candidate_is_removed(tmp_path):
    """The intent record adopted the planned candidate; lane 3's FINISH(ABORT) removes it. The outcome
    still answers ``aborted``; a plan read is closed, never served from a missing file."""
    async with _world(tmp_path) as w:
        plan = await _begin(w)
        link = (await _stored(w, plan))["intent"]["candidate"]
        path = w.store.revision_path(subject_hash=w.subject_hash, access_id=plan.access_id,
                                     revision_name=link["revision_name"])
        result = await w.service.complete_oauth_issuance(transaction_id=plan.transaction_id, expect=None)
        assert result.state == "aborted"  # nothing was reserved
        with pytest.raises(IssuanceRefused, match="issuance_decision_closed"):
            await _reserve(w, plan, slots=("access",))
        assert await w.service.release_unbegun_oauth_issuance_plans() == 0  # no cleanup in this release
        assert not path.exists() and _version_files(w, plan.access_id) == []  # lane 3 FINISH(ABORT)
        with pytest.raises(IssuanceRefused, match="issuance_decision_closed"):
            await w.service.read_oauth_issuance_plan(transaction_id=plan.transaction_id)
        assert (await w.service.complete_oauth_issuance(transaction_id=plan.transaction_id)).state == "aborted"

@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", [False, True])
async def test_an_expired_attempt_is_renewed_by_the_next_begin_and_its_old_file_discarded(tmp_path, monkeypatch,
                                                                                          cleanup):
    """The renewal is conditional on the clock read and moves to a later clock; under the request section the expired attempt's file is discarded first."""
    async with _world(tmp_path) as w:
        original_put = w.authority.put_issuance_plan

        async def crash(**_kwargs):
            raise RuntimeError("synthetic crash before the plan row")

        monkeypatch.setattr(w.authority, "put_issuance_plan", crash)
        with pytest.raises(RuntimeError):
            await _begin(w, request="abandoned")
        async with w.pool.acquire() as connection:
            stale = await connection.fetchrow(
                f"SELECT decision_request_id, candidate FROM {w.authority.schema}.connection_hub_oauth_issuance_plan_attempts")
            await connection.execute(f"UPDATE {w.authority.schema}.connection_hub_oauth_issuance_plan_attempts "
                                     "SET expires_at = to_timestamp(1), planned_at = planned_at - 7")
        stale_link = json.loads(stale["candidate"])["link"] if isinstance(stale["candidate"], str) \
            else stale["candidate"]["link"]
        monkeypatch.setattr(w.authority, "put_issuance_plan", original_put)
        w.service.enable_oauth_candidate_cleanup(cleanup)
        real_clock = w.authority.issuance_clock

        async def later():  # the renewal runs at a later second, so its candidate is a different file
            return await real_clock() + 10

        monkeypatch.setattr(w.authority, "issuance_clock", later)
        plan = await _begin(w, request="abandoned")
        assert await w.authority.read_plan_attempt(plan.decision_request_id) is None  # gone once stored
        assert (await _complete(w, plan)).state == "committed"
        current = (await _stored(w, plan))["intent"]["candidate"]["revision_name"]
        if cleanup:  # The renewing planner holds the request's section, so the old file went first
            assert _version_files(w, plan.access_id) == [current]
        else:  # OFF (default): no deletion anywhere; the old file stays hidden, never history
            assert _version_files(w, plan.access_id) == sorted([current, stale_link["revision_name"]])
            assert await w.store.read_revision(subject_hash=w.subject_hash, access_id=plan.access_id,
                                               revision_name=stale_link["revision_name"]) is None

@pytest.mark.asyncio
async def test_expiry_cleanup_keeps_an_already_begun_unbound_plan(tmp_path, monkeypatch):
    """A real begin paused AFTER the durable
    decision begin, past the real deadline; the sweep must keep the plan and its candidate (begin holds the
    planning section)."""
    import asyncio

    from connection_hub.delegated_credentials.cards.transaction_store import revision_marker_path

    async with _world(tmp_path) as w:
        coordinator, intents, decisions, _ttl, _store = w.service._issuance_parts()
        w.service.bind_card_coordinator(coordinator, intents=intents, decisions=decisions, intent_ttl_seconds=2)
        w.service.enable_oauth_candidate_cleanup()
        reached, resume, captured = asyncio.Event(), asyncio.Event(), {}
        original_begin = decisions.begin

        async def begin_then_pause(draft):
            row = await original_begin(draft)
            captured["row"] = row
            reached.set()
            await resume.wait()
            return row

        monkeypatch.setattr(decisions, "begin", begin_then_pause)
        task = asyncio.create_task(_begin(w, request="cleanup-durable-begin-gap"))
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            row = captured["row"]
            pending = await w.authority.read_issuance_plan_request(row.intent.request_id)
            plan = pending["plan"]
            link = plan["intent"]["candidate"]
            paths = (w.store.revision_path(subject_hash=w.subject_hash, access_id=plan["access_id"],
                                           revision_name=link["revision_name"]),
                     revision_marker_path(w.store, subject_hash=w.subject_hash, access_id=plan["access_id"],
                                          revision_name=link["revision_name"]))
            before = tuple(path.read_bytes() for path in paths)
            while await w.authority.issuance_clock() <= plan["draft"]["expires_at"]:
                await asyncio.sleep(0.05)
            released = await w.service.release_unbegun_oauth_issuance_plans()
            observed = (released, await w.authority.read_issuance_plan_request(plan["decision_request_id"]) is not None,
                        tuple(path.read_bytes() if path.exists() else None for path in paths) == before)
        finally:
            resume.set()
            result = (await asyncio.gather(task, return_exceptions=True))[0]
        assert observed == (0, True, True), observed
        assert not isinstance(result, Exception), type(result).__name__


@pytest.mark.asyncio
async def test_a_begin_that_stopped_before_its_binding_is_bound_by_its_retry(tmp_path, monkeypatch):
    """The begin crashed after the durable decision began, before the plan's binding: the retry's begin
    returns that same decision (replay identity) and binds it; nothing was deleted meanwhile."""
    async with _world(tmp_path) as w:
        original_bind = w.authority.bind_issuance_plan_transaction

        async def crash(**_kwargs):
            raise RuntimeError("synthetic crash before the plan's binding")

        monkeypatch.setattr(w.authority, "bind_issuance_plan_transaction", crash)
        with pytest.raises(Exception):
            await _begin(w, request="stopped-before-bind")
        assert await w.service.release_unbegun_oauth_issuance_plans() == 0
        monkeypatch.setattr(w.authority, "bind_issuance_plan_transaction", original_bind)
        plan = await _begin(w, request="stopped-before-bind")
        assert (await w.authority.read_issuance_plan_request(plan.decision_request_id))["transaction_id"] \
            == plan.transaction_id
        assert (await _complete(w, plan)).state == "committed"


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_size,planners", [(1, 1), (3, 3)])
async def test_begin_holds_no_connection_across_its_calls(tmp_path, monkeypatch, pool_size, planners):
    """Spark C1: no pool connection is held across inner calls, so a one-connection pool completes, and k
    concurrent planners of one request at max_size=k neither hang nor store more than one plan and file."""
    import asyncio

    if importlib.util.find_spec("asyncpg") is None:  # only an absent package skips; a broken install still fails
        pytest.skip("asyncpg is not installed")
    import asyncpg

    real_create_pool = asyncpg.create_pool

    def sized_pool(dsn, **kwargs):
        return real_create_pool(dsn, **{**kwargs, "min_size": 1, "max_size": pool_size})

    monkeypatch.setattr(asyncpg, "create_pool", sized_pool)
    async with _world(tmp_path) as w:
        _serialize_card_sections(w)
        results = await asyncio.wait_for(asyncio.gather(*(_begin(w, request="pooled") for _ in range(planners))),
                                         timeout=60)
        assert all(result == results[0] for result in results)
        link = (await _stored(w, results[0]))["intent"]["candidate"]
        assert _version_files(w, results[0].access_id) == [link["revision_name"]]
        assert (await asyncio.wait_for(_complete(w, results[0]), timeout=60)).state == "committed"


@pytest.mark.asyncio
async def test_the_issuance_record_adopts_the_planned_candidate_so_each_version_exists_once(tmp_path):
    """Wiring (lane 4 on lane 3): the plan's candidate file IS the version STAGE commits; one file per
    revision, adopted by the real transaction (member 0 of a first-consent group), never a second copy."""
    from connection_hub.delegated_credentials.cards.transaction_store import member_transaction_id, revision_marker_path

    async with _world(tmp_path) as w:
        first = await _begin(w)
        link = (await _stored(w, first))["intent"]["candidate"]
        marker = revision_marker_path(w.store, subject_hash=w.subject_hash, access_id=first.access_id,
                                      revision_name=link["revision_name"])
        assert json.loads(marker.read_text()) == {"transaction_id": member_transaction_id(first.transaction_id, 0)}
        assert (await _complete(w, first)).state == "committed"
        assert _version_files(w, first.access_id) == [link["revision_name"]]
        current = await w.store.read_current_authority(subject_hash=w.subject_hash, access_id=first.access_id)
        assert current[0].revision_name == link["revision_name"]
        second = await _begin(w, request="exchange-2", scopes=["memories:read", "memories:write"])
        link2 = (await _stored(w, second))["intent"]["candidate"]
        assert (await _complete(w, second)).state == "committed"
        assert _version_files(w, second.access_id) == sorted([link["revision_name"], link2["revision_name"]])
        assert (await w.service.read_oauth_issuance_plan(transaction_id=second.transaction_id)).operations \
            == second.operations


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["pin_select", "before_record", "before_write"])
async def test_a_planner_whose_attempt_another_planner_consumed_replays_the_stored_plan(tmp_path, monkeypatch, gap):
    """No lock is held, so planner B can run the whole begin (plan, store, delete attempt, begin,
    record, bind) inside planner A's gap. A then replays B's stored plan: no TypeError, no second file."""
    async with _world(tmp_path) as w:
        store = w.authority
        original_pin, original_record = store.pin_plan_attempt, store.record_attempt_candidate
        state = {"b": None, "armed": True}

        async def run_b():
            state["armed"] = False
            state["b"] = await _begin(w, request="consumed")

        async def pin(**kwargs):
            clock = await original_pin(**kwargs)
            if state["armed"] and gap == "pin_select":
                await run_b()
                return await store.read_plan_attempt(kwargs["decision_request_id"])  # the SELECT after B: None
            if state["armed"] and gap == "before_record":
                await run_b()
            return clock

        async def record(**kwargs):
            done = await original_record(**kwargs)
            if state["armed"] and gap == "before_write":
                await run_b()
            return done

        monkeypatch.setattr(store, "pin_plan_attempt", pin)
        monkeypatch.setattr(store, "record_attempt_candidate", record)
        first = await _begin(w, request="consumed")
        assert state["b"] is not None and first == state["b"]
        link = (await _stored(w, first))["intent"]["candidate"]
        assert _version_files(w, first.access_id) == [link["revision_name"]]
        assert await store.read_plan_attempt(first.decision_request_id) is None
        assert (await _complete(w, first)).state == "committed"


@pytest.mark.asyncio
async def test_a_foreign_owner_on_the_planned_file_is_still_refused_with_no_stored_plan(tmp_path, monkeypatch):
    """r11 replays only THIS request's stored plan: a planned file owned by anyone else, with no stored plan,
    still refuses version_link_owner_conflict (never loosened into a replay)."""
    async with _world(tmp_path) as w:
        store = w.authority
        from connection_hub.delegated_credentials.cards.transaction_store import revision_marker_path

        original_record = store.record_attempt_candidate
        seen = {}

        async def record_then_foreign_owner(**kwargs):
            done = await original_record(**kwargs)
            seen["request"] = kwargs["decision_request_id"]
            link = kwargs["candidate"]["link"]
            marker = revision_marker_path(w.store, subject_hash=kwargs["candidate"]["subject_hash"],
                                          access_id=kwargs["candidate"]["access_id"],
                                          revision_name=link["revision_name"])
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({"transaction_id": "f" * 64}))
            return done

        monkeypatch.setattr(store, "record_attempt_candidate", record_then_foreign_owner)
        with pytest.raises(CardRecordError, match="version_link_owner_conflict"):
            await _begin(w, request="foreign")
        assert await store.read_issuance_plan_request(seen["request"]) is None  # no plan stored, none replayed


@pytest.mark.asyncio
@pytest.mark.parametrize("run_cleanup", [False, True])
async def test_w704_the_cleanup_skips_a_planner_paused_after_its_attempt(tmp_path, monkeypatch, run_cleanup):
    """The attempt-sweep gap, with a lock that serializes like production: a planner paused after its
    attempt row (inside its request section) past the attempt's deadline. The cleanup only TRIES the section,
    finds it busy and skips: the file, its marker and the attempt row all survive."""
    import asyncio

    from connection_hub.delegated_credentials.cards.transaction_store import revision_marker_path

    async with _world(tmp_path) as w:
        _production_sections(w)
        coordinator, intents, decisions, _ttl, _store = w.service._issuance_parts()
        w.service.bind_card_coordinator(coordinator, intents=intents, decisions=decisions, intent_ttl_seconds=2)
        reached, resume, captured = asyncio.Event(), asyncio.Event(), {}
        original_record = w.authority.record_attempt_candidate

        async def record_then_pause(**kwargs):
            done = await original_record(**kwargs)
            captured.update(kwargs)
            reached.set()
            await resume.wait()
            return done

        async def crash_before_plan(**_kwargs):
            raise RuntimeError("synthetic crash after file write before plan row")

        monkeypatch.setattr(w.authority, "record_attempt_candidate", record_then_pause)
        monkeypatch.setattr(w.authority, "put_issuance_plan", crash_before_plan)
        task = asyncio.create_task(_begin(w, request="w704-paused-planner"))
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            request = captured["decision_request_id"]
            if run_cleanup:
                while not (await w.authority.read_plan_attempt(request))["expired"]:
                    await asyncio.sleep(0.05)
                assert await w.service.release_unbegun_oauth_issuance_plans() == 0  # busy: skipped
        finally:
            resume.set()
            result = (await asyncio.gather(task, return_exceptions=True))[0]
        assert isinstance(result, RuntimeError)
        recorded = captured["candidate"]
        names = dict(subject_hash=recorded["subject_hash"], access_id=recorded["access_id"],
                     revision_name=recorded["link"]["revision_name"])
        assert w.store.revision_path(**names).exists() and revision_marker_path(w.store, **names).exists()
        assert await w.authority.read_plan_attempt(request) is not None


@pytest.mark.asyncio
async def test_w704_the_cleanup_releases_a_crashed_attempts_file_once_and_a_retry_plans_anew(tmp_path, monkeypatch):
    """A crash after the candidate file, before the plan row: once the attempt expires and nobody holds the
    request, the cleanup deletes that file (staging-owned only), then claims the row. A rerun releases 0, and
    a later begin of the same request plans at a new clock and completes."""
    import asyncio

    async with _world(tmp_path) as w:
        _production_sections(w)
        coordinator, intents, decisions, _ttl, _store = w.service._issuance_parts()
        w.service.bind_card_coordinator(coordinator, intents=intents, decisions=decisions, intent_ttl_seconds=2)
        w.service.enable_oauth_candidate_cleanup()
        original_put = w.authority.put_issuance_plan

        async def crash(**_kwargs):
            raise RuntimeError("synthetic crash before the plan row")

        monkeypatch.setattr(w.authority, "put_issuance_plan", crash)
        with pytest.raises(RuntimeError):
            await _begin(w, request="w704-crashed")
        monkeypatch.setattr(w.authority, "put_issuance_plan", original_put)
        async with w.pool.acquire() as connection:
            row = await connection.fetchrow(
                f"SELECT decision_request_id, candidate FROM {w.authority.schema}.connection_hub_oauth_issuance_plan_attempts")
        request = str(row["decision_request_id"])
        recorded = json.loads(row["candidate"]) if isinstance(row["candidate"], str) else dict(row["candidate"])
        path = w.store.revision_path(subject_hash=recorded["subject_hash"], access_id=recorded["access_id"],
                                     revision_name=recorded["link"]["revision_name"])
        assert path.exists()
        while not (await w.authority.read_plan_attempt(request))["expired"]:
            await asyncio.sleep(0.05)
        assert await w.service.release_unbegun_oauth_issuance_plans() == 1
        assert not path.exists() and _version_files(w, recorded["access_id"]) == []
        assert await w.authority.read_plan_attempt(request) is None
        assert await w.service.release_unbegun_oauth_issuance_plans() == 0
        plan = await _begin(w, request="w704-crashed")
        assert (await _complete(w, plan)).state == "committed"
        assert _version_files(w, plan.access_id) == [(await _stored(w, plan))["intent"]["candidate"]["revision_name"]]


@pytest.mark.asyncio
async def test_w704_the_cleanup_never_touches_a_begun_or_bound_plan(tmp_path):
    """A plan whose decision began and bound is never selected, even past its deadline: its adopted file stays."""
    async with _world(tmp_path) as w:
        _production_sections(w)
        w.service.enable_oauth_candidate_cleanup()
        plan = await _begin(w, request="w704-bound")
        link = (await _stored(w, plan))["intent"]["candidate"]
        async with w.pool.acquire() as connection:
            await connection.execute(f"UPDATE {w.authority.schema}.connection_hub_oauth_issuance_plans "
                                     "SET reserved_until = to_timestamp(1)")
        assert await w.service.release_unbegun_oauth_issuance_plans() == 0
        assert _version_files(w, plan.access_id) == [link["revision_name"]]  # adopted file kept
        stored = await w.authority.read_issuance_plan_request(plan.decision_request_id)
        assert stored["transaction_id"] == plan.transaction_id and stored["candidate_released"] is False


@pytest.mark.asyncio
async def test_w704_a_second_planner_of_the_same_request_waits_and_never_overtakes(tmp_path, monkeypatch):
    """The overtaking cases and the replay refusals: under the request section
    no planner can run inside another's gap. While the first planner is paused after its attempt row, a second
    begin of the same request waits on the section (here with a short wait: issuance_request_busy, retryable)
    and writes nothing; once the first completes, the retry replays the one stored plan."""
    import asyncio

    async with _world(tmp_path) as w:
        _production_sections(w)
        service = w.store._card_intent_service
        original_section = service.oauth_request_section
        short = {"on": False}

        def section(request, *, wait_seconds=30.0):
            return original_section(request, wait_seconds=0.3 if short["on"] else wait_seconds)

        monkeypatch.setattr(service, "oauth_request_section", section)
        reached, resume = asyncio.Event(), asyncio.Event()
        original_record = w.authority.record_attempt_candidate

        async def record_then_pause(**kwargs):
            done = await original_record(**kwargs)
            reached.set()
            await resume.wait()
            return done

        monkeypatch.setattr(w.authority, "record_attempt_candidate", record_then_pause)
        primary = asyncio.create_task(_begin(w, request="w704-no-overtake"))
        try:
            await asyncio.wait_for(reached.wait(), timeout=10)
            short["on"] = True
            with pytest.raises(IssuanceRefused, match="issuance_request_busy") as refused:
                await _begin(w, request="w704-no-overtake")
            assert refused.value.retryable
        finally:
            resume.set()
            first = (await asyncio.gather(primary, return_exceptions=True))[0]
        assert not isinstance(first, Exception), repr(first)
        short["on"] = False
        assert await _begin(w, request="w704-no-overtake") == first
        link = (await _stored(w, first))["intent"]["candidate"]
        assert _version_files(w, first.access_id) == [link["revision_name"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_at", [None, "delete", "finish"])
async def test_w704_the_cleanup_claims_before_it_deletes_and_a_crash_after_the_claim_is_finished(
        tmp_path, monkeypatch, crash_at):
    """The row is CLAIMED (one conditional statement) before any file is deleted, and
    finished after. A crash after the claim (before or after the delete) leaves a claimed row that keeps the
    plan out of begin (issuance_plan_released) and that the next run finishes, exactly once."""
    async with _world(tmp_path) as w:
        _production_sections(w)
        w.service.enable_oauth_candidate_cleanup()
        request_id, planned = await _unbegun_plan(w, "w704-claim-order")
        link = planned["intent"]["candidate"]
        path = w.store.revision_path(subject_hash=w.subject_hash, access_id=planned["access_id"],
                                     revision_name=link["revision_name"])
        order = []
        real_claim, real_discard = w.authority.claim_unbegun_plan_candidate, w.service._discard_planned_candidate
        real_finish = w.authority.finish_released_plan_candidate

        async def claim(request):
            order.append("claim")
            return await real_claim(request)

        async def discard(recorded, request):
            order.append("delete")
            if crash_at == "delete":
                raise RuntimeError("synthetic crash before the delete")
            return await real_discard(recorded, request)

        async def finish(request):
            order.append("finish")
            if crash_at == "finish":
                raise RuntimeError("synthetic crash before the finish")
            return await real_finish(request)

        monkeypatch.setattr(w.authority, "claim_unbegun_plan_candidate", claim)
        monkeypatch.setattr(w.service, "_discard_planned_candidate", discard)
        monkeypatch.setattr(w.authority, "finish_released_plan_candidate", finish)
        if crash_at is None:
            assert await w.service.release_unbegun_oauth_issuance_plans() == 1
        else:
            with pytest.raises(RuntimeError, match="synthetic crash"):
                await w.service.release_unbegun_oauth_issuance_plans()
        assert order[:3] == ["claim", "delete", "finish"][:len(order[:3])] and order[0] == "claim"
        stored = await w.authority.read_issuance_plan_request(request_id)
        assert stored["candidate_released"] is True  # claimed in every case: begin refuses from here on
        with pytest.raises(IssuanceRefused, match="issuance_plan_released"):
            await _begin(w, request="w704-claim-order")
        crash_at = None  # the next run (no crash) finishes the claimed row
        expected = 0 if order[1:2] == ["delete"] and not path.exists() else 1
        assert await w.service.release_unbegun_oauth_issuance_plans() == expected
        assert not path.exists() and _version_files(w, planned["access_id"]) == []
        assert (await w.authority.read_issuance_plan_request(request_id))["candidate_gone"] is True
        assert await w.service.release_unbegun_oauth_issuance_plans() == 0
