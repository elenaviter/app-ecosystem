# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What a person presses in the browser takes no call from another application's server."""

import asyncio
import inspect
import json
from types import SimpleNamespace

import pytest
from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import bind_peer_caller_bundle_id
from kdcube_ai_app.infra.plugin.bundle_loader import API_METHOD_ATTR

from hub_services import hub_service
from test_project_servers_entrypoint import module

press = hub_service("person_press")
HOST, OTHER = "project-host@1-0", "another-app@1-0"
SPECS = {}
for _name, _handler in inspect.getmembers(module.ConnectionHubEntrypoint, inspect.isfunction):
    if spec := getattr(_handler, API_METHOD_ATTR, None):
        SPECS[(spec.route, spec.alias)] = (spec, _handler)
PRESSED = sorted(alias for (route, alias), (spec, _) in SPECS.items() if route == "operations" and (spec.csrf or alias in press.OWN_EYES))
NOBODY = [one for one in PRESSED if one not in press.PROJECT_HOST | press.ANY_APPLICATION]
APP = SimpleNamespace(bundle_props={"connections": {}})


def call(alias, caller, monkeypatch, host=HOST):
    """The operation as the platform calls it, with its own work replaced by a mark that it began."""
    monkeypatch.setattr(module, "_project_host_bundle_id", lambda _app: host)
    pressed = SPECS[("operations", alias)][1]
    handler, seen = pressed.__wrapped__, pressed.__closure__
    own = []

    async def begins(*_args, **_kwargs):
        own.append(alias)
        return {"ok": True}

    monkeypatch.setattr(next(one for one in seen if one.cell_contents is handler), "cell_contents", begins)
    try:
        with bind_peer_caller_bundle_id(caller):
            said = asyncio.run(pressed(APP, data={}))
    finally:
        monkeypatch.undo()
    return said, own


def test_the_lists_name_only_operations_that_exist_and_are_pressed():
    assert len(PRESSED) > 80
    assert (press.PROJECT_HOST | press.ANY_APPLICATION) <= set(PRESSED)
    assert not press.PROJECT_HOST & press.ANY_APPLICATION


def test_what_waits_for_a_person_is_shown_to_their_browser_only():
    """These read, so no token asks for the check: they are named, and each name is one that exists without a token."""
    assert press.OWN_EYES == {alias for (route, alias), (spec, _) in SPECS.items()
                              if route == "operations" and alias.startswith("waiting_call") and not spec.csrf}
    assert press.OWN_EYES <= set(NOBODY)


@pytest.mark.parametrize("alias", NOBODY)
def test_no_application_presses_not_even_the_one_that_owns_the_projects(alias, monkeypatch):
    for caller in (OTHER, HOST):
        said, began = call(alias, caller, monkeypatch)
        assert (said, began) == ({"ok": False, "error": "person_press_required", "status": 403}, [])


@pytest.mark.parametrize("alias", sorted(press.PROJECT_HOST))
def test_the_application_that_owns_the_projects_goes_on_and_no_other(alias, monkeypatch):
    assert call(alias, HOST, monkeypatch) == ({"ok": True}, [alias])
    assert call(alias, OTHER, monkeypatch)[1] == []
    assert call(alias, HOST, monkeypatch, host="")[1] == [], "no application is named: none may"


@pytest.mark.parametrize("alias", [one for one in PRESSED if one not in press.ANY_APPLICATION])
def test_the_browser_is_not_touched(alias, monkeypatch):
    assert call(alias, "", monkeypatch) == ({"ok": True}, [alias])


@pytest.mark.parametrize("alias", sorted(press.ANY_APPLICATION))
def test_what_is_made_for_applications_stays_open_to_them(alias):
    assert SPECS[("operations", alias)][1].__code__.co_name != "pressed"


def test_every_other_operation_is_as_declared():
    """Reads, public ways and signed calls between applications have checks of their own; none is wrapped."""
    for (route, alias), (spec, handler) in SPECS.items():
        wrapped = getattr(handler, "__wrapped__", None) is not None and handler.__code__.co_name == "pressed"
        assert wrapped == (alias in PRESSED and route == "operations" and alias not in press.ANY_APPLICATION), alias


def test_a_token_alone_brings_the_check_also_where_the_route_is_left_out():
    seen = []
    api = press.guarded(lambda **declared: lambda handler: handler, project_host=lambda _app: HOST)

    @api(method="POST", alias="something_new", csrf=True)
    async def something_new(_app, **_kwargs):
        seen.append("began")

    with bind_peer_caller_bundle_id(OTHER):
        assert asyncio.run(something_new(APP))["error"] == press.REFUSED
    assert seen == []


@pytest.mark.parametrize("path, answers", [("authorize/consent", "oauth_authorize_consent"), ("authorize/consent/decision", "oauth_authorize_consent_decision")])
def test_a_new_access_is_approved_from_the_browser_only(path, answers, monkeypatch):
    began = []

    async def ready(*_args):
        return {"enabled": True}

    async def answer(_request):
        began.append(path)
        return "answered"

    monkeypatch.setattr(module, "_bind_delegated_client_request_config", ready)
    monkeypatch.setattr(module, answers, answer)
    post = module.ConnectionHubEntrypoint.oauth_post
    for caller in (OTHER, HOST):
        with bind_peer_caller_bundle_id(caller):
            said = asyncio.run(post(APP, request=None, path_tail=path))
        assert (said.status_code, json.loads(said.body), began) == (403, {"error": press.REFUSED}, [])
    assert asyncio.run(post(APP, request=None, path_tail=path)) == "answered" and began == [path]


def test_an_applications_own_oauth_calls_go_on(monkeypatch):
    async def ready(*_args):
        return {"enabled": True}

    async def token(_request):
        return "answered"

    monkeypatch.setattr(module, "_bind_delegated_client_request_config", ready)
    monkeypatch.setattr(module, "oauth_token", token)
    with bind_peer_caller_bundle_id(OTHER):
        assert asyncio.run(module.ConnectionHubEntrypoint.oauth_post(APP, request=None, path_tail="token")) == "answered"
