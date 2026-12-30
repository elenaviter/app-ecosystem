"""The settings template shows accounts and outside servers of a project where the app reads them."""
from __future__ import annotations

from pathlib import Path

import yaml
from hub_services import hub_service

ProjectAccountsConfig = hub_service("project_accounts").ProjectAccountsConfig
ProjectServersConfig = hub_service("project_servers").ProjectServersConfig


def _connections() -> dict:
    template = Path(__file__).resolve().parents[1] / "config/bundles.template.yaml"
    items = yaml.safe_load(template.read_text(encoding="utf-8"))["bundles"]["items"]
    return next(item["config"] for item in items if item["id"] == "connection-hub@1-0")["connections"]


def test_both_are_off_as_the_template_stands():
    connections = _connections()
    assert not ProjectAccountsConfig.read(connections).enabled
    assert not ProjectServersConfig.read(connections).enabled


def test_switched_on_in_the_template_both_are_on():
    connections = _connections()
    for name in ("project_accounts", "project_servers"):
        connections[name]["enabled"] = True
    accounts = ProjectAccountsConfig.read(connections)
    assert accounts.enabled and accounts.rights == {"docs:read"}
    assert ProjectServersConfig.read(connections).enabled
