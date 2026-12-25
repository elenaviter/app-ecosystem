# SPDX-License-Identifier: MIT
"""Read Redis run identity on the same connection as epoch-bound data."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary


@dataclass
class _ConnectionEpoch:
    generation: int = 0
    run_id: str = ""

    def reconnected(self, _connection: Any) -> None:
        self.generation += 1
        self.run_id = ""


_epochs: WeakKeyDictionary[Any, _ConnectionEpoch] = WeakKeyDictionary()


def _run_id(info: Any) -> str:
    value = (info or {}).get("run_id")
    return str(value or "").strip()


async def execute_epoch_transaction(pipeline: Any) -> tuple[str, list[Any]]:
    """Execute a fresh transaction, obtaining proof for its physical connection.

    redis-py can replay a pipeline after reconnecting. Discard its result if
    the connect callback changed the generation while the operation ran.
    Adapters without a pool retain the transactional INFO check.
    """
    pool = getattr(pipeline, "connection_pool", None)
    if pool is None:
        pipeline.info("server")
        *results, info = await pipeline.execute()
        return _run_id(info), results

    async with pipeline:
        connection = await pool.get_connection()
        pipeline.connection = connection  # Pipeline.reset returns it to this pool.
        register_callback = getattr(connection, "register_connect_callback", None)
        if register_callback is None:
            pipeline.info("server")
            *results, info = await pipeline.execute()
            return _run_id(info), results

        epoch = _epochs.get(connection)
        if epoch is None:
            epoch = _ConnectionEpoch()
            register_callback(epoch.reconnected)
            _epochs[connection] = epoch

        generation = epoch.generation
        cached_run = epoch.run_id
        if not cached_run:
            pipeline.info("server")
        results = await pipeline.execute()
        if epoch.generation != generation:
            raise RuntimeError("Redis connection changed during the epoch transaction")
        if cached_run:
            return cached_run, results
        *values, info = results
        epoch.run_id = _run_id(info)
        return epoch.run_id, values


async def redis_run_id(redis: Any) -> str:
    if getattr(redis, "connection_pool", None) is None:
        return _run_id(await redis.info("server"))
    run_id, _ = await execute_epoch_transaction(redis.pipeline(transaction=True))
    return run_id
