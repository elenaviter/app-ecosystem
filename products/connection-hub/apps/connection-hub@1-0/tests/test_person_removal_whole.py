"""The whole deletion of one person with a real Hub: PostgreSQL, Redis, Card files and the files that hold secrets.

The person owns an agent's Card with a secret and a connected application; another person has a connected application too.
Needs CONNECTION_HUB_TEST_POSTGRES_DSN and REDIS_URL.
"""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import redis.asyncio as redis_asyncio

pytest.importorskip("kdcube_ai_app.ops.person_data", reason="needs a platform with the deletion of a person's data")

from connection_hub.delegated_credentials.cards.locks import row_fenced_lock
from connection_hub.delegated_credentials.cards.pointer_authority import PostgresCardRows
from connection_hub.delegated_credentials.cards.store import subject_hash_for
from connection_hub.hub.edge_cache import ConnectionEdgeRuntimeCache
from kdcube_ai_app.ops.person_data import DELETE
from kdcube_ai_app.ops.person_data.part import Part, PersonDataContext, joined
from kdcube_ai_app.ops.person_data.person import delete_person, find_person, look_at_person
from kdcube_ai_app.ops.person_data.platform import PLATFORM
from services import person_removal

pytestmark = pytest.mark.asyncio


@pytest.fixture
def bench(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "packages/connection-hub/tests"))
    return (importlib.import_module("test_descriptor_resident_issuance_paired"),
            importlib.import_module("test_original_issuance"))


async def _rows(pool, schema, names):
    """Table -> rows that carry one of the names anywhere; a search of its own, not the command's."""
    found = {}
    for (table,) in await pool.fetch("SELECT table_name FROM information_schema.tables WHERE table_schema = $1 "
                                     "AND table_type = 'BASE TABLE'", schema):
        rows = [str(dict(row)) for row in await pool.fetch(f'SELECT * FROM "{schema}"."{table}"')]
        if number := sum(any(name in row for name in names) for row in rows):
            found[table] = number
    return found


def _files(root, names):
    return sorted(str(path.relative_to(root)) for path in Path(root).rglob("*") if path.is_file()
                  and any(name in str(path) or name.encode() in path.read_bytes() for name in names))


async def test_one_person_goes_with_cards_secrets_and_rows_and_the_other_keeps_everything(tmp_path, bench):
    paired, issuance = bench
    async with paired._paired(tmp_path) as w:
        # Ann: an agent's Card with its secret.
        ann = paired.OWNER
        answer = await w.service.sync_agent_capability_control(paired.USER, **w.arguments)
        assert answer["ok"], answer
        # Bob: one connected application, through the same service.
        bob = issuance.GRANTOR
        assert bob != ann
        plan = await issuance._begin(w)
        await issuance._reserve(w, plan)
        await w.service.complete_oauth_issuance(transaction_id=plan.transaction_id)

        scope = {"tenant": w.authority.tenant, "project": w.authority.project}
        schema, redis = w.authority.schema, redis_asyncio.from_url(os.environ["REDIS_URL"])
        # Both Cards are from before the rows: they have only their files. From here on the server keeps rows, as ours do.
        w.store.card_rows = PostgresCardRows(w.pool, schema=schema, **scope)
        await w.store.card_rows.ensure_schema()
        w.cards._mutation_lock = row_fenced_lock(w.cards._mutation_lock)
        context = PersonDataContext(**scope, schema=schema, pool=w.pool, redis=redis, settings=None)
        part = person_removal.part(context, persistence=w.service._persistence, root=tmp_path / "cards",
                                   secrets=w.handles.resident_secrets, edges=ConnectionEdgeRuntimeCache(redis, **scope))
        parts = joined(schema, [Part(PLATFORM), part])
        names, others = (ann, subject_hash_for(ann)), (bob, subject_hash_for(bob))
        bobs = (await _rows(w.pool, schema, others), _files(tmp_path, others))
        secrets = lambda: sorted(str(one) for one in (tmp_path / "custody").rglob("*") if one.is_file())  # noqa: E731
        before = secrets()
        assert before and await _rows(w.pool, schema, names) and _files(tmp_path / "cards", names) and bobs[0] and bobs[1]

        async with w.pool.acquire() as connection:
            found = await find_person(connection, subject=ann, **scope)
            look = await look_at_person(connection, places=parts.places, found=found, stores=parts.stores)
            assert look.before.complete, (look.before.unknown_tables, look.before.unknown_columns)
            assert look.before.total(DELETE) and all(look.outside_before.values()), look.outside_before
            report = await delete_person(connection, places=parts.places, found=found, stores=parts.stores,
                                         holds=parts.holds, settle_seconds=0)
            assert report.done, json.dumps([report.after.to_dict(), report.outside_after])
        # Nothing in the tables; of the files only the closed records of changes, and the answer says how many.
        assert await _rows(w.pool, schema, names) == {}
        left = _files(tmp_path, names)
        assert all("/card-transactions/" in one for one in left), left
        assert bool(report.outside_stays) == bool(left)
        assert all(json.loads(Path(one).read_text())["value"] is None for one in set(before) & set(secrets()))
        assert (await _rows(w.pool, schema, others), _files(tmp_path, others)) == bobs
        assert await w.store.read_current_authority(subject_hash=subject_hash_for(bob), access_id=plan.access_id)
        await redis.aclose()


@pytest.mark.parametrize("rows", [True, False])
async def test_the_hub_opens_the_cards_rows_itself_and_hands_in_nothing_without_them(monkeypatch, rows):
    from test_host_composition import _load_entrypoint_module
    hub, seen = _load_entrypoint_module(), []

    async def activate(app, pool):
        seen.append(("rows", pool))
        return rows

    async def persistence(app, redis):
        seen.append(("cards", redis))

    monkeypatch.setattr(hub, "_activate_card_rows", activate)
    monkeypatch.setattr(hub, "_delegated_card_persistence", persistence)
    monkeypatch.setattr(hub, "_delegated_authority_config", lambda app: SimpleNamespace(uses_postgresql=True))
    context = SimpleNamespace(pool="pool", redis="redis")
    with pytest.raises(RuntimeError, match="can't be reached" if rows else "have no rows here"):
        await hub.ConnectionHubEntrypoint.person_data(SimpleNamespace(), context)
    assert seen == ([("rows", "pool"), ("cards", "redis")] if rows else [("rows", "pool")])
