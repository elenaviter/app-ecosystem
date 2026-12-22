"""An application's bot reports which provider account answered a person's code; only that person connects it."""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from connection_hub.hub import challenge_answers
from connection_hub.hub.edges import ConnectionEdgeStore
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

SECRET, SERVICE, BOT = "s" * 40, "problem-board", "telegram.board"
RESOURCE = "urn:kdcube:identity:provider-claim:telegram"
# The signature a client on the other side must also produce (pinned in the board's tests too).
VECTOR_FIELDS = {"action": "claim", "challenge_id": "code-0123456789abcdef", "provider": "telegram",
                 "provider_subject": "100", "authority_id": BOT, "label": "Ana (@ana)"}
VECTOR = "a188c99e963ea647700ed20331c98150b58655cbfac4af2fec92fc995ce224f9"


class _Redis:
    def __init__(self):
        self.values = {}

    async def set(self, key, value, *, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True


@pytest.fixture
def world(tmp_path, monkeypatch):
    _name, module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
    hub = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    hub.redis = _Redis()
    store, resources, forgotten, projected = ConnectionEdgeStore(tmp_path), [RESOURCE], [], []

    @asynccontextmanager
    async def mutation(_e):
        yield

    async def rows(_e):
        return []

    async def secret(_e, *, secret_path, **_kw):
        return SECRET if secret_path == "board.secret" else ""

    async def forget(_e, edges):
        forgotten.extend(edge["from"]["subject"] for edge in edges)

    async def project(_e, edge):
        projected.append(edge["from"]["subject"])

    for name, value in {
        "_edge_store": lambda _e: store, "_edge_mutation": mutation, "_identity_config": lambda _e: {},
        "_cached_authenticator_rows": rows, "_bundle_secret_value": secret,
        "_remove_connection_edge_projection": forget, "_project_connection_edge": project,
        "_platform_user_id": lambda _e, *, user_id=None: str(user_id or ""),
        "_platform_delegation_grant_options": lambda _e, _user: [],
        "_telegram_link_flow_config": lambda _e: {},
        "matching_authenticator_rows": lambda _c, provider, *, authority_id="", **_kw:
            [{"enabled": True}] if (provider, authority_id) == ("telegram", BOT) else [],
        "_connections_config": lambda _e: {"delegated_credentials": {"admission": {
            "enabled": True, "max_clock_skew_seconds": 300,
            "services": {SERVICE: {"secret_ref": "board.secret", "resources": resources}}}}},
    }.items():
        monkeypatch.setattr(module, name, value)
    return hub, store, resources, forgotten, projected


async def _code(hub, user="user-a"):
    made = await hub.connection_edge_challenge_create(data={"provider": "telegram", "confirm_last": True}, user_id=user)
    return made["challenge"]["challenge_id"]


def _report(code, action="claim", *, secret=SECRET, now=None, **changes):
    signed = challenge_answers.request({"action": action, "challenge_id": code, "provider": "telegram",
                                        "provider_subject": "100", "authority_id": BOT, "label": "Ana (@ana)",
                                        **changes})
    return {**signed, "service_proof": challenge_answers.proof(
        secret=secret, service_id=SERVICE, signed=signed, now=int(time.time()) if now is None else now)}


@pytest.mark.asyncio
async def test_the_whole_way_and_what_each_side_sees(world):
    hub, store, _resources, forgotten, projected = world
    store.upsert_edge(from_provider="telegram", from_subject="1", from_authority_id="telegram.old", to_user_id="user-a",
                      label="Old (@old)")
    code = await _code(hub)
    offered = await hub.connection_edge_challenge_answer(data=_report(code, "offer"))
    assert offered["ok"] and offered["status"] == "pending" and "target_user_id" not in offered
    assert (await hub.connection_edge_challenge_answer(data=_report(code)))["status"] == "claimed"
    assert projected == [] and [edge["from"]["subject"] for edge in store.list_edges()] == ["1"]
    seen = await hub.connection_edge_challenge_status(challenge_id=code, user_id="user-a")
    assert (seen["challenge"]["label"], seen["replaces"]) == ("Ana (@ana)", ["Old (@old)"])
    stranger = await hub.connection_edge_challenge_confirm(data={"challenge_id": code, "accept": True}, user_id="user-b")
    assert stranger["error"] == "connection_edge_challenge_not_found"
    done = await hub.connection_edge_challenge_confirm(data={"challenge_id": code, "accept": True}, user_id="user-a")
    assert done["ok"] and (forgotten, projected) == (["1"], ["100"])
    assert [edge["from"]["subject"] for edge in store.list_edges()] == ["100"]
    assert (await hub.connection_edge_challenge_answer(data=_report(code, "disconnect")))["status"] == "disconnected"
    assert forgotten == ["1", "100"] and store.list_edges() == []
    store.upsert_edge(from_provider="telegram", from_subject="100", from_authority_id=BOT, to_user_id="user-b")
    seen = await hub.connection_edge_challenge_status(challenge_id=code, user_id="user-a")
    assert "edge" not in seen and "user-b" not in str(seen), "never whose it became"


@pytest.mark.asyncio
async def test_not_mine_ends_the_code_and_its_person_sees_it(world):
    hub, store, *_ = world
    code = await _code(hub)
    assert (await hub.connection_edge_challenge_answer(data=_report(code, "refuse")))["status"] == "refused"
    seen = await hub.connection_edge_challenge_status(challenge_id=code, user_id="user-a")
    assert seen["challenge"]["status"] == "refused"
    done = await hub.connection_edge_challenge_confirm(data={"challenge_id": code, "accept": True}, user_id="user-a")
    assert done["error"] == "connection_edge_challenge_not_claimed" and store.list_edges() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("provider_subject", "666"), ("label", "Support"), ("action", "refuse"),
                                         ("challenge_id", "another-code"), ("authority_id", "telegram.other")])
