from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import datetime, timezone

import pytest

from connection_hub.delegated_credentials.agent_launch_consent import (
    AgentLaunchConsentError,
    AgentLaunchScope,
    PostgresAgentLaunchConsent,
)


def _scope(**changes):
    return AgentLaunchScope.from_input({
        "machines": ["studio"],
        "accounts": [{"runtime": "codex", "account": "agent@example.test"}],
        "actions": ["run", "approve", "link"],
        "capacity": 4,
        **changes,
    })


def test_scope_is_exact_and_expires_at_its_bound():
    scope = _scope(expires_at="2030-01-02T00:00:00Z")
    moment = datetime(2030, 1, 1, tzinfo=timezone.utc)
    target = {"machine": "studio", "runtime": "codex", "account": "Agent@example.test", "action": "approve", "now": moment}
    assert scope.permits(**target)
    assert not scope.permits(**{**target, "machine": "laptop"})
    assert not scope.permits(**{**target, "runtime": "claude-code"})
    assert not scope.permits(**{**target, "account": "other@example.test"})
    assert not scope.permits(**{**target, "action": "stop"})
    assert not scope.permits(**{**target, "now": scope.expires_at})
    assert AgentLaunchScope.from_input(scope.to_dict()) == scope


def test_scope_requires_explicit_actions_accounts_machines_and_capacity():
    for fields, reason in [
        ({"machines": []}, "machines"),
        ({"accounts": [{"runtime": "codex", "account": ""}]}, "accounts"),
        ({"actions": ["*"]}, "actions"),
        ({"capacity": True}, "capacity"),
        ({"expires_at": "2030-01-02"}, "expiry"),
    ]:
        with pytest.raises(AgentLaunchConsentError, match=f"agent_launch_consent_{reason}_invalid"):
            _scope(**fields)


def test_consent_revisions_serialize_and_revocation_survives_restart(create_pool):
    dsn = os.getenv("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("requires a disposable PostgreSQL database")

    async def check():
        pool = await create_pool(dsn)
        tenant = f"launch_test_{uuid.uuid4().hex[:12]}"
        store = PostgresAgentLaunchConsent(pool=pool, tenant=tenant, project="test")
        try:
            await store.ensure_schema()
            keys = {"project_ref": "work:project:one", "owner_subject": "owner"}
            args = {**keys, "scope": _scope(), "expected_revision": 0}
            replies = await asyncio.gather(store.save(**args), store.save(**args), return_exceptions=True)
            [saved] = [reply for reply in replies if isinstance(reply, dict)]
            [conflict] = [reply for reply in replies if isinstance(reply, AgentLaunchConsentError)]
            assert str(conflict) == "agent_launch_consent_revision_conflict"
            assert await store.read(**keys) == saved
            assert await store.read(**{**keys, "owner_subject": "other"}) is None
            assert await store.read(**{**keys, "project_ref": "work:project:two"}) is None
            revoked = await store.save(**keys, scope=None, expected_revision=saved["revision"])
            restarted = PostgresAgentLaunchConsent(pool=pool, tenant=tenant, project="test")
            assert revoked["scope"] is None
            assert revoked["grant_id"] != saved["grant_id"]
            assert revoked["version"] > saved["version"]
            assert await restarted.read(**keys) == revoked
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {store._schema} CASCADE")
            await pool.close()

    asyncio.run(check())


def test_the_live_consents_of_several_people_leave_out_the_revoked_the_expired_and_everyone_not_named(create_pool):
    dsn = os.getenv("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("requires a disposable PostgreSQL database")

    async def check():
        pool = await create_pool(dsn)
        store = PostgresAgentLaunchConsent(pool=pool, tenant=f"launch_test_{uuid.uuid4().hex[:12]}", project="test")
        one = "work:project:one"
        try:
            await store.ensure_schema()

            async def save(owner, project=one, revision=0, **changes):
                return await store.save(project_ref=project, owner_subject=owner, scope=_scope(**changes),
                                        expected_revision=revision)

            await save("ana")
            newest = await save("ana", revision=1, capacity=2)
            await save("ben")
            await store.save(project_ref=one, owner_subject="ben", scope=None, expected_revision=1)
            await save("cleo", expires_at="2999-01-01T00:00:00+00:00")
            async with pool.acquire() as connection:
                await connection.execute(
                    f"""UPDATE {store._table} SET scope = jsonb_set(scope, '{{expires_at}}', '"2020-01-01T00:00:00+00:00"')
                        WHERE owner_subject='cleo'""")
            await save("dan")
            await save("eva", project="work:project:two")
            live = await store.read_live(project_ref=one, owner_subjects=["ana", "ben", "cleo", "eva", "nobody"])
            assert live == {"ana": newest}
            assert await store.read_live(project_ref=one, owner_subjects=[]) == {}
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {store._schema} CASCADE")
            await pool.close()

    asyncio.run(check())


def test_handing_over_the_role_goes_with_a_launch_action():
    assert _scope(actions=["run", "hand_over"]).actions == ("hand_over", "run")
    for alone in (["hand_over"], ["rotate_shared"], ["hand_over", "rotate_shared"]):
        with pytest.raises(AgentLaunchConsentError, match="agent_launch_consent_launch_action_required"):
            _scope(actions=alone)


@pytest.mark.parametrize("own", ["hand_over", "rotate_shared"])
def test_a_choice_of_its_own_is_kept_beside_the_scope_so_an_older_version_still_reads_every_consent(own, create_pool):
    """W2642: a version from before this action refuses a scope that names it, and with it everyone's in one read."""
    dsn = os.getenv("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("requires a disposable PostgreSQL database")

    async def check():
        pool = await create_pool(dsn)
        store = PostgresAgentLaunchConsent(pool=pool, tenant=f"launch_test_{uuid.uuid4().hex[:12]}", project="test")
        keys = {"project_ref": "work:project:one", "owner_subject": "ana"}
        try:
            await store.ensure_schema()
            await store.ensure_schema()
            saved = await store.save(**keys, scope=_scope(actions=["run", own]), expected_revision=0)
            assert saved["scope"]["actions"] == sorted(["run", own])
            assert await store.read(**keys) == saved
            assert await store.read_live(project_ref="work:project:one", owner_subjects=["ana"]) == {"ana": saved}
            async with pool.acquire() as connection:
                stored = await connection.fetchval(f"SELECT scope->'actions' FROM {store._table}")
            assert (json.loads(stored) if isinstance(stored, str) else stored) == ["run"]
            if not isinstance(stored, str):   # a pool with a codec: a version before this one stored one JSON string
                async with pool.acquire() as connection:
                    await connection.execute(f"UPDATE {store._table} SET scope=to_jsonb(scope::text)")
                assert await store.read(**keys) == saved, "it is still read"
            unticked = await store.save(**keys, scope=_scope(actions=["run"]), expected_revision=1)
            assert unticked["scope"]["actions"] == ["run"] and await store.read(**keys) == unticked
        finally:
            async with pool.acquire() as connection:
                await connection.execute(f"DROP SCHEMA IF EXISTS {store._schema} CASCADE")
            await pool.close()

    asyncio.run(check())
