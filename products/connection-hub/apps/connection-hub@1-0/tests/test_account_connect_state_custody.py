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
    """Stands in for the provider exchange only; the state is created and
    consumed by the real package functions, so signing, verification and the
    store are the production ones."""

    async def start_oauth(self, payload, *, user_id, callback_url, state_store, state_secret):
        from connection_hub.delegated_to_kdcube.oauth import create_oauth_state

        created = await create_oauth_state(
            state_store,
            secret=state_secret,
            user_id=user_id,
            provider_id=str(payload.get("provider_id") or ""),
            connector_app_id="google-app",
            claims=("gmail.read",),
        )
        return {"ok": True, "state": created["state"]}

    async def complete_oauth(self, *, code, state, callback_url, state_store, state_secret, client_secret_resolver, refresh_lock):
        from connection_hub.delegated_to_kdcube.oauth import consume_oauth_state

        payload = await consume_oauth_state(state_store, state=state, secret=state_secret)
        return {"provider_id": payload["provider_id"], "connector_app_id": payload["connector_app_id"], "account": {"account_id": "acc-1"}}


@pytest.fixture
def routes(monkeypatch, module_and_entrypoint):
    module, entrypoint, redis = module_and_entrypoint
    monkeypatch.setattr(module, "_platform_user_id", lambda _entrypoint, user_id=None: "u1")
    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda _entrypoint, _user: _Operations())
    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_callback_url", lambda _entrypoint, _request: "https://x/cb")
    return module, entrypoint, redis


async def _start(module, entrypoint):
    return await module.ConnectionHubEntrypoint.delegated_to_kdcube_start_oauth(
        entrypoint, data={"provider_id": "google"}, request=_request()
    )


async def _callback(module, entrypoint, state):
    response = await module.ConnectionHubEntrypoint.delegated_to_kdcube_oauth_callback(
        entrypoint, request=_request(), code="c", state=state
    )
    return response.body.decode("utf-8")


def _assert_coded_page(body, code):
    assert f"Reason code: {code}" in body
    for leak in ("Connection refused", "Traceback", "OAuth state", "signature", "ValueError"):
        assert leak not in body


@pytest.mark.asyncio
async def test_a_real_round_trip_connects_and_leaves_nothing(routes):
    module, entrypoint, redis = routes
    started = await _start(module, entrypoint)
    assert started["ok"] is True

    body = await _callback(module, entrypoint, started["state"])

    assert "Connection complete" in body
    assert redis.values == {}
    _assert_coded_page(await _callback(module, entrypoint, started["state"]), module.ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE)


@pytest.mark.asyncio
async def test_start_answers_a_coded_safe_outcome_when_the_state_store_is_unreachable(routes):
    module, entrypoint, _redis = routes
    entrypoint.redis = _UnreachableRedis()

    result = await _start(module, entrypoint)

    assert result == {
        "ok": False,
        "error": module.ACCOUNT_CONNECT_STATE_UNAVAILABLE,
        "message": "The connection attempt could not be stored or read right now. Start the connection again.",
    }


@pytest.mark.asyncio
async def test_a_missing_state_secret_is_coded_at_start_and_at_callback(routes, monkeypatch):
    module, entrypoint, redis = routes
    started = await _start(module, entrypoint)

    async def no_secret(_entrypoint):
        return ""

    monkeypatch.setattr(module, "_delegated_to_kdcube_oauth_state_secret", no_secret)

    result = await _start(module, entrypoint)
    assert result["ok"] is False
    assert result["error"] == module.ACCOUNT_CONNECT_STATE_UNAVAILABLE
    _assert_coded_page(await _callback(module, entrypoint, started["state"]), module.ACCOUNT_CONNECT_STATE_UNAVAILABLE)


def _signed(exp_offset: int, *, secret: str = "account-connect-state-secret") -> str:
    import time as _time

    from connection_hub.delegated_to_kdcube.oauth import sign_state

    return sign_state(
        {"v": 1, "user_id": "u1", "provider_id": "google", "connector_app_id": "google-app", "nonce": "n", "exp": int(_time.time()) + exp_offset},
        secret,
    )


@pytest.mark.asyncio
async def test_an_authentic_expired_state_is_classified_after_verification(routes):
    module, entrypoint, _redis = routes
    _assert_coded_page(await _callback(module, entrypoint, _signed(-5)), module.ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE)


@pytest.mark.asyncio
async def test_an_inauthentic_state_is_refused_even_when_its_payload_says_expired(routes):
    module, entrypoint, _redis = routes
    forged_expired = _signed(-5, secret="someone-else")
    forged_live = _signed(600, secret="someone-else")
    for state in (forged_expired, forged_live, "not-a-state"):
        _assert_coded_page(await _callback(module, entrypoint, state), module.ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE)


@pytest.mark.asyncio
async def test_a_state_expiring_during_the_exchange_is_classified_from_the_verified_payload(routes, monkeypatch):
    """The package's own verification runs after ours; a state that crosses
    its expiry in between reaches the same coded outcome."""
    import time as _time

    module, entrypoint, _redis = routes
    started = await _start(module, entrypoint)
    real_time = _time.time

    class _LateOperations(_Operations):
        async def complete_oauth(self, **kwargs):
            monkeypatch.setattr(module.time, "time", lambda: real_time() + 3600)
            monkeypatch.setattr("connection_hub.delegated_to_kdcube.oauth.time.time", lambda: real_time() + 3600)
            return await super().complete_oauth(**kwargs)

    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda _entrypoint, _user: _LateOperations())

    _assert_coded_page(await _callback(module, entrypoint, started["state"]), module.ACCOUNT_CONNECT_ATTEMPT_UNAVAILABLE)


