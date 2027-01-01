"""The Hub's remote A2A connector operations."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import (
    load_dynamic_module_for_path,
)
from test_outside_limits import NEEDS_REDIS, with_limits

PLANTED = "https://evil.example/approve"


def _entrypoint_module():
    bundle_root = Path(__file__).resolve().parents[1]
    _name, module = load_dynamic_module_for_path(bundle_root / "entrypoint.py")
    return module


class _Connector:
    def __init__(self, revision: int = 1) -> None:
        self.revision = revision

    def to_public_dict(self):
        return {"connector_id": "a2a_0123456789abcdef01234567", "revision": self.revision}


class _Service:
    def __init__(self, failure: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self.failure = failure

    async def _record(self, method: str, **kwargs):
        self.calls.append({"method": method, **kwargs})
        if self.failure is not None:
            raise self.failure
        return _Connector(revision=int(kwargs.get("expected_revision") or 0) + 1)

    async def list(self, **kwargs):
        self.calls.append({"method": "list", **kwargs})
        return [_Connector()]

    async def create(self, **kwargs):
        return await self._record("create", **kwargs)

    async def refresh(self, **kwargs):
        return await self._record("refresh", **kwargs)

    async def accept_descriptor(self, **kwargs):
        return await self._record("accept_descriptor", **kwargs)

    async def set_enabled(self, **kwargs):
        return await self._record("set_enabled", **kwargs)

    async def replace_credential(self, **kwargs):
        return await self._record("replace_credential", **kwargs)

    async def delete(self, **kwargs):
        return await self._record("delete", **kwargs)


def _entrypoint(monkeypatch, service: _Service):
    module = _entrypoint_module()
    monkeypatch.setattr(module, "_remote_a2a_service", lambda *_args: service)
    monkeypatch.setattr(module, "_platform_user_id", lambda *_args, **_kwargs: "user-1")
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    return SimpleNamespace(module=module, instance=instance)


@pytest.mark.asyncio
async def test_create_is_owner_scoped_and_never_returns_the_credential(monkeypatch) -> None:
    service = _Service()
    hub = _entrypoint(monkeypatch, service)
    response = await hub.module.ConnectionHubEntrypoint.remote_a2a_connector_create(
        hub.instance,
        data={
            "label": "Outside agent",
            "card_url": "https://agents.example/a2a/agent-card.json",
            "credential_mode": "Bearer",
            "credential_value": "outbound-secret",
        },
    )
    assert response == {"ok": True, "connector": {"connector_id": "a2a_0123456789abcdef01234567", "revision": 1}}
    assert "outbound-secret" not in repr(response)
    assert service.calls == [
        {
            "method": "create",
            "owner_subject": "user-1",
            "label": "Outside agent",
            "card_url": "https://agents.example/a2a/agent-card.json",
            "credential_mode": "bearer",
            "credential_header": "",
            "credential_value": "outbound-secret",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alias", "method"),
    [
        ("remote_a2a_connector_refresh", "refresh"),
        ("remote_a2a_connector_accept_descriptor", "accept_descriptor"),
        ("remote_a2a_connector_set_enabled", "set_enabled"),
        ("remote_a2a_connector_delete", "delete"),
    ],
)
async def test_mutations_forward_the_revision_precondition(monkeypatch, alias: str, method: str) -> None:
    service = _Service()
    hub = _entrypoint(monkeypatch, service)
    response = await getattr(hub.module.ConnectionHubEntrypoint, alias)(
        hub.instance, data={"connector_id": "a2a_0123456789abcdef01234567", "expected_revision": 4}
    )
    assert response["ok"] is True and response["connector"]["revision"] == 5
    assert service.calls[0]["method"] == method and service.calls[0]["expected_revision"] == 4
    assert service.calls[0]["owner_subject"] == "user-1"


@pytest.mark.asyncio
async def test_a_missing_revision_is_a_fixed_400(monkeypatch) -> None:
    hub = _entrypoint(monkeypatch, _Service())
    response = await hub.module.ConnectionHubEntrypoint.remote_a2a_connector_refresh(
        hub.instance, data={"connector_id": "a2a_0123456789abcdef01234567"}
    )
    assert response["ok"] is False and response["status"] == 400


@pytest.mark.asyncio
async def test_client_and_policy_failures_are_fixed_codes(monkeypatch) -> None:
    from app_foundation.a2a import A2AClientError
    from app_foundation.net import OutboundEndpointDenied
    from connection_hub.remote_a2a import RemoteA2ARecordError

    for failure, code in (
        (A2AClientError("remote_request_failed"), "remote_request_failed"),
        (OutboundEndpointDenied("endpoint_private_network_forbidden"), "endpoint_private_network_forbidden"),
        (RemoteA2ARecordError("card_endpoint_cross_origin"), "card_endpoint_cross_origin"),
    ):
        hub = _entrypoint(monkeypatch, _Service(failure=failure))
        response = await hub.module.ConnectionHubEntrypoint.remote_a2a_connector_create(
            hub.instance, data={"label": "x", "card_url": "https://agents.example/card.json"}
        )
        assert response == {"ok": False, "error": code, "status": 400}
        assert PLANTED not in repr(response)


@pytest.mark.asyncio
async def test_an_unexpected_failure_is_a_fixed_503(monkeypatch) -> None:
    hub = _entrypoint(monkeypatch, _Service(failure=RuntimeError(f"boom {PLANTED}")))
    response = await hub.module.ConnectionHubEntrypoint.remote_a2a_connector_create(
        hub.instance, data={"label": "x", "card_url": "https://agents.example/card.json"}
    )
    assert response["error"] == "remote_a2a_connector_unavailable" and response["status"] == 503
    assert PLANTED not in repr(response)


@pytest.mark.asyncio
async def test_an_unauthenticated_caller_is_refused(monkeypatch) -> None:
    service = _Service()
    hub = _entrypoint(monkeypatch, service)
    monkeypatch.setattr(hub.module, "_platform_user_id", lambda *_args, **_kwargs: "")
    response = await hub.module.ConnectionHubEntrypoint.remote_a2a_connectors_list(hub.instance)
    assert response == {"ok": False, "error": "remote_a2a_requires_authenticated_user"}
    assert service.calls == []


@NEEDS_REDIS
def test_a2a_and_mcp_share_registration_and_hourly_limits(monkeypatch, tmp_path):
    class Registry(_Service):
        def __init__(self):
            super().__init__()
            self.kept = {}

        async def list(self, *, owner_subject):
            return self.kept.get(owner_subject, [])

        async def create(self, *, owner_subject, **said):
            record = await super().create(owner_subject=owner_subject, **said)
            self.kept.setdefault(owner_subject, []).append(record)
            return record

    async def body(held):
        mcp, a2a = Registry(), Registry()
        mcp._transport = SimpleNamespace()
        module = _entrypoint_module()
        hub = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
        hub.redis = held._redis
        monkeypatch.setattr(module, "_storage_root_or_error", lambda *_: tmp_path)
        monkeypatch.setattr(module, "_connections_config", lambda *_: {
            "remote_mcp": {"limits": {"services": 2, "tries_an_hour": 3}}})
        monkeypatch.setattr(module, "_runtime_tenant_project", lambda *_: ("a2a-test", tmp_path.name))
        monkeypatch.setattr(module, "_sign_in_secrets", lambda *_: None)
        monkeypatch.setattr(module, "build_remote_mcp_connector_service", lambda **_: mcp)
        monkeypatch.setattr(module, "RemoteA2AConnectorService", lambda **_: a2a)
        person = "user-1"
        monkeypatch.setattr(module, "_platform_user_id", lambda *_args, **_kwargs: person)
        data = {"label": "Agent", "card_url": "https://agents.example/card.json"}
        mcp_service = module._remote_mcp_service(hub)
        await mcp_service.create(owner_subject=person)
        await module._outside_limits(hub).tried(person)   # a browser MCP try uses this same budget
        assert (await hub.remote_a2a_connector_create(data=data))["ok"]
        full = await hub.remote_a2a_connector_create(data=data)
        assert (full["status"], full["limit"], full["error"]) == (429, 2, "outside_services_reached")
        assert full["message"] == "You have added 2 services, that's the most for one person. Remove one, then add this one."
        assert await mcp_service.count(person) == 2
        with pytest.raises(module.LimitReached, match="outside_services_reached"):
            await mcp_service.create(owner_subject=person)
        assert len(a2a.calls) == len(mcp.calls) == 1
        later = await hub.remote_a2a_connector_refresh(
            data={"connector_id": "a2a_0123456789abcdef01234567", "expected_revision": 1})
        assert (later["status"], later["error"]) == (429, "outside_service_tries_reached")
        assert later["retry_after"] > 0 and later["message"].startswith("Too many tries in this hour.")
        assert len(a2a.calls) == 1
        person = "user-2"
        assert (await hub.remote_a2a_connector_create(data=data))["ok"]
    with_limits(body)
