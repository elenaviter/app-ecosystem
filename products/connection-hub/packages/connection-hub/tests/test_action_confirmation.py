# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""W1874: one named person confirms one action; Hub issues nothing.

The store tests run the real Lua against REDIS_URL (a disposable Redis);
without it they skip and say so. The rest need no Redis.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest

from connection_hub.delegated_credentials import action_confirmation as ac


def test_lines_are_one_to_four_short_sentences_without_control_characters():
    assert ac.validate_lines(["Reveal the project secret a.b of Quickstart."]) == [
        "Reveal the project secret a.b of Quickstart."]
    for bad in ([], ["x"] * 5, ["x" * 201], ["two\nlines"], "a string", [""], None):
        with pytest.raises(ac.ActionConfirmationError) as refused:
            ac.validate_lines(bad)
        assert refused.value.code == "action_confirmation_lines_invalid"


def test_the_signature_binds_service_time_nonce_operation_and_request():
    base = dict(secret="s" * 32, service_id="problem-board", timestamp="100", nonce="n1",
                operation=ac.OPERATION_CREATE, digest="d" * 64)
    signed = ac.signature(**base)
    assert signed == ac.signature(**base)
    for field, other in (("secret", "t" * 32), ("service_id", "other"), ("timestamp", "101"), ("nonce", "n2"),
                         ("operation", ac.OPERATION_POLL), ("digest", "e" * 64)):
        assert ac.signature(**{**base, field: other}) != signed, field
    with pytest.raises(ac.ActionConfirmationError):
        ac.signature(**{**base, "operation": "delegated_access_create"})


def test_the_request_digest_names_the_approver_and_the_sentences():
    one = ac.request_digest(subject="alice", lines=["Reveal x."], purpose="reveal")
    assert one == ac.request_digest(subject=" alice ", lines=["Reveal x."], purpose="reveal")
    assert one != ac.request_digest(subject="bob", lines=["Reveal x."], purpose="reveal")
    assert one != ac.request_digest(subject="alice", lines=["Reveal y."], purpose="reveal")
    assert one != ac.request_digest(subject="alice", lines=["Reveal x."], purpose="other")


@pytest.fixture
async def store():
    redis_url = os.environ.get("REDIS_URL") or ""
    if not redis_url:
        pytest.skip("REDIS_URL is not set; the action confirmation Lua needs a disposable Redis")
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.from_url(redis_url)
    try:
        await client.ping()
    except Exception as exc:  # pragma: no cover - environment guard
        pytest.skip(f"Redis at REDIS_URL is unusable: {exc}")
    tenant, project = f"ac-{uuid.uuid4().hex[:10]}", f"p-{uuid.uuid4().hex[:10]}"
    try:
        yield ac.ActionConfirmationStore(client, tenant, project, ttl=60), client, f"{tenant}:{project}:"
    finally:
        async for key in client.scan_iter(f"{tenant}:{project}:*"):
            await client.delete(key)
        await client.aclose()


@pytest.mark.asyncio
async def test_only_the_named_person_decides_and_the_service_reads_it_once(store):
    confirmations, client, prefix = store
    cid, expires_at = await confirmations.create(service_id="problem-board", subject="alice",
                                                 lines=["Reveal the project secret a.b of Quickstart."], now=100)
    assert expires_at == 160
    assert (await confirmations.poll(cid, service_id="problem-board", now=101)).status == ac.POLL_PENDING

    seen = await confirmations.read(cid, subject="alice", now=101)
    assert seen.lines == ("Reveal the project secret a.b of Quickstart.",) and seen.state == ac.PENDING
    for other in ("bob", "", "ALICE"):
        with pytest.raises(ac.ActionConfirmationError) as refused:
            await confirmations.read(cid, subject=other, now=101)
        assert refused.value.code == "action_confirmation_not_found"
    with pytest.raises(ac.ActionConfirmationError) as refused:
        await confirmations.decide(cid, subject="bob", decision=ac.APPROVED, now=102)
    assert refused.value.code == "action_confirmation_not_found"

    await confirmations.decide(cid, subject="alice", decision=ac.APPROVED, now=103)
    with pytest.raises(ac.ActionConfirmationError) as refused:
        await confirmations.decide(cid, subject="alice", decision=ac.DENIED, now=104)
    assert refused.value.code == "action_confirmation_already_decided"

    # another service learns nothing, not even that it exists, and the decision stays for the service that asked
    assert (await confirmations.poll(cid, service_id="another-service", now=105)).status == ac.POLL_EXPIRED
    first = await confirmations.poll(cid, service_id="problem-board", now=105)
    assert (first.status, first.decided_by, first.decided) == (ac.APPROVED, "alice", True)
    again = await confirmations.poll(cid, service_id="problem-board", now=106)
    assert (again.status, again.decided_by) == (ac.POLL_REPLAYED, "")

    # The record holds the sentences and who decided, never a grant, token or Card.
    [key] = [key async for key in client.scan_iter(f"{prefix}*")]
    assert cid not in key.decode()
    stored = json.loads(await client.get(key))
    assert set(stored) == {"schema", "service_id", "subject", "lines", "state", "created_at", "expires_at",
                           "decided_by", "decided_at"}


@pytest.mark.asyncio
async def test_a_denial_is_read_once_and_an_expired_one_cannot_be_decided(store):
    confirmations, _client, _prefix = store
    denied, _ = await confirmations.create(service_id="problem-board", subject="alice", lines=["Reveal x."], now=100)
    await confirmations.decide(denied, subject="alice", decision=ac.DENIED, now=101)
    result = await confirmations.poll(denied, service_id="problem-board", now=102)
    assert (result.status, result.decided_by) == (ac.DENIED, "alice")

    late, _ = await confirmations.create(service_id="problem-board", subject="alice", lines=["Reveal y."], now=100)
    with pytest.raises(ac.ActionConfirmationError) as refused:
        await confirmations.decide(late, subject="alice", decision=ac.APPROVED, now=160)
    assert refused.value.code == "action_confirmation_not_found"
    assert (await confirmations.poll(late, service_id="problem-board", now=161)).status == ac.POLL_EXPIRED

    with pytest.raises(ac.ActionConfirmationError):
        await confirmations.decide("not-an-id", subject="alice", decision=ac.APPROVED)
    with pytest.raises(ac.ActionConfirmationError):
        await confirmations.decide(denied, subject="alice", decision="maybe")
    assert (await confirmations.poll("not-an-id", service_id="problem-board")).status == ac.POLL_EXPIRED
    assert (await confirmations.poll("x" * 43, service_id="problem-board")).status == ac.POLL_EXPIRED
