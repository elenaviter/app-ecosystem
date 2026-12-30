# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.admission import sign_admission_request
from hub_services import hub_service

rights = hub_service("application_rights")


def test_changes_use_only_the_three_allowed_selectors():
    rows = [
        {"id": "scope", "scope_ref": "library", "subject": ""},
        {"id": "member", "scope_ref": "library", "subject": "ana"},
        {"id": "person", "scope_ref": "", "subject": "ana"},
    ]
    invalid_scope = {"id": "everybody", "scope_ref": "", "subject": ""}
    assert rights._read_changes([invalid_scope, *rows]) == (
        [rights.RightChange(**row) for row in rows], ["everybody"],
    )
    for bad in (
        [],
        rows * 67,
        [{"id": "renamed", "project_ref": "library", "subject": ""}],
        [{**rows[1], "application": "some-other-app"}],
        [{**rows[1], "subject": "ana "}, rows[0]],
        [{**rows[1], "id": 8}],
    ):
        with pytest.raises(ValueError, match="application_rights_change"):
            rights._read_changes(bad)


def test_only_the_configured_application_can_announce_a_signed_change():
    async def body():
        seen = []
        nonces = set()

        async def announce(*, application, changes):
            seen.append((application, changes))
            return [change.id for change in changes]

        async def claim_nonce(*, service_id, nonce, ttl_seconds):
            assert ttl_seconds > 0
            claim = (service_id, nonce)
            if claim in nonces:
                return False
            nonces.add(claim)
            return True

        store = SimpleNamespace(announce=announce)
        secret = b"fixture application signing key only"
        request = {
            "request_id": "request-0123456789", "tenant": "t", "project": "p",
            "changes": [
                {"id": "row-a", "scope_ref": "library", "subject": ""},
                {"id": "row-b", "scope_ref": "", "subject": ""},
            ],
        }
        now = 1234567890

        def proof(service_id, at=now):
            timestamp, nonce = str(at), "fixture-nonce-0123456789"
            return {
                "service_id": service_id,
                "timestamp": timestamp,
                "nonce": nonce,
                "signature": sign_admission_request(
                    secret=secret, service_id=service_id, timestamp=timestamp, nonce=nonce,
                    delegated_token=f"{rights.PROTOCOL}:{request['request_id']}",
                    request=rights._admission_request("hub-bundle", request),
                ),
            }

        async def receive(body):
            return await rights.receive_changes(
                body, store=store, application="first-app@1-0", signer_id="first-app", bundle_id="hub-bundle",
                tenant="t", project="p", secret=secret, now=now, claim_nonce=claim_nonce,
            )

        assert not (await receive({"request": request}))["ok"]
        assert not (await receive({"request": request, "service_proof": proof("other-app")}))["ok"]
        assert not (await receive({"request": request, "service_proof": proof("first-app", now - 301)}))["ok"]
        forged = {**request, "changes": [{"id": "row-a", "scope_ref": "school", "subject": ""}]}
        assert not (await receive({"request": forged, "service_proof": proof("first-app")}))["ok"]
        assert not (await receive({"request": {**request, "tenant": "other"}, "service_proof": proof("first-app")}))["ok"]
        assert not seen and not nonces
        signed = {"request": request, "service_proof": {**proof("first-app"), "timestamp": now}}
        assert await receive(signed) == {
            "ok": True, "confirmed": ["row-a"], "refused": ["row-b"],
        }
        assert await receive(signed) == {"ok": False, "error": {"code": "application_rights_proof_replayed"}}
        assert seen == [("first-app@1-0", [rights.RightChange("row-a", "library", "")])]

    asyncio.run(body())


