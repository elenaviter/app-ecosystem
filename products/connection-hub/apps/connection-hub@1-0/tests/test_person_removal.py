"""One person's Cards, connectors and linked sign-ins go; another person's stay as they are (real Redis)."""

from __future__ import annotations

import os
import time
import uuid

import pytest
import pytest_asyncio

from connection_hub.delegated_credentials.cards.cache import DelegatedCardRuntimeCache
from connection_hub.delegated_credentials.cards.holds import held_subject_hashes
from connection_hub.delegated_credentials.cards.model import CardAuthority, NamedServiceSelection
from connection_hub.delegated_credentials.cards.persistence import DurableCardPersistence
from connection_hub.delegated_credentials.cards.store import BundleStorageDelegatedCardStore, subject_hash_for
from connection_hub.hub.edge_cache import ConnectionEdgeRuntimeCache
from connection_hub.hub.edges import ConnectionEdgeStore
from kdcube_ai_app.ops.person_data import PersonIdentities
from services import person_removal
from services.person_removal import CardHold, CardSecrets, HubFiles, SecretsLeft

URL = os.environ.get("REDIS_URL", "")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not URL, reason="needs REDIS_URL")]
ANN = PersonIdentities("google:ann", ("agent:1",))
RES = "https://service.example.test/mcp"


class _Rows:
    """Counts the secrets that the Cards' rows still lead to."""

    def __init__(self, secrets):
        self.secrets = secrets

    async def fetchval(self, query, hashes, filed):
        return self.secrets if "handle_metadata" in query else 0


class _World:
    def __init__(self, tmp_path, redis):
        self.root, self.redis = tmp_path, redis
        scope = {"tenant": "t" + uuid.uuid4().hex[:8], "project": "p"}
        self.store = BundleStorageDelegatedCardStore(tmp_path)
        self.cache = DelegatedCardRuntimeCache(redis, **scope)
        self.edges = ConnectionEdgeRuntimeCache(redis, **scope)
        self.cards = DurableCardPersistence(redis=redis, card_store=self.store, mutation_lock=_no_lock, **scope)
        self.files, self.cleaned = HubFiles(tmp_path, self.store.root, self.edges), []
        self.rows = _Rows(0)
        self.secrets = CardSecrets(self.cards, self.rows, "s", self.clean)

    async def clean(self):
        self.cleaned.append(1)
        self.rows.secrets = 0

    async def card(self, owner, number):
        card = CardAuthority(
            access_id=f"aut_{number:016x}", client_id=f"c-{number}", grantor_subject=owner, delegate_subject=f"a-{number}",
            source="manual", card_kind="automation", card_revision=1, resource_grants={RES: ("use",)},
            resource_operations={RES: ("made.up.1",)}, named_service_operations=NamedServiceSelection.none(),
            created_at=int(time.time()) - 60, expires_at=int(time.time()) + 3600)
        await self.cards.card_service.commit(card, subject_hash=subject_hash_for(owner), expected_revision=0,
                                             now=int(time.time()))

    async def live(self, owner):
        return len(await self.cards.list_current(subject_hash=subject_hash_for(owner)))

    def write(self, *parts):
        path = self.root.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")

    def link(self, subject, user):
        return ConnectionEdgeStore(self.root).upsert_edge(
            from_authority_id="https://pool.example.test", from_provider="google", from_subject=subject, to_user_id=user,
            created_by=user, proof={"type": "test"})

    def snapshot(self):
        return {str(path.relative_to(self.root)): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}


def _no_lock(**_):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lock():
        yield {}
    return lock()


@pytest_asyncio.fixture
async def world(tmp_path):
    import redis.asyncio as client

    redis = client.from_url(URL)
    it = _World(tmp_path, redis)
    await redis.set(it.cache.projection_epoch_key(), (await redis.info("server"))["run_id"])
    for number, owner in enumerate(("google:ann", "agent:1", "google:bob"), start=1):
        await it.card(owner, number)
        for kind in ("remote-mcp-connectors", "remote-a2a-connectors"):
            it.write(kind, "v1", "owners", subject_hash_for(owner), "connectors", "one", "current.json")
        it.write("invocation-policies", "v1", "grantors", subject_hash_for(owner), "cards", "x", "policy.json")
    it.link("ann", "google:ann")
    it.link("second", "google:ann")
    it.link("bob", "google:bob")
    yield it
    await redis.aclose()


