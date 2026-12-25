"""W1874: a proven service asks one named person to confirm one action; Hub issues nothing.

Create and poll are open only to a registered admission service whose resources
name the action-confirmation resource, proven by its own one-use HMAC. Only the
named person, signed in, reads and decides. The store runs its real Lua against
REDIS_URL (a disposable Redis); without it these tests skip and say so.
"""
from __future__ import annotations

import os
import secrets
import uuid
from pathlib import Path

import pytest
import pytest_asyncio

from connection_hub.delegated_credentials import action_confirmation as ac
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

pytestmark = pytest.mark.asyncio
SECRET = "s" * 40
OTHER_SECRET = "o" * 40
SERVICE = "problem-board"
NOW = 1_800_000_000
LINES = ["Reveal the project secret test.a.password of Quickstart works on the board."]


class _Nonces:
    def __init__(self):
        self.values = {}

    async def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True


@pytest_asyncio.fixture
async def world(monkeypatch):
    redis_url = os.environ.get("REDIS_URL") or ""
    if not redis_url:
        pytest.skip("REDIS_URL is not set; the action confirmation Lua needs a disposable Redis")
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.from_url(redis_url)
    try:
        await client.ping()
    except Exception as exc:  # pragma: no cover - environment guard
        pytest.skip(f"Redis at REDIS_URL is unusable: {exc}")
    _name, module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.redis = _Nonces()
    tenant, project = f"ac-{uuid.uuid4().hex[:10]}", f"p-{uuid.uuid4().hex[:10]}"
    state = {"user": "", "services": {
        SERVICE: {"label": "Problem Board", "secret_ref": "board.secret", "resources": [ac.RESOURCE]},
        "other-service": {"secret_ref": "other.secret", "resources": ["urn:kdcube:identity:provider-subject:slack"]},
    }}
    monkeypatch.setattr(module, "_connections_config", lambda _e: {
        "delegated_credentials": {"admission": {"enabled": True, "max_clock_skew_seconds": 300,
                                                 "services": state["services"]}}})

    async def secret(_e, *, secret_path, **_kw):
        return {"board.secret": SECRET, "other.secret": OTHER_SECRET}.get(secret_path, "")

    monkeypatch.setattr(module, "_bundle_secret_value", secret)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _e: (tenant, project))
    monkeypatch.setattr(module, "_action_confirmation_store",
                        lambda _e: ac.ActionConfirmationStore(client, tenant, project))
    monkeypatch.setattr(module, "_platform_user_payload",
                        lambda _e, user_id=None: {"sub": state["user"], "user_id": state["user"]} if state["user"] else {})
    try:
        yield module, instance, state, client, f"{tenant}:{project}:"
    finally:
        async for key in client.scan_iter(f"{tenant}:{project}:*"):
            await client.delete(key)
        await client.aclose()


def _proof(operation, digest, *, service=SERVICE, secret=SECRET, timestamp=NOW):
    nonce = secrets.token_hex(16)
    return {"service_id": service, "timestamp": str(timestamp), "nonce": nonce,
            "signature": ac.signature(secret=secret, service_id=service, timestamp=str(timestamp), nonce=nonce,
                                      operation=operation, digest=digest)}


def _create(module, instance, *, subject="alice", lines=LINES, purpose="reveal", proof=None, now=NOW):
    digest = ac.request_digest(subject=subject, lines=lines, purpose=purpose)
    payload = {"subject": subject, "lines": lines, "purpose": purpose,
               "service_proof": proof or _proof(ac.OPERATION_CREATE, digest)}
    return module._action_confirmation_create(instance, payload, now=now)


def _poll(module, instance, cid, *, proof=None, now=NOW):
    return module._action_confirmation_poll(
        instance, {"confirmation_id": cid,
                   "service_proof": proof or _proof(ac.OPERATION_POLL, ac.poll_digest(cid))}, now=now)


