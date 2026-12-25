"""How the app puts the loan of an outside MCP server together, and that removing a server ends its loans first."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

_name, module = load_dynamic_module_for_path(Path(__file__).resolve().parents[1] / "entrypoint.py")
LIBRARY = "work:project:library"
ON = {"project_servers": {"enabled": True, "projects": [LIBRARY], "own_hosts": ["hub.example"]},
      "project_accounts": {"enabled": True, "projects": [LIBRARY]},
      "remote_mcp": {"outbound": {"allow_http": True, "allowed_hosts": ["inner.example"]}}}


@pytest.fixture
def app(monkeypatch, tmp_path):
    entrypoint = SimpleNamespace(pg_pool=object(), redis=object(), connections=ON, bundle_storage_root=lambda: tmp_path)
    monkeypatch.setattr(module, "_connections_config", lambda one: one.connections)
    monkeypatch.setattr(module, "_runtime_tenant_project", lambda _: ("tenant", "project"))
    return entrypoint


def test_the_example_settings_stand_where_they_are_read():
    template = yaml.safe_load((Path(module.__file__).parent / "config/bundles.template.yaml").read_text())
    config = next(item for item in template["bundles"]["items"] if "connections" in item.get("config", {}))["config"]
    assert "project_servers" not in config
    config["connections"]["project_servers"].update(ON["project_servers"])
    config["connections"]["project_accounts"].update(ON["project_accounts"])
    settings = module._project_servers_config(SimpleNamespace(bundle_props=config))
    assert settings.enabled and settings.counts_for(LIBRARY)


def test_it_is_put_together_only_when_every_setting_is_there(app):
    assert module._project_servers_for_people(app) is not None
    assert module._project_server_tools(app)._door._counts_for(LIBRARY)
    for missing in ("enabled", "own_hosts"):
        app.connections = {**ON, "project_servers": {**ON["project_servers"], missing: None}}
        assert module._project_server_tools(app) is None
    app.connections = {**ON, "project_accounts": {}}
    assert not module._project_server_tools(app)._door._counts_for(LIBRARY)


def test_a_lent_server_is_never_reached_by_what_is_allowed_for_ones_own(app):
    async def refused(service, address):
        with pytest.raises(Exception) as failure:
            await service._endpoint_policy.validate(address)
        return failure.value
    lent = module._lent_servers(app)
    asyncio.run(refused(lent, "http://inner.example/mcp"))
    asyncio.run(refused(lent, "https://127.0.0.1/mcp"))


def test_a_server_is_removed_only_after_its_loans_ended(app, monkeypatch):
    order, broken = [], []

    class Loans:
        async def end_server(self, **what):
            if broken:
                raise ConnectionError("db.example")
            order.append(("loans", what))

    class Servers:
        async def delete(self, **what):
            order.append(("server", what["connector_id"]))
            return SimpleNamespace(to_public_dict=lambda: {})
    monkeypatch.setattr(module, "_platform_user_id", lambda *_a, **_k: "ana")
    monkeypatch.setattr(module, "_project_server_loans", lambda _: Loans())
    monkeypatch.setattr(module, "_remote_mcp_service", lambda _: Servers())
    app.connections = {}   # also while lending is switched off

    def remove():
        return asyncio.run(module.ConnectionHubEntrypoint.remote_mcp_connector_delete(
            app, data={"connector_id": "mcp_1", "expected_revision": 1}))
    assert remove()["removed"] is True
    assert order == [("loans", {"lender_subject": "ana", "connector_id": "mcp_1", "ended_by": "ana"}), ("server", "mcp_1")]
    broken.append(True)
    assert remove() == {"ok": False, "error": "project_use_not_ended", "status": 503, "retryable": True}
    assert len(order) == 2


def test_the_persons_own_list_says_which_server_refused_the_sign_in(app, monkeypatch):
    def server(name, sign_in):
        return SimpleNamespace(connector_id=name, endpoint=f"https://{name}.example/mcp", credential_mode="oauth",
                               credential_ref=sign_in, to_public_dict=lambda: {"connector_id": name})
    servers = [server("refused", "now"), server("fine", "now"), server("signed-in-anew", "new"), server("not-lent", "now")]
    loans = [{"connector_id": one.connector_id, "incarnation": module.incarnation_of(one), "sign_in_refused_at": at}
             for one, at in ((servers[0], None), (servers[0], "since"), (servers[1], None), (server("signed-in-anew", "old"), "since"))]
    asked = []

    class Loans:
        async def open_of_lender(self, owner):
            asked.append(owner)
            if loans is None:
                raise ConnectionError("db.example")
            return loans

    class Servers:
        async def list(self, *, owner_subject):
            return servers
    monkeypatch.setattr(module, "_platform_user_id", lambda *_a, **_k: "ana")
    monkeypatch.setattr(module, "_project_server_loans", lambda _: Loans())
    monkeypatch.setattr(module, "_remote_mcp_service", lambda _: Servers())

    def refused():
        answer = asyncio.run(module.ConnectionHubEntrypoint.remote_mcp_connectors_list(app))
        assert answer["ok"] and len(answer["items"]) == 4
        return [one["connector_id"] for one in answer["items"] if one["sign_in_refused"]]
    assert refused() == ["refused"] and asked == ["ana"]
    loans = None
    assert refused() == [], "the list comes all the same"
    app.connections = {}
    assert refused() == [] and len(asked) == 2, "nothing is read while lending is off"
