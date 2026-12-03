"""Account-connect attempts live in Redis and expire with the attempt.

Before, each attempt's payload became one record in the deployment's secret
provider (one AWS Secrets Manager secret per attempt on AWS). Abandoned
attempts were never claimed, the provider has no expiry, and the records
accumulated and were billed monthly.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import (
    load_dynamic_module_for_path,
)


def _load_entrypoint_module():
    bundle_root = Path(__file__).resolve().parents[1]
    _module_name, module = load_dynamic_module_for_path(bundle_root / "entrypoint.py")
    return module


class _Pipeline:
    def __init__(self, redis: "_Redis") -> None:
        self._redis = redis
        self._ops: list[tuple[str, tuple]] = []

    def info(self, section):
        self._ops.append(("info", (section,)))
        return self

    def get(self, key):
        self._ops.append(("get", (key,)))
        return self

    def delete(self, key):
        self._ops.append(("delete", (key,)))
        return self

    async def execute(self):
        results = []
        for name, args in self._ops:
            results.append(await getattr(self._redis, name)(*args))
        return results


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.run_id = "run-1"

    async def info(self, section):
        assert section == "server"
        return {"run_id": self.run_id}

    def pipeline(self, *, transaction=True):
        assert transaction is True
        return _Pipeline(self)

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self.values[key] = str(value)
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            removed += int(self.values.pop(key, None) is not None)
            self.ttls.pop(key, None)
        return removed


@pytest.fixture
def module_and_entrypoint(monkeypatch):
    module = _load_entrypoint_module()
    redis = _Redis()

    async def state_secret(_entrypoint):
        return "account-connect-state-secret"

    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_state_secret", state_secret)
    monkeypatch.setattr(module, "get_settings", lambda: SimpleNamespace(REDIS_URL="redis://unused"))
    entrypoint = SimpleNamespace(
        redis=redis,
        runtime_identity=lambda: {"tenant": "tenant-a", "project": "project-a"},
        config=None,
    )
    return module, entrypoint, redis


@pytest.mark.asyncio
async def test_an_abandoned_account_connect_attempt_leaves_only_expiring_redis_keys(module_and_entrypoint):
    module, entrypoint, redis = module_and_entrypoint
    store = module._delegated_to_kdcube_oauth_state_store(entrypoint)

    await store.put("connect-state", {"code_verifier": "verifier-value", "user_id": "u1"}, ttl_seconds=900)

    assert len(redis.values) == 2
    pointer_prefix = "kdcube:connection-hub:tenant-a:project-a:delegated-to-kdcube:oauth-state:"
    payload_prefix = "tenant-a:project-a:kdcube:connection-hub:delegated-to-kdcube:oauth-state:payload:account-connect:"
    assert sorted(key.startswith(pointer_prefix) for key in redis.values) == [False, True]
    assert sum(key.startswith(payload_prefix) for key in redis.values) == 1
    for key, value in redis.values.items():
        assert 0 < redis.ttls[key] <= 900
        assert "verifier-value" not in value
        assert "connect-state" not in value


@pytest.mark.asyncio
async def test_a_claimed_or_restart_fenced_attempt_leaves_nothing(module_and_entrypoint):
    module, entrypoint, redis = module_and_entrypoint
    store = module._delegated_to_kdcube_oauth_state_store(entrypoint)

    await store.put("connect-state", {"user_id": "u1"}, ttl_seconds=900)
    assert await store.pop("connect-state") == {"user_id": "u1"}
    with pytest.raises(module.OneTimeStateUnavailable) as used:
        await store.pop("connect-state")
    assert used.value.code == module.ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE
    assert redis.values == {}

    await store.put("restored-state", {"user_id": "u1"}, ttl_seconds=900)
    redis.run_id = "run-2"
    with pytest.raises(module.OneTimeStateUnavailable) as fenced:
        await store.pop("restored-state")
    assert fenced.value.code == module.ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE
    assert redis.values == {}


def test_the_app_no_longer_builds_a_secret_provider_store_for_attempts():
    module = _load_entrypoint_module()
    assert not hasattr(module, "ephemeral_secret_store")


class _UnreachableRedis:
    def __getattr__(self, name):
        from redis.exceptions import ConnectionError as RedisConnectionError

        def refuse(*_args, **_kwargs):
            raise RedisConnectionError("Error 111 connecting to redis:6379. Connection refused.")

        return refuse


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": "/callback",
            "raw_path": b"",
            "query_string": b"",
            "headers": [(b"host", b"runtime.example.test")],
            "client": ("127.0.0.1", 12345),
            "server": ("runtime.example.test", 443),
        }
    )


class _Operations:
    async def start_oauth(self, payload, *, user_id, callback_url, state_store, state_secret):
        await state_store.put("start-state", {"user_id": user_id}, ttl_seconds=900)
        return {"ok": True}

    async def complete_oauth(self, *, code, state, callback_url, state_store, state_secret, client_secret_resolver):
        await state_store.pop(state)
        return {"account": {}}


@pytest.fixture
def routes(monkeypatch, module_and_entrypoint):
    module, entrypoint, redis = module_and_entrypoint
    monkeypatch.setattr(module, "_platform_user_id", lambda _entrypoint, user_id=None: "u1")
    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda _entrypoint, _user: _Operations())
    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_callback_url", lambda _entrypoint, _request: "https://x/cb")
    monkeypatch.setattr(module, "peek_state_payload", lambda _state: {"user_id": "u1"})
    return module, entrypoint, redis


@pytest.mark.asyncio
async def test_start_answers_a_coded_safe_outcome_when_the_state_store_is_unreachable(routes):
    module, entrypoint, _redis = routes
    entrypoint.redis = _UnreachableRedis()

    result = await module.ConnectionHubEntrypoint.delegated_to_kdcube_start_oauth(
        entrypoint, data={"provider_id": "google"}, request=_request()
    )

    assert result == {
        "ok": False,
        "error": module.ACCOUNT_CONNECT_STATE_UNAVAILABLE,
        "message": "The connection attempt could not be stored or read right now. Start the connection again.",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unreachable", "code"),
    [(True, "account_connect_state_unavailable"), (False, "account_connect_attempt_unavailable")],
)
async def test_callback_answers_a_coded_safe_page(routes, unreachable, code):
    module, entrypoint, _redis = routes
    if unreachable:
        entrypoint.redis = _UnreachableRedis()

    response = await module.ConnectionHubEntrypoint.delegated_to_kdcube_oauth_callback(
        entrypoint, request=_request(), code="c", state="unknown-or-restarted"
    )

    body = response.body.decode("utf-8")
    assert f"Reason code: {code}." in body
    assert "Start the connection again." in body
    assert "Connection refused" not in body
    assert "Traceback" not in body
