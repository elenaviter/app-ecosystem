from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest

from connection_hub.hub.edges import ConnectionEdgeStore
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import (
    load_dynamic_module_for_path,
)


class _Pipeline:
    def __init__(self, redis: "FakeRedis") -> None:
        self.redis = redis
        self.operations: list[tuple[str, str]] = []

    def info(self, section: str) -> "_Pipeline":
        self.operations.append(("info", section))
        return self

    def get(self, key: str) -> "_Pipeline":
        self.operations.append(("get", key))
        return self

    async def execute(self):
        return [
            {"run_id": self.redis.run_id}
            if operation == "info"
            else self.redis.values.get(argument)
            for operation, argument in self.operations
        ]


class FakeRedis:
    def __init__(self) -> None:
        self.run_id = "run-a"
        self.values: dict[str, str] = {}

    async def info(self, section: str):
        assert section == "server"
        return {"run_id": self.run_id}

    def pipeline(self, *, transaction: bool):
        assert transaction is True
        return _Pipeline(self)

    async def get(self, key: str):
        return self.values.get(key)

    async def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,
    ):
        del ex
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def delete(self, key: str):
        return int(self.values.pop(key, None) is not None)

    async def eval(self, _script: str, _numkeys: int, key: str, *args: str):
        if len(args) == 1:
            [token] = args
            if self.values.get(key) != token:
                return 0
            return await self.delete(key)
        encoded, revision, run_id = args
        existing = json.loads(self.values[key]) if key in self.values else None
        if isinstance(existing, dict) and existing.get("redis_run_id") == run_id:
            existing_revision = int(existing.get("edge_revision") or 0)
            if existing_revision > int(revision):
                return 0
            if existing_revision == int(revision):
                return 1 if self.values[key] == encoded else -1
        self.values[key] = encoded
        return 1


class ProjectionDeleteFailRedis(FakeRedis):
    async def delete(self, key: str):
        if ":principal:" in key:
            raise RuntimeError("redis unavailable")
        return await super().delete(key)


def _entrypoint_module():
    bundle_root = Path(__file__).resolve().parents[1]
    _name, module = load_dynamic_module_for_path(bundle_root / "entrypoint.py")
    return module


@pytest.mark.asyncio
@pytest.mark.parametrize("invocation", ["direct", "data", "nested_data"])
async def test_delegated_identity_scope_ignores_forged_authority(
    tmp_path, monkeypatch, invocation
):
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    store = ConnectionEdgeStore(tmp_path)
    monkeypatch.setattr(module, "_edge_store", lambda _entrypoint: store)
    credential = {
        "credential_kind": "delegated_client_access",
        "issuer_authority_id": "delegated_client",
        "subject": "integration:client-1:owner-1",
        "attrs": {
            "grantor_subject": "owner-1",
            "identity_scope": "grantor",
        },
    }
    forged = {
        "grantor_roles": ["kdcube:role:super-admin"],
        "grantor_permissions": ["kdcube:*"],
        "economics_budget_bypass": True,
    }
    baseline = await instance.delegated_identity_scope_resolve(credential=credential)
    payload = {"credential": credential, "grantor_authority": forged}
    if invocation == "direct":
        result = await instance.delegated_identity_scope_resolve(**payload)
    elif invocation == "data":
        result = await instance.delegated_identity_scope_resolve(data=payload)
    else:
        result = await instance.delegated_identity_scope_resolve(data={"data": payload})

    assert result == baseline
    assert result["ok"] is True
    assert result["memory_user_ids"] == ["owner-1"]
    assert result["delegate_identity"] == "integration:client-1:owner-1"
    assert not {"roles", "permissions", "budget_bypass"}.intersection(
        result["economics"]
    )