async def test_a_changed_report_is_refused(world, field, value):
    hub, store, *_ = world
    code = await _code(hub)
    answer = await hub.connection_edge_challenge_answer(data={**_report(code), field: value})
    assert (answer["error"], answer["reason"]) == ("connection_edge_challenge_answer_proof_invalid", "signature_invalid")
    assert store.get_edge_challenge(challenge_id=code)["status"] == "pending"


@pytest.mark.asyncio
async def test_a_report_counts_once_in_its_time_from_a_permitted_service_with_a_known_bot(world):
    hub, store, resources, *_ = world
    code = await _code(hub)
    report = _report(code, "offer")
    assert (await hub.connection_edge_challenge_answer(data=report))["ok"]
    expected = {
        "replayed": (report, "connection_edge_challenge_answer_proof_replayed"),
        "old": (_report(code, now=int(time.time()) - 301), "connection_edge_challenge_answer_proof_invalid"),
        "wrong key": (_report(code, secret="x" * 40), "connection_edge_challenge_answer_proof_invalid"),
        "no proof": ({**report, "service_proof": None}, "connection_edge_challenge_answer_requires_service_proof"),
        "unknown bot": (_report(code, authority_id="telegram.none"),
                        "connection_edge_challenge_answer_authority_unknown"),
        "no label": (_report(code, label=""), "connection_edge_challenge_answer_invalid"),
        "too long": (_report(code, label="x" * 201), "connection_edge_challenge_answer_invalid"),
        "action": (_report(code, "confirm"), "connection_edge_challenge_answer_invalid"),
    }
    for case, (data, error) in expected.items():
        assert (await hub.connection_edge_challenge_answer(data=data))["error"] == error, case
    resources[:] = ["urn:kdcube:identity:provider-subject:telegram"]   # the older permission is not this one
    assert (await hub.connection_edge_challenge_answer(data=_report(code)))["error"] \
        == "connection_edge_challenge_answer_not_permitted"
    assert store.get_edge_challenge(challenge_id=code)["status"] == "pending"


@pytest.mark.asyncio
async def test_confirming_needs_a_signed_in_person_and_a_plain_yes_or_no(world):
    hub, *_ = world
    code = await _code(hub)
    for user in ("", "anonymous"):
        assert (await hub.connection_edge_challenge_confirm(data={"challenge_id": code, "accept": True}, user_id=user))[
            "error"] == "connection_edge_challenge_requires_authenticated_user"
    for accept in (None, "yes", 1):
        assert (await hub.connection_edge_challenge_confirm(data={"challenge_id": code, "accept": accept},
                                                            user_id="user-a"))["error"] \
            == "connection_edge_challenge_confirmation_required"


@pytest.mark.asyncio
async def test_neither_the_code_nor_the_account_is_logged(world, caplog):
    hub, *_ = world
    code = await _code(hub)
    with caplog.at_level(logging.INFO):
        await hub.connection_edge_challenge_answer(data=_report(code, provider_subject="4242424242"))
    assert "challenge_answer" in caplog.text and code not in caplog.text and "4242424242" not in caplog.text


def test_the_signature_both_sides_pin():
    assert challenge_answers.signature(secret=SECRET, service_id=SERVICE, timestamp="1800000000", nonce="n" * 32,
                                       signed=challenge_answers.request(VECTOR_FIELDS)) == VECTOR