def test_withdrawal_fences_in_flight_grants_and_cannot_cross_applications(monkeypatch):
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    pytest.importorskip("asyncpg")
    from platform_pool import platform_pool

    async def body():
        pool = await platform_pool(dsn)
        tenant = "t" + uuid.uuid4().hex[:10]
        first = rights.PostgresApplicationRights(pool=pool, tenant=tenant, project="test")
        second = rights.PostgresApplicationRights(pool=pool, tenant=tenant, project="test")
        try:
            await first.ensure_schema()
            await second.ensure_schema()
            enabled = rights.IssuanceSettings(1, True, True)
            await first.set_issuance(application="first-app", settings=enabled)
            await second.set_issuance(application="second-app", settings=enabled)

            async def holder(**overrides):
                return await first.record_holder(**{
                    "application": "first-app",
                    "scope_ref": "library",
                    "account_ref": "shared-account",
                    "connector_id": "connector-1",
                    "agent_ref": "ana-agent",
                    "subject": "ana-opaque-23",
                    "owner_subject": "bea-opaque-42",
                    "card": "ana-card",
                    "expires_at": datetime.now(timezone.utc) + timedelta(hours=12),
                    **overrides,
                })

            async def allowed(connection):
                return await connection.fetchval("SELECT TRUE")

            async def confirm(grant, application="first-app"):
                return await first.confirm(
                    application=application, grant=grant, has_live_line=True, still_allowed=allowed,
                )

            no_line = await holder(agent_ref="other-agent")
            assert not await first.confirm(
                application="first-app", grant=no_line, has_live_line=False, still_allowed=allowed,
            )
            expired = await holder(expires_at=datetime.now(timezone.utc) - timedelta(hours=2))
            original = await holder()
            async with pool.acquire() as connection:
                assert await connection.fetchval(
                    f"SELECT number FROM {first._holders} WHERE number=$1", expired.number,
                ) is None
            assert await confirm(original)
            different_owner = await holder(subject="dee")
            assert different_owner.right != original.right
            assert not await first.confirm(
                application="first-app", grant=different_owner, has_live_line=False, still_allowed=allowed,
            )
            assert await second.announce(
                application="first-app", changes=[rights.RightChange("nothing-here", "empty-library", "")],
            ) == ["nothing-here"]
            assert await first.pending() == []
            inflight = await holder()
            other_app = await holder(application="second-app")
            other_scope = await holder(scope_ref="school")
            personal = await holder(scope_ref="personal", account_ref="personal-account")
            assert original.right == inflight.right
            await second.announce(
                application="first-app", changes=[rights.RightChange("prefixed-subject", "library", "user:bea-opaque-42")],
            )
            assert await first.pending() == []
            change = rights.RightChange(str(uuid.uuid4()), "library", "bea-opaque-42")
            secret = b"fixture application signing key only"
            now = 1234567890
            claimed = set()

            async def claim_nonce(*, service_id, nonce, ttl_seconds):
                key = (service_id, nonce)
                if key in claimed:
                    return False
                claimed.add(key)
                return True

            def batch():
                request = {
                    "request_id": uuid.uuid4().hex, "tenant": tenant, "project": "test",
                    "changes": [{"id": change.id, "scope_ref": change.scope_ref, "subject": change.subject}],
                }
                proof = {"service_id": "first-app", "timestamp": str(now), "nonce": uuid.uuid4().hex}
                proof["signature"] = sign_admission_request(
                    secret=secret, **proof, delegated_token=f"{rights.PROTOCOL}:{request['request_id']}",
                    request=rights._admission_request("hub-bundle", request),
                )
                return {"request": request, "service_proof": proof}

            async def receive(payload):
                return await rights.receive_changes(
                    payload, store=second, application="first-app", signer_id="first-app", bundle_id="hub-bundle",
                    tenant=tenant, project="test", secret=secret, now=now, claim_nonce=claim_nonce,
                )

            withdraw = second._withdraw

            async def fail_before_commit(connection, right_ids):
                assert claimed
                await withdraw(connection, right_ids)
                raise RuntimeError("interrupted before commit")

            failed = batch()
            with monkeypatch.context() as interrupted:
                interrupted.setattr(second, "_withdraw", fail_before_commit)
                with pytest.raises(RuntimeError, match="before commit"):
                    await receive(failed)
            assert await first.pending() == []
            assert await receive(failed) == {"ok": False, "error": {"code": "application_rights_proof_replayed"}}
            confirmation = {"ok": True, "confirmed": [change.id]}
            assert await receive(batch()) == confirmation
            [withdrawal] = await first.pending()
            assert withdrawal > inflight.number
            _, [delivery] = await first.delivery(withdrawal)
            assert delivery["card"] == "ana-card"
            assert delivery["change"]["number"] == withdrawal
            assert delivery["change"]["rights"] == [original.right]
            assert await first.delivery(withdrawal) == await second.delivery(withdrawal)
            assert not await confirm(inflight)
            assert not await confirm(other_app)
            assert await confirm(other_app, "second-app")
            assert await confirm(other_scope)
            assert await confirm(personal)

            new = await holder()
            assert new.number > withdrawal
            assert await confirm(new)
            await first.dispatched(withdrawal)
            # A lost confirmation leaves the Board free to sign the same row again.
            # Hub must remember it even after the delivery outbox has been drained.
            assert await asyncio.gather(receive(batch()), receive(batch())) == [confirmation, confirmation]
            assert await first.pending() == []
            async with pool.acquire() as connection:
                assert await connection.fetchval(
                    f"SELECT withdrawn_through FROM {first._rights} WHERE id=$1", new.right,
                ) == withdrawal
                assert await connection.fetchval(
                    f"""SELECT created_at <= clock_timestamp() FROM {first._receipts}
                        WHERE application=$1 AND change_id=$2""",
                    "first-app", change.id,
                )
            assert await second.announce(
                application="first-app", changes=[rights.RightChange("id-after-restore", "library", "bea-opaque-42")],
            ) == ["id-after-restore"]
            [restored_change] = await second.pending()
            assert withdrawal < new.number < restored_change
            _, [restored_delivery] = await second.delivery(restored_change)
            assert restored_delivery["change"]["id"] != delivery["change"]["id"]
            assert restored_delivery["change"]["rights"] == delivery["change"]["rights"]
            denied = await holder()
            await second.set_issuance(application="first-app", settings=rights.IssuanceSettings(2, True, False))
            assert not await confirm(denied)
            assert await first.issuance_enabled(application="first-app", teammate=False)
            await first.set_issuance(application="first-app", settings=enabled)
            assert not await first.issuance_enabled(application="first-app", teammate=True)
            assert not await second.set_issuance(application="first-app", settings=rights.IssuanceSettings(2, True, True))
            assert not await second.set_issuance(application="first-app", settings=None)
            assert await first.issuance_enabled(application="first-app", teammate=False)
            await second.set_issuance(application="first-app", settings=rights.IssuanceSettings(3, True, True))
            own = await holder(subject="bea-opaque-42")
            policy = {"tools": [{"name": "post", "counted": True}], "counted": {"left": 2, "until": "hour"},
                      "limits": {"account": 5, "agent": 3}, "first_counted": "first-counted-call"}
            assert await first.confirm(
                application="first-app", grant=own, has_live_line=True, still_allowed=allowed,
                permit_id="p_test", report_digest="test-digest", policy=policy,
            )
            marked = []

            async def report_counts(**given):
                marked.extend(row["call"] for row in given["recorded"])
                return 3

            at = datetime.now(timezone.utc)
            calls = [
                rights.CallUse("first-counted-call", "post", at, "done", 0),
                rights.CallUse("later-counted-call", "post", at, "done", 0),
                rights.CallUse("refused-tool-call", "not-authorized", at, "done", 0),
            ]
            for _ in range(2):
                report = await first.report_calls(card="ana-card", permit_id="p_test", report_digest="test-digest",
                                                  calls=calls, count_reported=report_counts)
                assert report == {"ok": False, "error": {"code": "project_permit_call_not_allowed"},
                                  "counted": {"left": 0, "until": "hour"}}
            assert marked == ["later-counted-call", "later-counted-call"]
            await second.set_issuance(application="first-app", settings=rights.IssuanceSettings(4, False, False))
            _, deliveries = await second.delivery((await second.pending())[-1])
            assert all(item["change"]["rights"] == "all" for item in deliveries)
            ending = await second.ending_accounts(application="first-app", owner="bea-opaque-42", project_ref="library")
            assert ending == [{
                "loan_id": "shared-account", "project_ref": "library", "connector_id": "connector-1",
                "ending_on_machines": True,
            }]
            assert await second.ending_accounts(application="first-app", owner="another-owner", project_ref="") == []
            assert await second.ending_accounts(application="first-app", owner="bea-opaque-42", project_ref="another") == []
            final_number = (await second.pending())[-1]
            close = at + timedelta(seconds=30)
            await second.settle_delivery(final_number, 0, card="ana-card", rights="all", closed=close)
            assert (await second.delivery(final_number))[1][0]["settled"] is True
            seen = await first.read_uses(
                application="first-app", owner="bea-opaque-42", project_ref="library", loan_id="shared-account",
            )
            assert {row["became"] for row in seen} == {"done", "reports_may_be_missing"}
            gap = next(row for row in seen if row["became"] == "reports_may_be_missing")
            assert gap["at"] == close and gap["since"] == at
            assert await first.read_uses(
                application="second-app", owner="bea-opaque-42", project_ref="library", loan_id="shared-account",
            ) == []
            await first.set_empty_since(restored_change, 0, at)
            _, [remembered] = await second.delivery(restored_change)
            assert remembered["empty_since"] == at.isoformat()
            await second.set_empty_since(restored_change, 0, None)
            _, [remembered] = await first.delivery(restored_change)
            assert remembered["empty_since"] is None

            for number in await first.pending():
                await first.dispatched(number)
            await second.announce(application="second-app", changes=[change])
            [number] = await first.pending()
            _, [delivery] = await first.delivery(number)
            emitted = []

            async def no_registrations(*, card, change_id):
                assert (card, change_id) == ("ana-card", delivery["change"]["id"])
                return {}

            async def publish(*, card, change):
                emitted.append((card, change))

            publisher = SimpleNamespace(announce=publish, outcomes=no_registrations)
            owner_query = {"application": "second-app", "owner": "bea-opaque-42", "project_ref": "library"}
            for store, elapsed in ((first, 0), (second, 179)):
                await rights.deliver_withdrawals(
                    store=store, publisher=publisher, change_from_record=dict, maximum_silence=45,
                    now=at + timedelta(seconds=elapsed),
                )
                assert await store.ending_accounts(**owner_query) == ending
            await rights.deliver_withdrawals(
                store=second, publisher=publisher, change_from_record=dict, maximum_silence=45,
                now=at + timedelta(seconds=180),
            )
            assert await first.ending_accounts(**owner_query) == []
            assert await first.pending() == []
            assert emitted == [("ana-card", delivery["change"])] * 3
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {first._schema} CASCADE")
            await pool.close()

    asyncio.run(body())