@pytest.mark.asyncio
async def test_edge_operations_update_the_shared_principal_projection(
    tmp_path,
    monkeypatch,
):
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.redis = FakeRedis()
    store = ConnectionEdgeStore(tmp_path)
    monkeypatch.setattr(module, "_edge_store", lambda _entrypoint: store)
    monkeypatch.setattr(
        module,
        "_runtime_tenant_project",
        lambda _entrypoint: ("tenant", "project"),
    )
    monkeypatch.setattr(
        module,
        "_platform_user_id",
        lambda _entrypoint, *, user_id=None: str(user_id or ""),
    )
    monkeypatch.setattr(module, "_identity_config", lambda _entrypoint: {})

    edge = store.upsert_edge(
        from_authority_id="https://issuer.example",
        from_provider="oidc",
        from_subject="subject-1",
        to_user_id="oidc:subject-1",
    )
    await module._project_connection_edge(instance, edge)
    cached = await module._edge_runtime_cache(instance).read(
        authority_id="https://issuer.example",
        subject="subject-1",
    )
    assert cached["platform_user_id"] == "oidc:subject-1"

    projection_key = module._edge_runtime_cache(instance).key(
        authority_id="https://issuer.example",
        subject="subject-1",
    )
    remove_edge = store.remove_edge

    def assert_projection_invalidated_before_remove(**kwargs):
        assert projection_key not in instance.redis.values
        return remove_edge(**kwargs)

    monkeypatch.setattr(store, "remove_edge", assert_projection_invalidated_before_remove)

    removed = await module.ConnectionHubEntrypoint.connection_edge_remove(
        instance,
        authority_id="https://issuer.example",
        provider="oidc",
        provider_subject="subject-1",
        user_id="oidc:subject-1",
    )

    assert removed["ok"] is True
    assert await module._edge_runtime_cache(instance).read(
        authority_id="https://issuer.example",
        subject="subject-1",
    ) is None
    assert module._edge_runtime_cache(instance).mutation_lock_key() not in instance.redis.values


@pytest.mark.asyncio
async def test_edge_mutation_fails_closed_without_shared_redis(tmp_path, monkeypatch):
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    store = ConnectionEdgeStore(tmp_path)
    monkeypatch.setattr(module, "_edge_store", lambda _entrypoint: store)
    monkeypatch.setattr(
        module,
        "_platform_user_id",
        lambda _entrypoint, *, user_id=None: str(user_id or ""),
    )

    monkeypatch.setattr(module, "_telegram_link_flow_config", lambda _entrypoint: {})
    result = await module.ConnectionHubEntrypoint.connection_edge_challenge_create(
        instance,
        user_id="oidc:subject-1",
    )

    assert result["error"] == "connection_edge_coordination_unavailable"
    assert store.list_edges() == []


@pytest.mark.asyncio
async def test_edge_remove_keeps_durable_edge_when_projection_cannot_be_invalidated(
    tmp_path,
    monkeypatch,
):
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.redis = ProjectionDeleteFailRedis()
    store = ConnectionEdgeStore(tmp_path)
    edge = store.upsert_edge(
        from_authority_id="https://issuer.example",
        from_provider="oidc",
        from_subject="subject-1",
        to_user_id="oidc:subject-1",
    )
    monkeypatch.setattr(module, "_edge_store", lambda _entrypoint: store)
    monkeypatch.setattr(
        module,
        "_runtime_tenant_project",
        lambda _entrypoint: ("tenant", "project"),
    )
    monkeypatch.setattr(
        module,
        "_platform_user_id",
        lambda _entrypoint, *, user_id=None: str(user_id or ""),
    )
    await module._project_connection_edge(instance, edge)

    result = await module.ConnectionHubEntrypoint.connection_edge_remove(
        instance,
        authority_id="https://issuer.example",
        provider="oidc",
        provider_subject="subject-1",
        user_id="oidc:subject-1",
    )

    assert result["error"] == "connection_edge_coordination_unavailable"
    assert store.resolve_edge(
        from_authority_id="https://issuer.example",
        from_provider="oidc",
        from_subject="subject-1",
    ) is not None


