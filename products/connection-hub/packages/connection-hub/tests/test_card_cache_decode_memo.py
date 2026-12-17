"""The Card projection decode memo saves only the parse, never a decision."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json

import pytest

from connection_hub.delegated_credentials.cards import cache as cache_module
from connection_hub.delegated_credentials.cards.cache import (
    CARD_CACHE_KIND_CARD,
    CARD_CACHE_KIND_REVOKED,
    CardCacheUnusable,
    DelegatedCardRuntimeCache,
)
from connection_hub.delegated_credentials.cards.identity import CARD_KIND_AGENT
from connection_hub.delegated_credentials.cards.model import (
    CardAuthority,
    NamedServiceSelection,
)

ACCESS_ID = "aut_0123456789abcdef"


def _authority(revision: int) -> CardAuthority:
    return CardAuthority(
        access_id=ACCESS_ID,
        client_id="codex",
        grantor_subject="user-1",
        delegate_subject="integration:codex:user-1",
        source="oauth",
        card_kind=CARD_KIND_AGENT,
        card_revision=revision,
        operations=("work.read",),
        resource_grants={"https://hub.example.test/mcp/problem_board": ("work:read",)},
        resource_operations={},
        named_service_operations=NamedServiceSelection.unknown(),
        expires_at=2_000_000_000,
        properties={"labels": ["a", "b"], "nested": {"k": [1, 2]}},
    )


def _card_bytes(revision: int) -> bytes:
    return json.dumps(
        {"kind": CARD_CACHE_KIND_CARD, "authority": _authority(revision).to_dict()}
    ).encode("utf-8")


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    async def get(self, key: str) -> bytes | None:
        return self.values.get(key)


@pytest.fixture(autouse=True)
def _empty_memo():
    memo = getattr(cache_module, "_DECODE_MEMO", {})
    memo.clear()
    yield
    memo.clear()


def _cache(redis: _Redis, project: str = "p") -> DelegatedCardRuntimeCache:
    return DelegatedCardRuntimeCache(redis, tenant="t", project=project)


def test_the_same_bytes_are_parsed_once(monkeypatch) -> None:
    redis = _Redis()
    cache = _cache(redis)
    redis.values[cache.card_key(ACCESS_ID)] = _card_bytes(1)
    calls = []
    original = CardAuthority.from_mapping.__func__

    def counting(cls, value):
        calls.append(1)
        return original(cls, value)

    monkeypatch.setattr(CardAuthority, "from_mapping", classmethod(counting))
    first = asyncio.run(cache.read(ACCESS_ID))
    second = asyncio.run(cache.read(ACCESS_ID))
    assert first is second
    assert first.authority.card_revision == 1
    assert len(calls) == 1


def test_a_revocation_is_never_answered_from_the_memo() -> None:
    redis = _Redis()
    cache = _cache(redis)
    key = cache.card_key(ACCESS_ID)
    redis.values[key] = _card_bytes(1)
    assert asyncio.run(cache.read(ACCESS_ID)).is_card
    redis.values[key] = json.dumps({"kind": CARD_CACHE_KIND_REVOKED, "card_revision": 2}).encode()
    entry = asyncio.run(cache.read(ACCESS_ID))
    assert entry.is_revoked and entry.authority is None
    redis.values.pop(key)
    assert asyncio.run(cache.read(ACCESS_ID)) is None


def test_an_edited_card_is_parsed_again() -> None:
    redis = _Redis()
    cache = _cache(redis)
    key = cache.card_key(ACCESS_ID)
    redis.values[key] = _card_bytes(1)
    assert asyncio.run(cache.read(ACCESS_ID)).authority.card_revision == 1
    redis.values[key] = _card_bytes(2)
    assert asyncio.run(cache.read(ACCESS_ID)).authority.card_revision == 2


def test_projects_never_share_an_entry() -> None:
    redis = _Redis()
    a, b = _cache(redis, "a"), _cache(redis, "b")
    redis.values[a.card_key(ACCESS_ID)] = _card_bytes(1)
    redis.values[b.card_key(ACCESS_ID)] = _card_bytes(1)
    assert asyncio.run(a.read(ACCESS_ID)) is not asyncio.run(b.read(ACCESS_ID))


def test_a_damaged_projection_still_raises_every_time() -> None:
    redis = _Redis()
    cache = _cache(redis)
    redis.values[cache.card_key(ACCESS_ID)] = b"{not json"
    for _ in range(2):
        with pytest.raises(CardCacheUnusable):
            asyncio.run(cache.read(ACCESS_ID))
    assert not cache_module._DECODE_MEMO


def test_the_memo_is_bounded(monkeypatch) -> None:
    monkeypatch.setattr(cache_module, "_DECODE_MEMO_MAX", 3)
    redis = _Redis()
    cache = _cache(redis)
    for revision in range(1, 6):
        redis.values[cache.card_key(ACCESS_ID)] = _card_bytes(revision)
        asyncio.run(cache.read(ACCESS_ID))
    assert len(cache_module._DECODE_MEMO) == 3


def _read_twice(cache: DelegatedCardRuntimeCache):
    return asyncio.run(cache.read(ACCESS_ID)), asyncio.run(cache.read(ACCESS_ID))


def test_one_read_cannot_change_what_another_sees() -> None:
    redis = _Redis()
    cache = _cache(redis)
    redis.values[cache.card_key(ACCESS_ID)] = _card_bytes(1)
    first, second = _read_twice(cache)
    authority = first.authority
    attempts = [
        lambda: authority.resource_grants.__setitem__("https://evil.test/mcp", ("work:write",)),
        lambda: authority.resource_grants.update({"x": ("y",)}),
        lambda: authority.resource_grants.pop("https://hub.example.test/mcp/problem_board"),
        lambda: authority.properties["labels"].append("c"),
        lambda: authority.properties["nested"].__setitem__("k", []),
        lambda: authority.properties["nested"]["k"].clear(),
        lambda: authority.resource_operations.setdefault("x", ()),
    ]
    for attempt in attempts:
        with pytest.raises(TypeError):
            attempt()
    assert dict(second.authority.resource_grants) == {
        "https://hub.example.test/mcp/problem_board": ("work:read",)
    }
    assert second.authority.properties == {"labels": ["a", "b"], "nested": {"k": [1, 2]}}


def test_a_remembered_card_reads_like_a_fresh_parse() -> None:
    redis = _Redis()
    cache = _cache(redis)
    raw = _card_bytes(1)
    redis.values[cache.card_key(ACCESS_ID)] = raw
    remembered = asyncio.run(cache.read(ACCESS_ID)).authority
    fresh = CardAuthority.from_mapping(json.loads(raw)["authority"])
    assert remembered == fresh
    assert remembered.to_dict() == fresh.to_dict()
    assert json.dumps(remembered.to_dict(), sort_keys=True) == json.dumps(fresh.to_dict(), sort_keys=True)
    assert remembered.content_hash() == fresh.content_hash()
    copied = copy.deepcopy(remembered.properties)
    copied["labels"].append("c")
    assert type(copied) is dict and type(copied["labels"]) is list
    assert dataclasses.replace(remembered, card_revision=2).card_revision == 2


def test_freezing_never_touches_a_shared_object() -> None:
    shared = NamedServiceSelection.unknown()
    before = type(getattr(shared, "operations", {}))
    redis = _Redis()
    cache = _cache(redis)
    redis.values[cache.card_key(ACCESS_ID)] = _card_bytes(1)
    asyncio.run(cache.read(ACCESS_ID))
    assert type(getattr(NamedServiceSelection.unknown(), "operations", {})) is before


def _read_authority(revision: int = 1) -> CardAuthority:
    redis = _Redis()
    cache = _cache(redis)
    redis.values[cache.card_key(ACCESS_ID)] = _card_bytes(revision)
    return asyncio.run(cache.read(ACCESS_ID)).authority


def test_a_remembered_card_hashes_once(monkeypatch) -> None:
    from connection_hub.delegated_credentials.cards import model as model_module

    remembered = _read_authority()
    expected = model_module.card_authority_payload_hash(_authority(1).to_dict())
    calls = []
    original = model_module.card_authority_payload_hash

    def counting(value):
        calls.append(1)
        return original(value)

    monkeypatch.setattr(model_module, "card_authority_payload_hash", counting)
    assert remembered.content_hash() == expected
    assert remembered.content_hash() == expected
    assert calls == []


def test_a_changed_copy_never_answers_with_the_remembered_hash() -> None:
    remembered = _read_authority()
    original_hash = remembered.content_hash()

    replaced = dataclasses.replace(remembered, card_revision=2)
    assert replaced.content_hash() != original_hash
    assert replaced.content_hash() == _authority(2).content_hash()

    # A shallow copy shares the read-only fields, so it may keep the hash, until a field is swapped.
    shallow = copy.copy(remembered)
    assert shallow.content_hash() == original_hash
    object.__setattr__(shallow, "card_revision", 3)
    assert shallow.content_hash() != original_hash

    # A deep copy hands back plain containers that can change, so it forgets the hash.
    deep = copy.deepcopy(remembered)
    assert deep.__dict__.get("_remembered_content_hash") is None
    deep.properties["labels"].append("c")
    assert deep.content_hash() != original_hash


def test_a_fresh_parse_is_hashed_as_before() -> None:
    fresh = _authority(1)
    assert "_remembered_content_hash" not in fresh.__dict__
    assert fresh.content_hash() == _read_authority().content_hash()
