# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio

from hub_services import hub_service

rights_module = hub_service("application_rights")
changes_module = hub_service("connector_rights_changes")
loans_module = hub_service("project_server_loan")
recipients_module = hub_service("project_mail_recipients")


@pytest_asyncio.fixture(params=["plain", "platform"])
async def stores(request):
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    asyncpg = pytest.importorskip("asyncpg")
    if request.param == "platform":
        from platform_pool import platform_pool
        pool = await platform_pool(dsn)
    else:
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
    scope = dict(pool=pool, tenant="t" + uuid.uuid4().hex[:10], project="test")
    rights = rights_module.PostgresApplicationRights(**scope)
    policy = dict(application="app", rights=rights)
    loans = loans_module.PostgresProjectServerLoans(**scope, **policy)
    changes = changes_module.ConnectorRightsChanges(**scope, **policy)
    recipients = recipients_module.PostgresMailRecipients(**scope, **policy)
    try:
        for store in (rights, loans, recipients):
            await store.ensure_schema()
        for application in ("app", "other-app"):
            await rights.set_issuance(application=application, settings=rights_module.IssuanceSettings(1, True, True))
        yield SimpleNamespace(pool=pool, rights=rights, loans=loans, changes=changes, recipients=recipients)
    finally:
        async with pool.acquire() as connection:
            await connection.execute(f"DROP SCHEMA IF EXISTS {rights._schema} CASCADE")
        await pool.close()


async def grant(rights, **overrides):
    return await rights.record_holder(**{
        "application": "app", "scope_ref": "library", "account_ref": "loan",
        "connector_id": "connector", "agent_ref": "agent", "subject": "ana",
        "owner_subject": "bea", "card": "card", "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
        **overrides,
    })


async def confirm(rights, held, *, application="app"):
    async def current(connection):
        return await connection.fetchval("SELECT TRUE")

    return await rights.confirm(application=application, grant=held, has_live_line=True, still_allowed=current)


@pytest.mark.asyncio
async def test_a_kept_access_is_reported_withdrawn_and_confirmed_by_its_card(stores):
    held = await grant(stores.rights)

    async def current(connection):
        return await connection.fetchval("SELECT TRUE")

    policy = {"client_id": "client", "machine": "machine", "tools": [{"name": "read", "counted": True}],
              "counted": {"left": 5, "until": "hour"}}
    assert await stores.rights.confirm(application="app", grant=held, has_live_line=True, still_allowed=current,
                                       permit_id="permit", report_digest="digest", policy=policy)
    now = datetime.now(timezone.utc)
    calls = [rights_module.CallUse(name, "read", now, "done", 200) for name in ("call-1", "call-2")]
    report = await stores.rights.report_calls(card="card", permit_id="permit", report_digest="digest", calls=calls)
    assert report == {"ok": True, "counted": {"left": 3, "until": "hour"}}

    assert await stores.rights.announce(application="app", changes=[rights_module.RightChange("change", "library", "")]) == ["change"]
    [number] = await stores.rights.pending()
    async with stores.pool.acquire() as connection:
        assert await connection.fetchval(f"SELECT jsonb_typeof(policy) FROM {stores.rights._holders}") == "object"
        assert await connection.fetchval(f"SELECT jsonb_typeof(deliveries) FROM {stores.rights._changes}") == "array"

    announced, answers = [], {}

    async def announce(*, card, change):
        announced.append((card, change["rights"]))

    async def outcomes(*, card, change_id):
        return answers

    async def deliver(seconds):
        await rights_module.deliver_withdrawals(
            store=stores.rights, publisher=SimpleNamespace(announce=announce, outcomes=outcomes), change_from_record=dict,
            maximum_silence=45, now=now + timedelta(seconds=seconds))

    async def empty_since():
        return (await stores.rights.delivery(number))[1][0].get("empty_since")

    owner = {"application": "app", "owner": "bea", "project_ref": "library"}
    await deliver(0)   # nobody is on the line yet
    assert announced == [("card", [held.right])] and await empty_since() == now.isoformat()
    [ending] = await stores.rights.ending_accounts(**owner)
    assert ending["loan_id"] == "loan" and ending["ending_on_machines"] is True
    uses = await stores.rights.read_uses(**owner, loan_id="loan")
    assert [(use["client_id"], use["machine"], use["operation"], use["became"]) for use in uses] == [("client", "machine", "read", "done")] * 2

    answers["line"] = None   # on the line, no answer yet
    await deliver(1)
    assert await empty_since() is None and await stores.rights.pending() == [number]
    answers["line"] = {"status": "confirmed"}
    await deliver(2)
    assert await stores.rights.pending() == [] and await stores.rights.ending_accounts(**owner) == []