@pytest.mark.asyncio
async def test_challenge_status_resolves_the_edge_in_its_source_authority(
    tmp_path,
    monkeypatch,
):
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    store = ConnectionEdgeStore(tmp_path)
    for authority_id, target in (
        ("https://issuer-a.example", "oidc:first"),
        ("https://issuer-b.example", "oidc:second"),
    ):
        store.upsert_edge(
            from_authority_id=authority_id,
            from_provider="oidc",
            from_subject="same-subject",
            to_user_id=target,
        )
    challenge = store.create_provider_claim_challenge(
        provider="oidc",
        provider_subject="same-subject",
        metadata={"authority_id": "https://issuer-a.example"},
    )
    monkeypatch.setattr(module, "_edge_store", lambda _entrypoint: store)
    monkeypatch.setattr(
        module,
        "_platform_user_id",
        lambda _entrypoint, *, user_id=None: str(user_id or ""),
    )
    monkeypatch.setattr(
        module,
        "_platform_delegation_grant_options",
        lambda _entrypoint, _user_id: [],
    )

    result = await module.ConnectionHubEntrypoint.connection_edge_challenge_status(
        instance,
        challenge_id=challenge["challenge_id"],
        user_id="oidc:first",
    )

    assert result["ok"] is True
    assert result["edge"]["to"]["user_id"] == "oidc:first"


# What a caller could claim about somebody else, under every name a link's fields have had.
_CLAIMED = {
    "provider": "telegram",
    "provider_subject": "100000001",
    "subject": "100000001",
    "authority_id": "https://issuer.example",
    "platform_user_id": "oidc:caller",
    "label": "not mine",
    "grants": ["everything"],
    "metadata": {"authority_id": "https://issuer.example", "provider_subject": "100000001"},
    "proof": {"challenge_id": "made-up"},
    "status": "pending_target_claim",
}


def _person_operations(module) -> dict[str, str]:
    """Every operation about links that a signed-in person's browser can call, with its function's name."""
    from kdcube_ai_app.infra.plugin.agentic_loader import API_METHOD_ATTR

    found = {}
    for name in dir(module.ConnectionHubEntrypoint):
        spec = getattr(getattr(module.ConnectionHubEntrypoint, name, None), API_METHOD_ATTR, None)
        if spec is not None and spec.route == "operations" and "connection_edge" in spec.alias:
            found[spec.alias] = name
    return found


@pytest.mark.asyncio
async def test_no_call_of_a_signed_in_person_links_an_identity_they_only_name(tmp_path, monkeypatch):
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.redis = FakeRedis()
    store = ConnectionEdgeStore(tmp_path)
    monkeypatch.setattr(module, "_edge_store", lambda _entrypoint: store)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _entrypoint: ("tenant", "project"))
    monkeypatch.setattr(module, "_platform_user_id", lambda _entrypoint, *, user_id=None: str(user_id or ""))
    monkeypatch.setattr(module, "_identity_config", lambda _entrypoint: {})
    monkeypatch.setattr(module, "_telegram_link_flow_config", lambda _entrypoint: {})
    monkeypatch.setattr(
        module, "_platform_delegation_grant_options", lambda _entrypoint, _user: [{"grant": "everything"}]
    )

    operations = _person_operations(module)
    assert {"connection_edges_list", "connection_edge_remove", "connection_edge_challenge_create",
            "connection_edge_challenge_claim", "connection_edge_challenge_status"} <= set(operations)

    # A code of the caller's own, asked for with somebody else's identity in the call, holds nothing of it.
    created = await instance.connection_edge_challenge_create(**_CLAIMED, user_id="oidc:caller")
    assert created["ok"] is True, created
    own_code = created["challenge"]["challenge_id"]
    assert "100000001" not in json.dumps(store.get_edge_challenge(challenge_id=own_code))

    for alias, name in sorted(operations.items()):
        for claimed in (
            _CLAIMED,
            {key: value for key, value in _CLAIMED.items() if key not in {"authority_id", "grants", "metadata"}},
        ):
            # As the server hands a call over: each field of its body by name.
            await getattr(instance, name)(
                **{**claimed, "challenge_id": own_code, "confirmed": True}, user_id="oidc:caller"
            )
            assert store.list_edges() == [], alias
    assert store.get_edge_challenge(challenge_id=own_code)["status"] == "pending"