async def test_the_named_person_approves_and_the_service_reads_it_once(world):
    module, instance, state, client, prefix = world
    created = await _create(module, instance)
    assert created["ok"] is True and created["expires_at"] == NOW + ac.TTL_SECONDS
    cid = created["confirmation_id"]
    assert created["confirm_path"].endswith(f"/connection-hub@1-0/public/widgets/connections_settings?confirm={cid}")
    assert (await _poll(module, instance, cid))["status"] == ac.POLL_PENDING

    # Nobody signed in, and anyone but the named person, sees nothing and decides nothing.
    for user in ("", "bob"):
        state["user"] = user
        assert (await module._action_confirmation_read(instance, {"confirmation_id": cid}, now=NOW))["ok"] is False
        decided = await module._action_confirmation_decide(
            instance, {"confirmation_id": cid, "decision": "approved"}, now=NOW)
        assert decided["ok"] is False
    state["user"] = "alice"
    seen = await module._action_confirmation_read(instance, {"confirmation_id": cid}, now=NOW + 1)
    assert (seen["lines"], seen["service_label"], seen["state"]) == (LINES, "Problem Board", "pending")
    assert (await module._action_confirmation_decide(
        instance, {"confirmation_id": cid, "decision": "approved"}, now=NOW + 2)) == {"ok": True, "state": "approved"}
    again = await module._action_confirmation_decide(instance, {"confirmation_id": cid, "decision": "denied"},
                                                     now=NOW + 3)
    assert again["error"] == "action_confirmation_already_decided"

    answer = await _poll(module, instance, cid, now=NOW + 4)
    assert answer == {"ok": True, "status": "approved", "decided_by": "alice"}
    assert (await _poll(module, instance, cid, now=NOW + 5))["status"] == ac.POLL_REPLAYED


async def test_only_a_proven_service_with_the_resource_creates_or_polls(world):
    module, instance, state, _client, _prefix = world
    digest = ac.request_digest(subject="alice", lines=LINES, purpose="reveal")
    refused = [
        (_proof(ac.OPERATION_CREATE, digest, service="other-service", secret=OTHER_SECRET), "action_confirmation_not_permitted"),
        (_proof(ac.OPERATION_CREATE, digest, service="unknown"), "action_confirmation_not_permitted"),
        (_proof(ac.OPERATION_CREATE, digest, secret="w" * 40), "action_confirmation_proof_invalid"),
        (_proof(ac.OPERATION_POLL, digest), "action_confirmation_proof_invalid"),  # another operation's proof
        (_proof(ac.OPERATION_CREATE, "e" * 64), "action_confirmation_proof_invalid"),  # another request's proof
        (_proof(ac.OPERATION_CREATE, digest, timestamp=NOW - 3600), "action_confirmation_proof_invalid"),
        ({}, "action_confirmation_requires_service_proof"),
    ]
    for proof, code in refused:
        answer = await _create(module, instance, proof=proof or {"service_id": ""})
        assert (answer["ok"], answer["error"]) == (False, code), code
    # The proof signs the approver: the same proof for another person is refused.
    proof = _proof(ac.OPERATION_CREATE, digest)
    assert (await _create(module, instance, subject="bob", proof=proof))["error"] == "action_confirmation_proof_invalid"
    proof = _proof(ac.OPERATION_CREATE, digest)
    assert (await _create(module, instance, proof=proof))["ok"] is True
    replayed = await _create(module, instance, proof=proof)
    assert replayed["error"] == "action_confirmation_proof_replayed"
    bad_lines = await _create(module, instance, lines=["two\nlines"])
    assert bad_lines["error"] == "action_confirmation_lines_invalid"

    cid = (await _create(module, instance))["confirmation_id"]
    stolen = _proof(ac.OPERATION_POLL, ac.poll_digest(cid), service="other-service", secret=OTHER_SECRET)
    assert (await _poll(module, instance, cid, proof=stolen))["error"] == "action_confirmation_not_permitted"
    wrong_id = _proof(ac.OPERATION_POLL, ac.poll_digest("x" * 43))
    assert (await _poll(module, instance, cid, proof=wrong_id))["error"] == "action_confirmation_proof_invalid"


async def test_a_denial_and_an_expiry_are_what_the_service_learns(world):
    module, instance, state, _client, _prefix = world
    state["user"] = "alice"
    denied = (await _create(module, instance))["confirmation_id"]
    await module._action_confirmation_decide(instance, {"confirmation_id": denied, "decision": "denied"}, now=NOW + 1)
    assert await _poll(module, instance, denied, now=NOW + 2) == {"ok": True, "status": "denied", "decided_by": "alice"}

    late = (await _create(module, instance))["confirmation_id"]
    after = NOW + ac.TTL_SECONDS
    decided = await module._action_confirmation_decide(
        instance, {"confirmation_id": late, "decision": "approved"}, now=after)
    assert decided["error"] == "action_confirmation_not_found"
    assert (await _poll(module, instance, late, now=after))["status"] == ac.POLL_EXPIRED
    maybe = await module._action_confirmation_decide(
        instance, {"confirmation_id": denied, "decision": "maybe"}, now=NOW + 3)
    assert maybe["error"] == "action_confirmation_decision_invalid"
