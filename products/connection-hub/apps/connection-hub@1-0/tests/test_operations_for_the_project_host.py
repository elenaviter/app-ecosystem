"""Four operations belong to the project host. Who that is, the configuration says and not the code."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.infra import bundle_operations
from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

_name, _entrypoint = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
HOST = "projects-of-somebody@1-0"
OPERATIONS = ("project_agent_launch_authorize", "project_agent_launch_pool", "project_agent_launch_approve",
              "project_owner_github_link_state")
ASKED = {"project_ref": "work:project:one", "owner_subject": "ana", "owner_subjects": ["ana"], "machine": "studio",
         "runtime": "codex", "account_fingerprint": "f", "action": "run", "resource": "r", "required_grants": []}


def _hub_class():
    return next(value for value in vars(_entrypoint).values()
                if isinstance(value, type) and hasattr(value, "project_agent_launch_pool"))


def _call(operation: str, *, caller: str | None, monkeypatch, props: dict) -> dict:
    """The operation itself, on an app that has its configuration and nothing else: what goes past the check, fails."""
    monkeypatch.setattr(bundle_operations, "current_peer_caller_bundle_id", lambda: caller)
    service = sys.modules[_entrypoint.agent_launch_pool.__module__]
    monkeypatch.setattr(service, "current_peer_caller_bundle_id", lambda: caller)
    monkeypatch.setattr(_entrypoint, "_runtime_tenant_project", lambda _self: ("t", "p"))
    hub = SimpleNamespace(bundle_props=props, pg_pool=object())
    return asyncio.run(getattr(_hub_class(), operation)(hub, data=dict(ASKED)))


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("caller", ["", None, "problem-board@1-0", "another-app@1-0"])
def test_nobody_but_the_configured_host_is_answered(monkeypatch, operation, caller) -> None:
    props = {"project_membership": {"provider": {"bundle_id": HOST, "operation": "project_membership_resolve"},
                                    "administrative_roles": ["owner"]}}
    answer = _call(operation, caller=caller, monkeypatch=monkeypatch, props=props)
    assert (answer["ok"], answer["status"]) == (False, 403) and answer["error"].endswith("project_host_required")


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("caller", ["", None, "problem-board@1-0"])
def test_without_a_configured_host_nobody_is(monkeypatch, operation, caller) -> None:
    answer = _call(operation, caller=caller, monkeypatch=monkeypatch, props={})
    assert (answer["ok"], answer["status"]) == (False, 403)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_the_configured_host_gets_past_the_check(monkeypatch, operation) -> None:
    props = {"project_membership": {"provider": {"bundle_id": HOST, "operation": "project_membership_resolve"},
                                    "administrative_roles": ["owner"]}}
    try:
        answer = _call(operation, caller=HOST, monkeypatch=monkeypatch, props=props)
    except (AttributeError, RuntimeError):
        return  # it went on to what this bare app doesn't have
    assert not str(answer.get("error")).endswith("project_host_required")