async def test_everything_of_theirs_goes_and_the_other_persons_is_byte_for_byte_the_same(world):
    theirs = [subject_hash_for(one) for one in ("google:ann", "agent:1")]
    others = {name: text for name, text in world.snapshot().items()
              if not any(one in name for one in theirs) and "connection-edges" not in name}
    number = await world.files.count(ANN)
    await world.secrets.remove(ANN)
    assert (await world.live("google:ann"), await world.live("agent:1"), await world.live("google:bob")) == (0, 0, 1)
    assert await world.files.count(ANN) >= number   # an ended Card has one version more
    assert await world.files.remove(ANN) >= number
    assert (await world.files.count(ANN), await world.files.remove(ANN), await world.files.mentioned(ANN)) == (0, 0, 0)
    left = world.snapshot()
    assert {name: text for name, text in left.items() if "connection-edges" not in name} == others
    assert [edge["to"]["user_id"] if "to" in edge else None for edge in ConnectionEdgeStore(world.root).list_edges(
        target_user_id="google:bob")] and not ConnectionEdgeStore(world.root).list_edges(target_user_id="google:ann")


async def test_a_sign_in_that_led_to_them_is_forgotten_in_redis_too(world):
    edge = world.link("ann", "google:ann")
    await world.edges.publish_edge(edge)
    where = {"authority_id": "https://pool.example.test", "subject": "ann"}
    assert await world.edges.read(**where)
    before = ConnectionEdgeStore(world.root)._read()["revision"]
    await world.files.remove(ANN)
    assert await world.edges.read(**where) is None
    assert ConnectionEdgeStore(world.root)._read()["revision"] > before   # a link made later is newer than every copy


async def test_a_secret_that_stays_stops_it_before_the_rows(world):
    world.rows.secrets = 2
    assert await world.secrets.remove(ANN) == 2 and world.cleaned == [1]
    world.rows.secrets = 2

    async def nothing():
        pass

    with pytest.raises(SecretsLeft, match="2 secrets"):
        await CardSecrets(world.cards, world.rows, "s", nothing).remove(ANN)


async def test_after_a_break_in_the_middle_the_same_call_goes_on(world, monkeypatch):
    await world.secrets.remove(ANN)
    real, calls = person_removal.shutil.rmtree, []

    def breaks(path):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("the disk")
        real(path)

    monkeypatch.setattr(person_removal.shutil, "rmtree", breaks)
    with pytest.raises(OSError):
        await world.files.remove(ANN)
    assert await world.files.count(ANN) > 0
    monkeypatch.setattr(person_removal.shutil, "rmtree", real)
    await world.secrets.remove(ANN)   # the Cards' folder is gone already; that is no error
    await world.files.remove(ANN)
    assert await world.files.count(ANN) == 0 and await world.live("google:bob") == 1


async def test_a_shared_record_that_names_them_is_counted_and_left(world):
    world.write("delegated-cards", "v1", "card-transactions", "tx.json")
    (world.store.root / "card-transactions" / "tx.json").write_text(subject_hash_for("google:ann"), encoding="utf-8")
    await world.secrets.remove(ANN)
    await world.files.remove(ANN)
    assert await world.files.mentioned(ANN) == 1


async def test_the_hold_is_its_own_and_lifting_it_leaves_another_hold(world):
    from connection_hub.delegated_credentials.cards.holds import hold_grantor

    hold, mine = CardHold(world.cache, world.store), {subject_hash_for("google:ann"), subject_hash_for("agent:1")}
    await hold.hold(ANN)
    await hold.hold(ANN)
    assert await held_subject_hashes(world.store) == mine
    await hold_grantor(world.cache, world.store, subjects=["google:ann"], source="the-list")
    await hold.lift(ANN)
    assert await held_subject_hashes(world.store) == {subject_hash_for("google:ann")}


async def test_the_hub_hands_in_all_of_it(world):
    from types import SimpleNamespace

    from kdcube_ai_app.ops.person_data.part import PersonDataContext, joined

    asked = []

    def cleans(name, *answers):
        left = list(answers)

        async def one():
            asked.append(name)
            return SimpleNamespace(completed=left.pop(0))
        return one

    secrets = SimpleNamespace(cleanup_retired_secrets=cleans("retired", 2, 0), cleanup_prepared_secrets=cleans("prepared", 0),
                              cleanup_terminal_secrets=cleans("ended", 1, 0))
    context = PersonDataContext("t", "p", "s", world.rows, world.redis, None)
    part = person_removal.part(context, persistence=world.cards, secrets=secrets, root=world.root, edges=world.edges)
    both = joined("s", [part])
    assert list(both.places) == ["s", "connection_hub_card_decisions"]
    assert [store.name for store in both.stores] == ["connection_hub_card_secrets", "connection_hub_files"]   # secrets first
    await both.stores[0].clean()
    assert asked == ["retired", "retired", "prepared", "ended", "ended"]