def test_empty_outcome_reannounces_then_waits_and_ambiguous_line_restarts_the_wait():
    async def body():
        changed_at = datetime(2026, 12, 29, tzinfo=timezone.utc)
        change = {"id": "change-1", "rights": ["right-1"], "number": 42}
        target = {"card": "card-1", "change": change}
        continuity_pending = False
        announces, dispatched = [], []

        async def pending(**_):
            return [42]

        async def delivery(number, **_):
            return changed_at, [target.copy()]

        async def dispatch(number, **_):
            dispatched.append(number)

        async def remember(number, slot, at, **_):
            assert (number, slot) == (42, 0)
            target["empty_since"] = at.isoformat() if at is not None else None

        async def outcomes(*, card, change_id):
            return {}

        async def announce(*, card, change):
            announces.append((card, change))
            if continuity_pending:
                raise RuntimeError("continuity is pending")

        async def settle(number, slot, *, card, rights, closed, **_):
            assert (number, slot, card, rights, closed) == (42, 0, "card-1", ["right-1"], None)

        store = SimpleNamespace(pending=pending, delivery=delivery, dispatched=dispatch, set_empty_since=remember,
                                settle_delivery=settle)
        publisher = SimpleNamespace(outcomes=outcomes, announce=announce)

        async def run(seconds):
            await rights.deliver_withdrawals(
                store=store, publisher=publisher, change_from_record=dict,
                maximum_silence=45, empty_outcome_wait=120, now=changed_at + timedelta(seconds=seconds),
            )

        await run(500)  # The queue's age does not shorten a newly observed empty window.
        await run(679)  # The older configured value is clamped to 180.
        assert not dispatched
        continuity_pending = True
        await run(680)
        assert target["empty_since"] is None
        continuity_pending = False
        await run(681)
        await run(860)
        assert not dispatched
        await run(861)
        assert announces == [("card-1", change)] * 6
        assert dispatched == [42]

    asyncio.run(body())