@pytest.mark.asyncio
async def test_a_code_confirmed_by_telegram_links_and_a_standing_link_stays(tmp_path):
    store = ConnectionEdgeStore(tmp_path)
    standing = store.upsert_edge(
        from_authority_id="https://issuer.example", from_provider="oidc", from_subject="subject-1", to_user_id="oidc:other"
    )
    code = store.create_edge_challenge(provider="telegram", target_user_id="oidc:caller", created_by="oidc:caller")
    done = store.complete_edge_challenge(
        challenge_id=code["challenge_id"], provider="telegram", provider_subject="100000002", completed_by="telegram"
    )
    assert done["ok"] is True
    assert {(row["from"]["subject"], row["to"]["user_id"]) for row in store.list_edges()} == {
        ("subject-1", "oidc:other"), ("100000002", "oidc:caller"),
    }
    assert standing["edge_id"] in {row["edge_id"] for row in store.list_edges()}


_BOT_KEY = "1000:made-up-bot-key-for-this-test-only"


def _signed_by_telegram(number: int, *, bot_key: str = _BOT_KEY) -> str:
    """What a mini app hands over, signed the way Telegram signs it for this made-up bot."""
    fields = {
        "auth_date": str(int(time.time())),
        "query_id": "made-up",
        "user": json.dumps({"id": number, "username": "garden"}),
    }
    text = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hmac.new(b"WebAppData", bot_key.encode(), hashlib.sha256).digest()
    return urlencode({**fields, "hash": hmac.new(key, text.encode(), hashlib.sha256).hexdigest()})


@pytest.mark.asyncio
async def test_a_mini_app_links_only_the_number_telegram_signed(tmp_path, monkeypatch):
    module = _entrypoint_module()
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.redis = FakeRedis()
    store = ConnectionEdgeStore(tmp_path)
    row = {"authenticator_id": "telegram", "authority_id": "telegram", "provider": "telegram"}

    async def bot_key(*_args, **_kwargs):
        return _BOT_KEY

    async def nothing(*_args, **_kwargs):
        return []

    monkeypatch.setattr(module, "_edge_store", lambda _entrypoint: store)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _entrypoint: ("tenant", "project"))
    monkeypatch.setattr(module, "_platform_user_id", lambda _entrypoint, *, user_id=None: str(user_id or ""))
    monkeypatch.setattr(module, "_identity_config", lambda _entrypoint: {})
    monkeypatch.setattr(module, "_telegram_link_flow_config", lambda _entrypoint: {})
    monkeypatch.setattr(module, "matching_authenticator_rows", lambda *_args, **_kwargs: [row])
    monkeypatch.setattr(module, "_cached_authenticator_rows", nothing)
    monkeypatch.setattr(module, "_authenticator_secret_value", bot_key)
    monkeypatch.setattr(module, "_emit_connection_edge_changed", nothing)

    created = await instance.connection_edge_challenge_create(user_id="oidc:caller")
    code = created["challenge"]["challenge_id"]
    signed = _signed_by_telegram(100000002)
    for refused in (
        signed.replace("100000002", "100000001"),
        _signed_by_telegram(100000001, bot_key="1000:another-made-up-bot"),
        urlencode({"user": json.dumps({"id": 100000001})}),
    ):
        answer = await instance.telegram_connection_edge_complete(challenge_id=code, telegram_init_data=refused)
        assert answer["ok"] is False
        assert store.list_edges() == []

    answer = await instance.telegram_connection_edge_complete(
        challenge_id=code, telegram_init_data=signed, provider_subject="100000001"
    )
    assert answer["ok"] is True, answer
    assert [(edge["from"]["subject"], edge["to"]["user_id"]) for edge in store.list_edges()] == [
        ("100000002", "oidc:caller")
    ]
