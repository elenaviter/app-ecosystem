# SPDX-License-Identifier: MIT
# Copyright (c) 2027 Elena Viter

"""Exercise Card-handle startup and cleanup against separate PostgreSQL sessions."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import time
import uuid
from concurrent.futures import ProcessPoolExecutor
from contextlib import asynccontextmanager

import pytest

from connection_hub.delegated_credentials.cards.handle_authority import (
    PostgresCardHandleMetadataStore,
)
from connection_hub.delegated_credentials.cards.handle_schema import (
    TABLE_CARD_HANDLE_METADATA,
    TABLE_PREPARED_RESIDENT_SECRETS,
    TABLE_RETIRED_RESIDENT_SECRETS,
)


class _PinnedPool:
    """Let a test hold the transaction open after a store operation returns."""

    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def acquire(self):
        yield self.connection


def _store(pool, tenant):
    return PostgresCardHandleMetadataStore(
        pg_pool=pool, tenant=tenant, project="startup"
    )


@pytest.fixture
async def database():
    dsn = os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("CONNECTION_HUB_TEST_POSTGRES_DSN is not set")
    import asyncpg

    async with asyncpg.create_pool(dsn, min_size=1, max_size=3) as pool:
        tenant = f"schema-startup-{uuid.uuid4().hex[:12]}"
        yield dsn, pool, tenant


def _start_worker(dsn, tenant):
    import asyncpg

    async def start():
        async with asyncpg.create_pool(
            dsn,
            min_size=1,
            max_size=1,
            server_settings={"application_name": tenant, "statement_timeout": "20000"},
        ) as pool:
            await _store(pool, tenant).ensure_schema()

    asyncio.run(start())


@pytest.mark.asyncio
async def test_two_startup_processes_wait_for_retired_secret_cleanup(database):
    dsn, pool, tenant = database
    store = _store(pool, tenant)
    await store.ensure_schema()

    async with pool.acquire() as connection:
        await connection.execute(
            f"""
            INSERT INTO {store.schema}.{TABLE_CARD_HANDLE_METADATA}
                (access_id, tenant, project, card_revision, expires_at)
            VALUES ('card', $1, 'startup', 1, now() + interval '1 day');
            """,
            tenant,
        )
        await connection.execute(
            f"""
            INSERT INTO {store.schema}.{TABLE_RETIRED_RESIDENT_SECRETS}
                (secret_ref, access_id, resident_access_sha256)
            VALUES ('vault://test/retired', 'card', repeat('a', 64));
            """
        )
        with ProcessPoolExecutor(
            max_workers=2, mp_context=multiprocessing.get_context("spawn")
        ) as workers:
            async with connection.transaction():
                cleanup = _store(_PinnedPool(connection), tenant)
                claims = await cleanup.claim_retired_secret_cleanup(now=int(time.time()) + 1)
                assert len(claims) == 1
                assert claims[0].secret_ref == "vault://test/retired"

                loop = asyncio.get_running_loop()
                starts = [
                    loop.run_in_executor(workers, _start_worker, dsn, tenant)
                    for _ in range(2)
                ]
                async with pool.acquire() as observer:
                    deadline = loop.time() + 10
                    while loop.time() < deadline:
                        lock_states = await observer.fetch(
                            """
                            SELECT locks.locktype, locks.mode
                            FROM pg_locks AS locks
                            JOIN pg_stat_activity AS activity ON activity.pid = locks.pid
                            WHERE activity.application_name = $1 AND NOT locks.granted
                            ORDER BY locks.locktype, locks.mode
                            """,
                            tenant,
                        )
                        if len(lock_states) == 2:
                            break
                        await asyncio.sleep(0.02)

            await asyncio.wait_for(asyncio.gather(*starts), timeout=10)
        assert [tuple(state) for state in lock_states] == [
            ("advisory", "ExclusiveLock"),
            ("advisory", "ExclusiveLock"),
        ]

    assert (await store.acknowledge_resident_secret_cleanup(claims[0])).acknowledged
    assert await pool.fetchval(
        f"SELECT count(*) FROM {store.schema}.{TABLE_RETIRED_RESIDENT_SECRETS}"
    ) == 0


@pytest.mark.asyncio
async def test_current_schema_startup_can_run_in_a_read_only_transaction(database):
    _, pool, tenant = database
    await _store(pool, tenant).ensure_schema()

    async with pool.acquire() as connection, connection.transaction(readonly=True):
        await _store(_PinnedPool(connection), tenant).ensure_schema()


@pytest.mark.asyncio
async def test_startup_adds_missing_columns_and_indexes_and_validates_checks(database):
    _, pool, tenant = database
    store = _store(pool, tenant)
    await store.ensure_schema()
    schema = store.schema
    prepared = f"{schema}.{TABLE_PREPARED_RESIDENT_SECRETS}"
    retired = f"{schema}.{TABLE_RETIRED_RESIDENT_SECRETS}"
    index = f"{schema}.connection_hub_card_retired_secret_cleanup_due_idx"
    constraint = "ch_card_retired_cleanup_attempts_ck"
    await pool.execute(
        f"""
        ALTER TABLE {prepared} DROP COLUMN cleanup_last_error;
        DROP INDEX {index};
        ALTER TABLE {retired} DROP CONSTRAINT {constraint};
        ALTER TABLE {retired} ADD CONSTRAINT {constraint} CHECK (cleanup_attempts >= 0) NOT VALID;
        """
    )

    await store.ensure_schema()

    assert await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = $1::regclass "
        "AND attname = 'cleanup_last_error' AND NOT attisdropped)",
        prepared,
    )
    assert await pool.fetchval("SELECT to_regclass($1) IS NOT NULL", index)
    assert await pool.fetchval(
        "SELECT convalidated FROM pg_constraint WHERE conrelid = $1::regclass AND conname = $2",
        retired,
        constraint,
    )
