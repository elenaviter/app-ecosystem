"""An agent's device is approved through the platform's general call, from this app's settings to the new Card.

Real here: PostgreSQL, Redis, the settings as the platform assembles them for this app, the published catalogue, the
sign-in routes, the person's kept yes, the approval and the Card. Stand-ins: the project host's answers about the person.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path

import pytest
import pytest_asyncio

from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.catalog import assembly
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

_name, module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
approval = module.person_device_approval
consents = sys.modules[module.agent_launch_consent.__module__]

pytestmark = [
    pytest.mark.skipif(not hasattr(routes, "approve_device_for_person"), reason="the platform has no general approval yet"),
    pytest.mark.skipif(not (os.environ.get("CONNECTION_HUB_TEST_POSTGRES_DSN") and os.environ.get("REDIS_URL")),
                       reason="needs CONNECTION_HUB_TEST_POSTGRES_DSN and REDIS_URL"),
]

HOST, PERSON, PROJECT = "projects@1-0", "platform:ana", "work:project:one"
# The catalogue has one row for every place this app runs at; the host and the device name the place itself.
ROW, DESK = "*/bundles/*/projects@1-0/public/mcp/desk*", "https://hub.example/bundles/main/projects@1-0/public/mcp/desk"
MAIL = "ana@example.test"
ENTRY = {"application": HOST, "resource": ROW, "profile": "worker", "match": {
    "machine": {"field": "kdcube_machine_id"}, "runtime": {"field": "kdcube_agent_provider"},
    "runtime_session_id": {"field": "kdcube_agent_session_id"},
    "account_fingerprint": {"field": "kdcube_agent_account.email", "compare": "sha256"},
    "authorization_profile": {"field": "kdcube_authorization_profile", "equals": "worker"}}}
SCOPE = {"machines": ["studio"], "accounts": [{"runtime": "codex", "account": MAIL}], "actions": ["run", "approve"],
         "capacity": 2, "expires_at": None}


def _catalog(operations=("item.read", "item.report")):
    return {"delegated_catalog": {
        "version": "1", "capabilities": [{"grant": "work:relay", "label": "Relay"}],
        "resources": [{"resource": ROW, "label": "Desk", "grants": ["work:relay"],
                       "tools": {name: {"grants": ["work:relay"]} for name in ("item.read", "item.report", "item.close")},
                       "authorization_profiles": {
                           "worker": {"scope": "work:profile:worker", "label": "Worker", "operations": list(operations)}}}]}}


class Hub:
    """One running Connection Hub of a deployment of its own."""

    def __init__(self, monkeypatch, tmp_path, redis, pool):
        self.redis, self.pool, self.root = redis, pool, tmp_path
        self.scope = (f"t{uuid.uuid4().hex[:8]}", "main")
        self.approvals, self.waiting = [copy.deepcopy(ENTRY)], {}
        self.app = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
        self.app.redis, self.app.pg_pool = redis, pool
        self.app.runtime_identity = lambda: {"tenant": self.scope[0], "project": self.scope[1]}
        self.app.bundle_storage_root = lambda: tmp_path
        self.project_host = {"ok": True, "owner_subject": PERSON, "resource": DESK, "machines": []}

        async def ask_host(**_):
            return self.project_host

        async def owner_cards(*_a, **_k):
            return True

        monkeypatch.setattr(consents, "call_bundle_operation", ask_host)
        monkeypatch.setattr(consents, "normalize_bundle_operation_result", lambda _operation, answer: answer)
        monkeypatch.setattr(module.ConnectionHubEntrypoint, "_launch_owner_cards", owner_cards)
        monkeypatch.setattr(module, "_protected_lifecycle_actor", lambda _: PERSON)
        monkeypatch.setattr(module, "_platform_user_id", lambda *_a, **_k: PERSON)
        monkeypatch.setattr(module, "_platform_user_payload", lambda *_a, **_k: {
            "sub": PERSON, "user_id": PERSON, "roles": ["kdcube:role:registered"], "permissions": ["work:relay"]})

    async def load(self, operations=("item.read", "item.report")):
        """The settings as the platform hands them to this app when it loads, and the catalogue it publishes."""
        own = {
            "delegated_credentials": {
                "authority": {"backend": "redis-migration-source"},
                "oauth": {"enabled": True, "issuer": "https://hub.example/oauth", "device_approvals": self.approvals,
                          "client_id_metadata_documents": {"enabled": False}}}}
        built = assembly.assemble_delegated_catalog(base_connections=own, app_props={HOST: _catalog(operations)})
        self.app.bundle_props = {
            "project_membership": {"provider": {"bundle_id": HOST, "operation": "project_membership_resolve"}},
            "connections": assembly.with_hub_only_settings(built.connections, settings=own)}
        await module.ensure_delegated_catalog(
            connections=self.app.bundle_props["connections"], store=module.BundleStorageDelegatedCatalogStore(self.root),
            cache=module.DelegatedCatalogRuntimeCache(self.redis, tenant=self.scope[0], project=self.scope[1]), reason="test")
        await consents.launch_consent_store(self.app, *self.scope).ensure_schema()
        await module._project_account_switch(self.app).ensure_schema()

    async def post(self, path, body, kind):
        from starlette.applications import Starlette
        from starlette.requests import Request

        raw = json.dumps(body).encode() if kind == "json" else "&".join(f"{k}={v}" for k, v in body.items()).encode()
        content = "application/json" if kind == "json" else "application/x-www-form-urlencoded"

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        request = Request({
            "type": "http", "method": "POST", "scheme": "https", "path": f"/oauth/{path}", "root_path": "",
            "headers": [(b"content-type", content.encode()), (b"host", b"hub.example")], "query_string": b"",
            "app": Starlette(), "server": ("hub.example", 443), "client": ("192.0.2.1", 1)}, receive)
        await self.app._bind_launch_serving_resolvers(request)   # as the serving process installs them on its app
        answer = await self.app.oauth_post(request=request, path_tail=path)
        return answer.status_code, json.loads(answer.body)

    async def device(self, session="session-1", succeeds=None, **changes):
        """An agent's machine asks for a sign-in; the code it shows."""
        status, client = await self.post("register", {
            "client_name": "Agent", "redirect_uris": ["http://127.0.0.1/callback"], "token_endpoint_auth_method": "none",
            "grant_types": ["urn:ietf:params:oauth:grant-type:device_code", "refresh_token"], "kdcube_app_id": HOST,
            "kdcube_machine_id": "studio", "kdcube_agent_provider": "codex", "kdcube_agent_session_id": session,
            "kdcube_agent_account": {"email": MAIL}, "kdcube_authorization_profile": "worker", **changes}, "json")
        assert status in (200, 201), client
        status, prompt = await self.post("device_authorization", {
            "client_id": client["client_id"], "scope": "work:profile:worker", "resource": DESK,
            **(succeeds or {})}, "form")
        assert status == 200, prompt
        self.waiting[prompt["user_code"]] = {"device_code": prompt["device_code"], "client_id": client["client_id"]}
        return prompt["user_code"]

    async def collect(self, code):
        """The device collects what was approved: what its new Card holds, or the refusal."""
        status, answer = await self.post("token", {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code", **self.waiting[code]}, "form")
        if status != 200:
            return answer["error"]
        service = await module._automation_access_service(self.app, None)
        held = await service.held_card(grantor_subject=PERSON, access_id=answer["access_id"])
        return {key: list(value) for key, value in held.card.resource_operations.items()}

    async def yes(self):
        """The person allows the launches of this project."""
        request = self.app._launch_peer_request(None)
        await self.app._bind_launch_serving_resolvers(request)
        latest = await consents.launch_consent_store(self.app, *self.scope).read(project_ref=PROJECT, owner_subject=PERSON)
        return await self.app.project_agent_launch_consent(request=request, data={
            "project_ref": PROJECT, "action": "grant", "scope": SCOPE, "expected_revision": latest["revision"] if latest else 0})

    async def approve(self, code, *, peer=HOST, **changes):
        with bind_peer_caller_bundle_id(peer):
            return await self.app.project_agent_launch_approve(data={
                "project_ref": PROJECT, "owner_subject": PERSON, "resource": DESK, "machine": "studio", "runtime": "codex",
                "runtime_session_id": "session-1", "run_request_id": "run-1", "user_code": code, "delegated": True,
                "account_fingerprint": hashlib.sha256(MAIL.encode()).hexdigest(), "actor_principal": "card:coordinator",
                "required_grants": ["project.link_worker"],
                **changes})

    async def kept(self, change=None):
        """The terms kept with the person's yes; ``change`` rewrites them where they are kept."""
        table = consents.launch_consent_store(self.app, *self.scope)._table
        async with self.pool.acquire() as connection:
            if change is not None:
                await connection.execute(f"UPDATE {table} SET approval_profile=($1::text)::jsonb", json.dumps(change))
            return json.loads(await connection.fetchval(
                f"SELECT approval_profile::text FROM {table} ORDER BY revision DESC LIMIT 1"))


@pytest_asyncio.fixture
async def hub(monkeypatch, tmp_path):
    import asyncpg
    import redis.asyncio as redis_asyncio

    pool = await asyncpg.create_pool(os.environ["CONNECTION_HUB_TEST_POSTGRES_DSN"], min_size=1, max_size=4)
    client = redis_asyncio.from_url(os.environ["REDIS_URL"], decode_responses=True)
    from kdcube_ai_app.auth.bundle.sessions import BundleSessionAuthority

    async def test_secret(_self):
        return "a-secret-of-this-test-only"

    async def test_redis(_self):
        return client   # the shared one lives as long as the process, a test's event loop doesn't

    monkeypatch.setattr(BundleSessionAuthority, "_resolve_secret", test_secret)
    monkeypatch.setattr(BundleSessionAuthority, "_redis_client", test_redis)
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")   # the one process that writes Cards
    running = Hub(monkeypatch, tmp_path, client, pool)
    await running.load()
    yield running
    await client.aclose()
    await pool.close()


@pytest.mark.asyncio
async def test_from_the_settings_through_a_persons_yes_to_one_new_card(hub):
    given = await hub.yes()
    assert given["ok"] is True, given
    kept = await hub.kept()
    assert kept["profile"] == "worker" and kept["permissions"] == ["work:relay"] and set(kept["match"]) == set(approval.DEVICE_FACTS)
    code = await hub.device()
    first = await hub.approve(code)
    assert (first.get("ok"), first.get("replayed")) == (True, False), first
    again = await hub.approve(code)
    assert again["ok"] is True and again["replayed"] is True
    assert await hub.collect(code) == {ROW: ["item.read", "item.report"]}


def _error(answer):
    assert answer.get("ok") is False, answer
    return answer["error"], answer["status"]


WAITS = ("authorization_pending", "slow_down")
NEW_YES = ("agent_launch_approval_requires_updated_consent", 409)


@pytest.mark.asyncio
async def test_a_kept_yes_that_cannot_be_read_approves_nothing(hub):
    await hub.yes()
    code, kept = await hub.device(), await hub.kept()
    match = kept["match"]
    broken = [
        {key: value for key, value in kept.items() if key != "match"}, {key: value for key, value in kept.items() if key != "profile"},
        *({**kept, "match": one} for one in ({}, None, [], "all", {**match, "machine": {}}, {**match, "machine": {"field": ""}},
                                             {**match, "account_fingerprint": "x"},
                                             {name: fact for name, fact in match.items() if name != "machine"})),
        *({**kept, "profile": one} for one in ("", None, ["worker"])),
    ]
    for terms in broken:
        await hub.kept(terms)
        assert _error(await hub.approve(code)) == NEW_YES, terms
    assert await hub.collect(code) in WAITS
    await hub.kept({**kept, "match": {**match, "account_fingerprint": {"field": "kdcube_agent_account.email", "compare": "md5"}}})
    assert _error(await hub.approve(code)) == ("board_launch_device_mismatch", 403)
    await hub.kept(kept)
    assert (await hub.approve(code))["ok"] is True


@pytest.mark.asyncio
async def test_a_yes_from_before_counts_for_the_profile_it_was_given_for(hub):
    await hub.yes()
    kept = await hub.kept()
    before = {key: kept[key] for key in ("resource", "catalog_version", "permissions")}
    assert before["resource"] == DESK and await hub.kept(before) == before
    code = await hub.device()
    assert (await hub.approve(code))["ok"] is True
    assert await hub.collect(code) == {ROW: ["item.read", "item.report"]}


@pytest.mark.asyncio
async def test_without_its_entry_nothing_is_approved_and_nobody_is_asked(hub):
    await hub.yes()
    code = await hub.device()
    hub.approvals.clear()
    await hub.load()
    missing = ("agent_launch_approval_profile_unavailable", 503)
    assert _error(await hub.approve(code)) == missing and _error(await hub.yes()) == missing
    hub.approvals.append({**copy.deepcopy(ENTRY), "profile": "lead"})   # the settings name another profile than the yes
    await hub.load()
    assert _error(await hub.approve(code)) == NEW_YES
    hub.approvals[:] = [copy.deepcopy(ENTRY)]
    del hub.approvals[0]["match"]["machine"]                            # an entry that no longer names the machine
    await hub.load()
    assert _error(await hub.approve(code)) == missing and _error(await hub.yes()) == missing
    assert await hub.collect(code) in WAITS


@pytest.mark.asyncio
async def test_the_entry_changes_no_catalogue_and_so_no_yes(hub):
    async def version():
        return (await module.BundleStorageDelegatedCatalogStore(hub.root).read_active()).version

    with_entry = await version()
    hub.approvals.clear()
    await hub.load()
    assert await version() == with_entry


@pytest.mark.parametrize("change", [
    {"kdcube_machine_id": "attic"}, {"kdcube_agent_provider": "claude-code"}, {"kdcube_agent_session_id": "session-2"},
    {"kdcube_agent_account": {"email": "bo@example.test"}}, {"kdcube_agent_account": {}}, {"kdcube_authorization_profile": "lead"}, {"kdcube_app_id": "other@1-0"},
])
@pytest.mark.asyncio
async def test_a_device_that_says_something_else_is_refused(hub, change):
    await hub.yes()
    code = await hub.device(**change)
    assert _error(await hub.approve(code)) == ("board_launch_device_mismatch", 403)
    assert await hub.collect(code) in WAITS


@pytest.mark.asyncio
async def test_what_the_call_says_widens_nothing(hub):
    await hub.yes()
    code = await hub.device(kdcube_machine_id="attic")
    assert _error(await hub.approve(code, machine="attic")) == ("agent_launch_consent_outside_scope", 403)
    named = {"profile": "lead", "match": {}, "limited_to": {}, "within": {}, "application": "other@1-0"}
    assert _error(await hub.approve(code, **named)) == ("board_launch_device_mismatch", 403)
    assert _error(await hub.approve(await hub.device(), peer="other@1-0")) == ("agent_launch_consent_project_host_required", 403)


@pytest.mark.asyncio
async def test_a_right_that_came_later_is_not_given(hub):
    await hub.yes()
    await hub.load(operations=("item.read", "item.report", "item.close"))
    code = await hub.device()
    assert (await hub.approve(code))["ok"] is True
    assert await hub.collect(code) == {ROW: ["item.read", "item.report"]}


@pytest.mark.asyncio
async def test_a_yes_taken_back_approves_nothing_more(hub):
    await hub.yes()
    first, second = await hub.device(), await hub.device(session="session-1")
    assert (await hub.approve(first))["ok"] is True
    await hub.app.project_agent_launch_consent(data={"project_ref": PROJECT, "action": "revoke", "expected_revision": 1})
    assert _error(await hub.approve(second, run_request_id="run-2")) == ("agent_launch_consent_required", 403)


@pytest.mark.asyncio
async def test_the_same_approval_twice_at_once_gives_one_card(hub):
    await hub.yes()
    # A new deployment's first look at its Cards sweeps them once; a call during it is told to come back (503).
    assert (await hub.approve(await hub.device(), run_request_id="run-0"))["ok"] is True
    code = await hub.device()
    answers = await asyncio.gather(hub.approve(code), hub.approve(code))
    assert sorted(answer["replayed"] for answer in answers) == [False, True]
    assert await hub.collect(code) == {ROW: ["item.read", "item.report"]}
    assert await hub.collect(code) not in (*WAITS, {ROW: ["item.read", "item.report"]})


@pytest.mark.asyncio
async def test_the_person_themself_approves_a_start_without_a_kept_yes(hub):
    code = await hub.device()
    pressed = {"delegated": False, "actor_principal": f"user:{PERSON}"}
    assert (await hub.approve(code, **pressed))["ok"] is True
    assert await hub.collect(code) == {ROW: ["item.read", "item.report"]}


@pytest.mark.asyncio
async def test_the_owners_no_to_the_replaced_agent_is_kept_before_the_approval(hub, monkeypatch):
    """Which accounts a no closes has its own tests; here: for which Card it is kept, and that no Card comes without it."""
    kept, away = [], []

    class Switch:
        async def said_no(self, *, owner):
            return owner == PERSON

        async def keep_no(self, **word):
            if away:
                raise RuntimeError("the store is away")
            kept.append(word)

    monkeypatch.setattr(module, "_project_account_switch", lambda _app: Switch())
    await hub.yes()
    code = await hub.device()
    away.append(True)
    assert _error(await hub.approve(code, replaces_access_id="card-gone")) == ("agent_launch_approval_unavailable", 503)
    assert await hub.collect(code) in WAITS and kept == []
    away.clear()
    assert (await hub.approve(code, replaces_access_id="card-gone"))["ok"] is True
    assert kept == [{"owner": PERSON, "earlier": None, "client_id": hub.waiting[code]["client_id"]}]
    assert await hub.collect(code) == {ROW: ["item.read", "item.report"]}


@pytest.mark.parametrize("terms", [{}, {"profile": "lead", "match": ENTRY["match"]}])
def test_what_a_kept_yes_was_given_for(terms):
    name, match = approval.kept_terms({"resource": DESK, **terms})
    assert name == terms.get("profile", "worker")
    launch = {"machine": "studio", "runtime": "codex", "account_fingerprint": "f", "runtime_session_id": "s"}
    assert approval.limited_to(match, launch) == {
        "machine": {"field": "kdcube_machine_id", "value": "studio"},
        "runtime": {"field": "kdcube_agent_provider", "value": "codex"},
        "account_fingerprint": {"field": "kdcube_agent_account.email", "compare": "sha256", "value": "f"}}


@pytest.mark.asyncio
async def test_an_agent_that_takes_over_gets_no_more_than_the_other_has_and_once(hub, monkeypatch):
    """The comparison of the two Cards has its own tests in the package; here it answers what the old one holds."""
    from connection_hub.delegated_credentials import card_succession

    monkeypatch.setitem(SCOPE, "actions", ["run", "approve", "rotate_shared"])
    hub.project_host["may_rotate_shared"] = True
    await module.card_succession_store(hub.app, *hub.scope).ensure_schema()
    old, asked = {"operations": ["item.read", "item.close"]}, []

    async def compared(read_held, *, proposal, resource, **about):
        asked.append((about["proof_access_id"], about["predecessor_access_id"], about["project_ref"], about["machine"]))
        if not old["operations"]:
            raise card_succession.CardSuccessionRefused("card_succession_nothing_to_give")
        return {"resource_grants": {resource: ["work:relay"]}, "resource_operations": {resource: old["operations"]},
                "named_service_operations": {}, "account_scope": {}, "invocation_policies": {}}

    async def proven(*_a, **_k):
        return True   # where the proof is looked up needs the durable sign-in store; it has its own tests in the package

    monkeypatch.setattr(module.GrantStore, "card_continuity_proven", proven)
    monkeypatch.setattr(module.GrantStore, "card_credentials_live", proven)
    monkeypatch.setattr(card_succession, "succeeding_selection", compared)
    await hub.yes()
    names = {"proof_access_id": "card-new", "predecessor_access_id": "card-old"}
    form = {"proof_access_id": "card-new", "succeeds_access_id": "card-old", "proof_client_id": "agent",
            "proof_refresh_token": "a-test-only-proof"}
    plain, code = await hub.device(), await hub.device(succeeds=form)
    assert _error(await hub.approve(plain, succeeds=names)) == ("card_succession_mismatch", 409)
    assert _error(await hub.approve(code)) == ("card_succession_mismatch", 409)
    held, old["operations"] = old["operations"], []
    assert _error(await hub.approve(code, succeeds=names)) == ("card_succession_nothing_to_give", 403)
    old["operations"] = held
    first = await hub.approve(code, succeeds=names)
    assert (first.get("ok"), first.get("replayed")) == (True, False), first
    assert (await hub.approve(code, succeeds=names))["replayed"] is True
    assert asked[-1] == ("card-new", "card-old", PROJECT, "studio")
    assert await hub.collect(code) == {ROW: ["item.read"]}
    other = await hub.device(succeeds=form)
    assert _error(await hub.approve(other, succeeds=names, run_request_id="run-2")) == ("card_succession_already_used", 409)
