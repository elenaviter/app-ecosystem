"""An administrator's open and Save of a shared descriptor Control ask its application to publish first.

At the app boundary: ``control_card_get`` and ``delegated_access_update`` with
an application holder call the platform's publisher (the SDK port) for the
agent named by the stored Control, before reading or saving. A Save whose
publication changed the Control is refused so the administrator reviews it;
the read reports what the application answered with the revision and time of
the Control shown. Requests about any other Card never call the publisher.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from connection_hub.delegated_credentials.application_resources import ApplicationResource
from kdcube_ai_app.apps.chat.sdk.infra.descriptor_control_publisher import bind_descriptor_control_publisher
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

BUNDLE_ROOT = Path(__file__).resolve().parents[1]
HOLDER = "application-authority:" + "a" * 64
TARGET = ApplicationResource(tenant="tenant-a", project="project-a", application="app@1-0", agent="worker")


def _module():
    _name, module = load_dynamic_module_for_path(BUNDLE_ROOT / "entrypoint.py")
    return module


class _Service:
    def __init__(self, target=TARGET):
        self.target, self.calls = target, []

    async def descriptor_control_target(self, user, *, control_id, holder_subject):
        self.calls.append(("target", control_id, holder_subject))
        return self.target if holder_subject == HOLDER else None

    async def control_card_get(self, user, *, control_id, holder_subject):
        self.calls.append(("get", control_id, holder_subject))
        card = {"access_id": control_id}
        return {"ok": True, "card": card, "control_card": card, "access": {"card_revision": 7}}

    async def descriptor_control_revision_time(self, *, control_id, holder_subject):
        return "2026-11-28T20:00:00Z"

    async def update_access(self, user, **kwargs):
        self.calls.append(("update", kwargs["access_id"], kwargs["holder_subject"]))
        return {"ok": True}


def _instance(module, monkeypatch, service):
    async def service_for(_self, _request):
        return service

    monkeypatch.setattr(module, "_automation_access_service", service_for)
    monkeypatch.setattr(module, "_platform_user_payload",
                        lambda *a, **kw: {"user_id": "admin", "roles": ["kdcube:role:super-admin"]})
    monkeypatch.setattr(module, "_DESCRIPTOR_PUBLICATION", module.DescriptorControlPublication())
    instance = module.ConnectionHubEntrypoint.__new__(module.ConnectionHubEntrypoint)
    instance.runtime_identity = lambda: {"tenant": "tenant-a", "project": "project-a"}
    return instance


def _publisher(*answers):
    calls = []

    async def publish(application, agent):
        calls.append((application, agent))
        return answers[len(calls) - 1]

    return publish, calls


def test_opening_the_control_publishes_first_and_reports_the_revision_shown(monkeypatch):
    module = _module()
    service = _Service()
    instance = _instance(module, monkeypatch, service)
    publish, calls = _publisher("published")

    async def run():
        with bind_descriptor_control_publisher(publish):
            return await module.ConnectionHubEntrypoint.control_card_get(
                instance, data={"control_id": "aut_control", "holder_subject": HOLDER})

    result = asyncio.run(run())
    assert calls == [("app@1-0", "worker")]
    assert [call[0] for call in service.calls] == ["target", "get"], "published before the read"
    view = {"state": "published", "current": True, "control_changed": True, "published_revision": 7,
            "published_at": "2026-11-28T20:00:00Z"}
    assert result["descriptor_publication"] == view and result["card"]["descriptor_publication"] == view


@pytest.mark.parametrize("answer", ["busy", "unavailable"])
def test_a_busy_or_unready_application_shows_the_published_control(monkeypatch, answer):
    module = _module()
    instance = _instance(module, monkeypatch, _Service())
    publish, _calls = _publisher(answer)

    async def run():
        with bind_descriptor_control_publisher(publish):
            return await module.ConnectionHubEntrypoint.control_card_get(
                instance, data={"control_id": "aut_control", "holder_subject": HOLDER})

    result = asyncio.run(run())
    assert result["ok"] is True
    assert result["descriptor_publication"]["state"] == answer
    assert result["descriptor_publication"]["current"] is False
    assert result["descriptor_publication"]["published_revision"] == 7


def test_an_unbound_port_reads_the_stored_control(monkeypatch):
    module = _module()
    instance = _instance(module, monkeypatch, _Service())
    result = asyncio.run(module.ConnectionHubEntrypoint.control_card_get(
        instance, data={"control_id": "aut_control", "holder_subject": HOLDER}))
    assert result["ok"] is True and result["descriptor_publication"]["state"] == "not_bound"


def test_a_save_after_the_descriptor_changed_is_refused_and_writes_nothing(monkeypatch):
    module = _module()
    service = _Service()
    instance = _instance(module, monkeypatch, service)
    publish, calls = _publisher("published")

    async def run():
        with bind_descriptor_control_publisher(publish):
            return await module.ConnectionHubEntrypoint.delegated_access_update(
                instance, data={"access_id": "aut_control", "holder_subject": HOLDER, "label": "x",
                                "expected_card_revision": 6})

    result = asyncio.run(run())
    assert calls == [("app@1-0", "worker")]
    assert result["ok"] is False and result["error"] == "descriptor_control_changed" and result["status"] == 409
    assert result["message"] == "The agent's descriptor changed; review the new Control."
    assert "update" not in [call[0] for call in service.calls]


def test_a_save_always_asks_and_saves_when_the_descriptor_is_current(monkeypatch):
    module = _module()
    service = _Service()
    instance = _instance(module, monkeypatch, service)
    publish, calls = _publisher("unchanged", "unchanged")

    async def run():
        with bind_descriptor_control_publisher(publish):
            await module.ConnectionHubEntrypoint.control_card_get(
                instance, data={"control_id": "aut_control", "holder_subject": HOLDER})
            return await module.ConnectionHubEntrypoint.delegated_access_update(
                instance, data={"access_id": "aut_control", "holder_subject": HOLDER, "label": "x"})

    result = asyncio.run(run())
    assert len(calls) == 2, "the open is debounced, a Save is not"
    assert result["ok"] is True and ("update", "aut_control", HOLDER) in service.calls


def test_other_cards_and_other_scopes_never_call_the_publisher(monkeypatch):
    module = _module()
    publish, calls = _publisher("published")

    service = _Service()
    instance = _instance(module, monkeypatch, service)

    async def run_own():
        with bind_descriptor_control_publisher(publish):
            return await module.ConnectionHubEntrypoint.control_card_get(instance, data={"control_id": "aut_mine"})

    own = asyncio.run(run_own())
    assert own["ok"] is True and "descriptor_publication" not in own

    other = _Service(target=ApplicationResource(tenant="tenant-b", project="project-a", application="app@1-0",
                                                agent="worker"))
    instance = _instance(module, monkeypatch, other)

    async def run_other():
        with bind_descriptor_control_publisher(publish):
            return await module.ConnectionHubEntrypoint.control_card_get(
                instance, data={"control_id": "aut_control", "holder_subject": HOLDER})

    foreign = asyncio.run(run_other())
    assert foreign["descriptor_publication"]["state"] == "unavailable"
    assert calls == []


NEEDS = {"ok": False, "error": "agent_descriptor_control_needs_publication", "retryable": True, "status": 409}


class _OwnerService(_Service):
    """The owner's own Agent Card, whose shared Control only a publication can make current."""

    def __init__(self, *answers, before=None, after=None):
        super().__init__()
        self.answers, self.controls = list(answers), [before, after]

    async def owner_descriptor_control(self, user, *, access_id):
        self.calls.append(("owner", access_id))
        control = self.controls.pop(0) if len(self.controls) > 1 else self.controls[0]
        return (self.target, control)

    async def active_catalog_version(self):
        return "catalog-2"

    async def update_access(self, user, **kwargs):
        self.calls.append(("update", kwargs["access_id"], kwargs["holder_subject"]))
        return self.answers.pop(0)