@pytest.mark.asyncio
async def test_the_page_names_what_was_not_allowed_and_stays_open(routes, monkeypatch):
    from connection_hub.delegated_to_kdcube.operations import NothingGranted

    module, entrypoint, _redis = routes
    body = await _callback(module, entrypoint, (await _start(module, entrypoint))["state"])
    assert "You can close this tab" in body and "window.close()" in body

    class _Partly(_Operations):
        async def complete_oauth(self, **kwargs):
            return {**await super().complete_oauth(**kwargs), "provider_label": "Google", "left_out": ["Read <Docs>"]}

    class _Nothing(_Operations):
        async def complete_oauth(self, **kwargs):
            raise NothingGranted("Google", ["Read <Docs>"])

    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda _entrypoint, _user: _Partly())
    body = await _callback(module, entrypoint, (await _start(module, entrypoint))["state"])
    assert "Connected acc-1, without: Read &lt;Docs&gt;. To add it, start the connection once more and allow it at Google." in body
    assert "Connected, but not everything was allowed" in body and "Connection complete" not in body
    assert "delegated_to_kdcube.account.connected" in body and "window.close()" not in body

    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda _entrypoint, _user: _Nothing())
    body = await _callback(module, entrypoint, (await _start(module, entrypoint))["state"])
    assert "Nothing was connected" in body and "Not allowed at Google: Read &lt;Docs&gt;." in body
    assert "account.connected" not in body


@pytest.mark.asyncio
async def test_unexpected_callback_failures_log_only_code_type_and_incident(routes, monkeypatch, caplog):
    import logging

    module, entrypoint, _redis = routes
    started = await _start(module, entrypoint)

    class _BrokenOperations(_Operations):
        async def complete_oauth(self, **kwargs):
            raise RuntimeError("provider said: secret client id ABC123 rejected at /internal/path")

    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda _entrypoint, _user: _BrokenOperations())
    with caplog.at_level(logging.INFO):
        body = await _callback(module, entrypoint, started["state"])

    _assert_coded_page(body, module.ACCOUNT_CONNECT_FAILED)
    assert "ABC123" not in body and "incident " in body
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "code=account_connect_failed" in logged and "error=RuntimeError" in logged
    assert "ABC123" not in logged and "/internal/path" not in logged
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.asyncio
async def test_unexpected_start_failures_return_and_log_no_exception_text(routes, monkeypatch, caplog):
    import logging

    module, entrypoint, _redis = routes

    class _BrokenOperations(_Operations):
        async def start_oauth(self, payload, **kwargs):
            raise RuntimeError("database at 10.0.0.5 refused user kdcube")

    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda _entrypoint, _user: _BrokenOperations())
    with caplog.at_level(logging.INFO):
        result = await _start(module, entrypoint)

    assert result["ok"] is False and result["error"] == "invalid_delegated_to_kdcube_oauth_request"
    assert "10.0.0.5" not in result["message"] and "incident " in result["message"]
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "10.0.0.5" not in logged and "error=RuntimeError" in logged
    assert all(record.exc_info is None for record in caplog.records)
@pytest.mark.asyncio
async def test_callback_is_coded_when_the_state_store_is_unreachable(routes):
    module, entrypoint, _redis = routes
    started = await _start(module, entrypoint)
    entrypoint.redis = _UnreachableRedis()

    _assert_coded_page(await _callback(module, entrypoint, started["state"]), module.ACCOUNT_CONNECT_STATE_UNAVAILABLE)


@pytest.mark.asyncio
async def test_an_account_that_may_do_more_leads_once_more_to_the_provider_and_keeps_the_address_to_itself(routes, monkeypatch):
    module, entrypoint, _redis = routes
    again = "https://accounts.example/authorize?state=second&login_hint=subject"

    class _AskAgain:
        async def complete_oauth(self, **_kwargs):
            return {"ok": True, "ask_again_url": again, "provider_id": "google", "connector_app_id": "app"}

    started = await _start(module, entrypoint)
    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda _entrypoint, _user: _AskAgain())
    response = await module.ConnectionHubEntrypoint.delegated_to_kdcube_oauth_callback(
        entrypoint, request=_request(), code="c", state=started["state"])
    assert (response.status_code, response.headers["location"], response.body) == (303, again, b"")
    assert response.headers["cache-control"] == "no-store" and response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.asyncio
async def test_another_account_than_the_one_asked_for_is_said_plainly(routes, monkeypatch):
    module, entrypoint, _redis = routes

    class _Another:
        async def complete_oauth(self, **_kwargs):
            raise module.AnotherAccountChosen("Google")

    started = await _start(module, entrypoint)
    monkeypatch.setattr(module, "_delegated_to_kdcube_operations", lambda _entrypoint, _user: _Another())
    body = await _callback(module, entrypoint, started["state"])
    assert "Nothing was changed" in body and "You chose another account at Google." in body
    assert "window.close" not in body