def test_unknown_delivery_is_retried_and_closed_line_waits_out_silence():
    async def body():
        changed_at = datetime(2026, 12, 29, tzinfo=timezone.utc)
        closed_at = changed_at - timedelta(seconds=5)
        announced, dispatched = [], []
        change = {"id": "change-1", "rights": ["right-1"], "number": 42}
        current_outcomes = None

        async def pending(**_):
            return [42]

        async def delivery(number, **_):
            assert number == 42
            return changed_at, [{"card": "card-1", "change": change}]

        async def dispatch(number, **_):
            dispatched.append(number)

        async def outcomes(*, card, change_id):
            assert (card, change_id) == ("card-1", "change-1")
            return current_outcomes

        async def announce(*, card, change):
            announced.append((card, change))

        async def settle(number, slot, *, card, rights, closed, **_):
            assert (number, slot, card, rights, closed) == (42, 0, "card-1", ["right-1"], closed_at)

        store = SimpleNamespace(pending=pending, delivery=delivery, dispatched=dispatch, settle_delivery=settle)
        publisher = SimpleNamespace(outcomes=outcomes, announce=announce)

        async def run(seconds):
            await rights.deliver_withdrawals(
                store=store, publisher=publisher, change_from_record=dict,
                maximum_silence=45, now=changed_at + timedelta(seconds=seconds),
            )

        await run(0)
        await run(1)
        assert announced == [("card-1", change), ("card-1", change)]
        assert not dispatched
        current_outcomes = {"old-line": {"status": "closed", "at": closed_at.isoformat()}, "new-line": None}
        await run(39)
        assert not dispatched
        current_outcomes["new-line"] = {"status": "confirmed"}
        await run(39)
        assert not dispatched
        await run(40)
        assert dispatched == [42]

    asyncio.run(body())