def _control(*operations):
    return SimpleNamespace(
        resource_grants={"https://hub/mcp": ("named_services:use",)}, resource_operations={},
        named_service_operations=SimpleNamespace(operations={"https://hub/mcp": {"slack": operations}}))


def _owner_save(module, instance, publish):
    async def run():
        with bind_descriptor_control_publisher(publish):
            return await module.ConnectionHubEntrypoint.delegated_access_update(
                instance, data={"access_id": "aut_agent", "label": "x", "expected_card_revision": 3})

    return asyncio.run(run())


def test_an_owner_save_that_needs_publication_publishes_first_and_saves_again(monkeypatch):
    module = _module()
    service = _OwnerService(NEEDS, {"ok": True})
    instance = _instance(module, monkeypatch, service)
    publish, calls = _publisher("published")

    result = _owner_save(module, instance, publish)

    assert result == {"ok": True}
    assert calls == [("app@1-0", "worker")]
    assert [call[0] for call in service.calls].count("update") == 2


def test_a_publication_that_narrowed_the_control_names_what_it_removed(monkeypatch):
    module = _module()
    refused = {"ok": False, "error": "agent_capability_selection_outside_control", "status": 409}
    service = _OwnerService(NEEDS, refused, before=_control("object.list", "object.action.post_message"),
                            after=_control("object.list"))
    instance = _instance(module, monkeypatch, service)
    publish, _calls = _publisher("published")

    result = _owner_save(module, instance, publish)

    assert result["error"] == "descriptor_control_changed" and result["retryable"] is False
    assert result["removed"] == [{"resource": "https://hub/mcp", "dimension": "named_service_operations",
                                  "value": "slack/object.action.post_message"}]


def test_an_application_that_cannot_publish_leaves_the_retryable_refusal(monkeypatch):
    module = _module()
    service = _OwnerService(NEEDS)
    instance = _instance(module, monkeypatch, service)
    publish, calls = _publisher("busy")

    result = _owner_save(module, instance, publish)

    assert result == NEEDS and calls == [("app@1-0", "worker")]
    assert [call[0] for call in service.calls].count("update") == 1
