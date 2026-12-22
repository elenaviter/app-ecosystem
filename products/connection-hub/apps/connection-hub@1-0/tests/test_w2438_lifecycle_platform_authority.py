"""W2438: a signed-in platform person is a lifecycle actor whatever id the platform gives its own authority.

dev-main and aipb.io name it `kdcube.platform` (`auth.connection_hub.authority_id`, the platform's default). The check
accepted only "platform", so the launch-consent pane answered every signed-in person "Sign in to KDCube or reload".
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path


def _module():
    return load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")[1]


def _entry(module, *, user_type="registered", user_id="actual-human", username="human", authority=None):
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.comm_context = SimpleNamespace(user=SimpleNamespace(user_type=user_type, user_id=user_id,
        username=username, identity_authority=authority or {}))
    return instance


@pytest.mark.parametrize("authority", [{}, {"authority_id": "platform"}, {"authority_id": "kdcube.platform"}])
def test_the_platform_authority_by_any_of_its_ids_is_a_person(authority):
    module = _module()
    assert module._protected_lifecycle_actor(_entry(module, authority=authority)) == "actual-human"


def test_a_registry_authority_marked_platform_is_a_person(monkeypatch):
    module = _module()
    monkeypatch.setattr(module, "_authority_registry_config",
                        lambda entrypoint: {"authorities": {"own.signin": {"platform": True}, "other": {}}})
    assert module._protected_lifecycle_actor(_entry(module, authority={"authority_id": "own.signin"})) == "actual-human"
    assert module._protected_lifecycle_actor(_entry(module, authority={"authority_id": "other"})) == ""


@pytest.mark.parametrize("changes", [
    {"authority": {"authority_id": "delegated_client", "grantor_user_id": "owner-0"}},
    {"authority": {"authority_id": "kdcube.platform", "delegated_card_binding": {"access_id": "agent"}}},
    {"authority": {"authority_id": "kdcube.platform"}, "username": "integration:dcr-x:actual-human"},
    {"authority": {"authority_id": "kdcube.platform"}, "user_type": "anonymous"},
])
def test_everything_else_stays_refused(changes):
    module = _module()
    assert module._protected_lifecycle_actor(_entry(module, **changes)) == ""


@pytest.mark.asyncio
async def test_a_kdcube_platform_session_reads_launch_consent(monkeypatch):
    module = _module()
    consent = AsyncMock(return_value={"ok": True, "consent": None, "eligible": True, "machines": []})
    monkeypatch.setattr(module, "agent_launch_consent", consent)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda entrypoint: ("demo-tenant", "demo-project"))
    instance = _entry(module, authority={"authority_id": "kdcube.platform"})
    result = await module.ConnectionHubEntrypoint.project_agent_launch_consent(
        instance, data={"project_ref": "work:project:x", "action": "read"})
    assert result["ok"] is True
    assert consent.await_args.kwargs["owner"] == "actual-human"