async def loan(loans):
    digest = "a" * 64
    return await loans.allow(
        project_ref="library", lender_subject="bea", connector_id="connector", incarnation="incarnation",
        lender_term="yes", tools={"test": digest}, marks=loans_module.ServerMarks(secret="test", project_ref="library"),
        endpoint="https://example.test/mcp", own_agents=True, ways={"test": {"digest": digest, "always": True}},
    )


@pytest.mark.asyncio
async def test_loan_authority_and_withdrawal_roll_back_together(stores, monkeypatch):
    current = await loan(stores.loans)
    key = dict(project_ref="library", loan_id=current["loan_id"])
    held = await grant(stores.rights, account_ref=current["loan_id"])
    assert await confirm(stores.rights, held)
    assert await stores.rights.pending() == []
    original = stores.rights.withdraw_accounts

    async def fail_after_withdrawal(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("rolled back")

    monkeypatch.setattr(stores.rights, "withdraw_accounts", fail_after_withdrawal)
    with pytest.raises(RuntimeError, match="rolled back"):
        await stores.loans.end(**key, ended_by="bea", reason=loans_module.END_LENDER)
    assert (await stores.loans.read(**key))["ended_at"] is None
    assert await stores.rights.pending() == []

    monkeypatch.setattr(stores.rights, "withdraw_accounts", original)
    in_flight = await grant(stores.rights, account_ref=current["loan_id"])
    unaffected = await grant(stores.rights, account_ref="different-loan")
    await stores.loans.each_time_again(**key, tools={"test"}, changed_by="bea", expected_revision=current["revision"])
    async with stores.pool.acquire() as connection:
        after = await stores.loans.read(**key, connection=connection)
    assert after["ways"]["test"]["always"] is False
    assert not await confirm(stores.rights, in_flight)
    assert await confirm(stores.rights, unaffected)
    [withdrawal] = await stores.rights.pending()
    _, [delivery] = await stores.rights.delivery(withdrawal)
    assert delivery["change"]["rights"] == [held.right]


@pytest.mark.asyncio
@pytest.mark.parametrize("file_written", [False, True])
async def test_file_fence_survives_crash_and_recovers_in_a_new_pass(stores, tmp_path, file_written):
    saved = tmp_path / "policy"
    saved.write_text("before")
    old = await grant(stores.rights)
    still_in_flight = await grant(stores.rights)
    other_owner = await grant(stores.rights, owner_subject="cai", account_ref="other-owner")
    other_connector = await grant(stores.rights, connector_id="other", account_ref="other-connector")
    other_app = await grant(stores.rights, application="other-app")
    assert await confirm(stores.rights, old)
    with pytest.raises(RuntimeError, match="crash"):
        async with stores.changes.change("bea", "connector"):
            assert await stores.changes.pending() == [("bea", "connector")]
            assert not await confirm(stores.rights, await grant(stores.rights))
            if file_written:
                saved.write_text("after")
            raise RuntimeError("crash")
    assert await stores.rights.pending() == []
    await stores.changes.recover("bea", "connector")
    await stores.changes.recover("bea", "connector")
    assert await stores.changes.pending() == []
    assert not await confirm(stores.rights, still_in_flight)
    assert await confirm(stores.rights, other_owner)
    assert await confirm(stores.rights, other_connector)
    assert await confirm(stores.rights, other_app, application="other-app")
    [withdrawal] = await stores.rights.pending()
    _, [delivery] = await stores.rights.delivery(withdrawal)
    assert delivery["change"]["rights"] == [old.right]
    assert saved.read_text() == ("after" if file_written else "before")


@pytest.mark.asyncio
async def test_first_checked_list_withdraws_preexisting_access(stores):
    current = await loan(stores.loans)
    held = await grant(stores.rights, account_ref=current["loan_id"])
    unset = await stores.recipients.read(current)
    changed = recipients_module.MayWriteTo(recipients=("ana@example.test",))
    assert await stores.recipients.save(current, changed, unset)
    assert await stores.recipients.save(current, changed, unset)
    async with stores.pool.acquire() as connection:
        assert await stores.recipients.read(current, connection=connection) == changed
    assert not await confirm(stores.rights, held)
    assert len(await stores.rights.pending()) == 1


@pytest.mark.asyncio
async def test_a_person_who_chose_the_server_gets_back_what_machines_keep_of_their_accounts(stores):
    """The application names the person and no project: in each project, their accounts, with a teammate's machine too."""
    of_theirs = [await grant(stores.rights), await grant(stores.rights, scope_ref="school", subject="bea", agent_ref="own-agent")]
    of_another = await grant(stores.rights, account_ref="other", connector_id="other", owner_subject="carl", subject="dee", agent_ref="third")
    await stores.rights.announce(application="app", changes=[rights_module.RightChange("chose-the-server", "", "bea")])
    assert [await confirm(stores.rights, held) for held in of_theirs] == [False, False]
    assert await confirm(stores.rights, of_another)
