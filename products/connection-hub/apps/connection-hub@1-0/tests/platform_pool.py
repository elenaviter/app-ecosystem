# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The database pool a deployed app gets: it turns JSON columns into Python values and back by itself."""

import json

import asyncpg


# Word for word from the platform, chat/ingress/resolvers.py, get_pg_pool.
async def _init_conn(conn: asyncpg.Connection):
    # Encode/decode json & jsonb as Python dicts automatically
    await conn.set_type_codec('json',  encoder=json.dumps, decoder=json.loads, schema='pg_catalog')
    await conn.set_type_codec('jsonb', encoder=json.dumps, decoder=json.loads, schema='pg_catalog')


async def platform_pool(dsn: str, *, max_size: int = 4) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, min_size=1, max_size=max_size, init=_init_conn)
