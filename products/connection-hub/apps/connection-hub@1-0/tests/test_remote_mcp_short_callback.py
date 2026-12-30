"""An outside server's sign-in returns to the deployment's own short address, when one is set."""
import json
from types import SimpleNamespace

import pytest

from no_limits import NoLimits
from test_remote_mcp_entrypoint import _entrypoint_module, _OAuthService

LONG = "https://hub.example.test/api/integrations/bundles/tenant/project/connection-hub@1-0/public/remote_mcp_oauth_callback"
SHORT = "https://hub.example.test/sites/connect/callback"
SITE_ROUTE = "/api/integrations/sites/connect/callback"
OWN_APP = {"client_id": "registered-by-a-person", "client_secret": "kept"}
OLD = {"client_source": "provisioned", "client_id": "registered-by-a-person"}
AGAIN = {"connector_id": "c1", "expected_revision": 1}


@pytest.fixture()
def hub(monkeypatch):
    module = _entrypoint_module()
    oauth = {"callback_path": "/sites/connect/callback"}
    kept, returned_to = {"client_source": "dcr"}, []

    class Connectors:
        async def get(self, **_asked):
            return SimpleNamespace(endpoint="https://notes.example.test/mcp", address_missing=False)

        async def resolve_credential(self, **_asked):
            return SimpleNamespace(value=json.dumps(kept))

    async def naming(_self):
        return SimpleNamespace(of=lambda _connector: "Notes")

    async def named(_self, _owner, payload):
        return payload["label"], None

    async def nothing(*_args, **_kwargs):
        return None

    service = _OAuthService()
    returned_to_keep = returned_to.append   # what an own app is kept with
    for name, value in {
        "_connections_config": lambda _: {"remote_mcp": {"oauth": oauth}},
        "_runtime_tenant_project": lambda _: ("tenant", "project"),
        "_request_origin": lambda _: "https://hub.example.test",
        "_platform_user_id": lambda *_a, **_k: "user-1",
        "_remote_mcp_service": lambda _: Connectors(),
        "_outside_limits": lambda _: NoLimits(),
        "_remote_mcp_oauth_service": lambda _, returned_to="": returned_to_keep(returned_to) or service,
        "_service_naming": naming, "_new_connection_named": named,
        "_keep_new_service_name": nothing, "_require_remote_mcp_starter": nothing,
    }.items():
        monkeypatch.setattr(module, name, value)
    return SimpleNamespace(module=module, oauth=oauth, kept=kept, service=service, calls=service.calls, returned_to=returned_to)


async def begun(hub, **payload):
    answer = await hub.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        SimpleNamespace(), data={"label": "Notes", "endpoint": "https://notes.example.test/mcp", **payload},
        request=SimpleNamespace())
    assert answer["ok"] is True, answer
    return hub.calls[-1]["callback_url"]


async def returned(hub, path):
    await hub.module.ConnectionHubEntrypoint.remote_mcp_oauth_callback(
        SimpleNamespace(), state="s" * 43, code="code", request=SimpleNamespace(url=SimpleNamespace(path=path)))
    return hub.calls[-1]["callback_url"]


@pytest.mark.asyncio
async def test_a_sign_in_names_the_short_address_and_comes_back_to_it(hub):
    assert await begun(hub) == SHORT
    assert await returned(hub, SITE_ROUTE) == SHORT


@pytest.mark.asyncio
async def test_without_the_setting_everything_is_as_before(hub):
    hub.oauth.clear()
    assert await begun(hub) == LONG
    assert await returned(hub, LONG.removeprefix("https://hub.example.test")) == LONG


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/integrations/sites/elsewhere/callback", "/api/integrations/sites/connect/callback/more", ""])
async def test_a_return_by_another_path_is_not_taken_for_the_short_one(hub, path):
    assert await returned(hub, path) == LONG


@pytest.mark.asyncio
async def test_a_sign_in_begun_before_the_setting_still_ends(hub):
    assert await returned(hub, LONG.removeprefix("https://hub.example.test")) == LONG


@pytest.mark.asyncio
@pytest.mark.parametrize("kept, payload, expected", [
    # a new app: the address of today
    ({}, {"oauth_client": OWN_APP}, SHORT),
    ({}, {"oauth_client_mode": "provisioned", "oauth_client": OWN_APP}, SHORT),
    # one from before the short address knows the full one, also when its secret is typed in again
    (OLD, AGAIN, LONG),
    (OLD, {**AGAIN, "oauth_client_mode": "provisioned"}, LONG),
    (OLD, {**AGAIN, "oauth_client": OWN_APP}, LONG),
    # one that was made with the short one keeps it
    ({**OLD, "callback_url": SHORT}, AGAIN, SHORT),
    ({**OLD, "callback_url": "https://hub.example.test/earlier/callback"}, AGAIN, "https://hub.example.test/earlier/callback"),
    # another app typed in there too: every page shows this account's one address for it
    (OLD, {**AGAIN, "oauth_client": {**OWN_APP, "client_id": "another"}}, LONG),
    ({"client_source": "dcr"}, {**AGAIN, "oauth_client": OWN_APP}, SHORT),
    (OLD, {**AGAIN, "oauth_client_mode": "automatic"}, SHORT),
    # nobody's app: nobody wrote an address down
    ({"client_source": "dcr"}, AGAIN, SHORT),
    ({"client_source": "cimd"}, AGAIN, SHORT),
    # what a request says of it counts for nothing
    (OLD, {**AGAIN, "return_address": SHORT}, LONG),
    ({}, {"oauth_client": OWN_APP, "return_address": LONG}, SHORT),
])
async def test_an_app_a_person_registered_keeps_the_address_it_knows(hub, kept, payload, expected):
    hub.kept.clear()
    hub.kept.update(kept)
    assert await begun(hub, **payload) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("known, expected", [("", LONG), (SHORT, SHORT)])
@pytest.mark.parametrize("again", [{}, AGAIN])
async def test_a_lent_app_comes_back_to_its_owners_address(hub, monkeypatch, known, expected, again):
    async def lent(_entrypoint, _owner, _endpoint, payload):
        return {**payload, "oauth_client": OWN_APP, "oauth_client_mode": "provisioned", "return_address": known}
    monkeypatch.setattr(hub.module, "_with_lent_app", lent)
    assert await begun(hub, app_of_project="library", **again) == expected


@pytest.mark.asyncio
async def test_without_a_short_address_every_app_has_the_full_one(hub):
    hub.oauth.clear()
    hub.kept.update(OLD, callback_url=SHORT)
    assert await begun(hub, oauth_client=OWN_APP) == LONG
    assert await begun(hub, **AGAIN) == LONG


@pytest.mark.asyncio
@pytest.mark.parametrize("path, kept_with", [(SITE_ROUTE, SHORT), (LONG.removeprefix("https://hub.example.test"), "")])
async def test_the_address_a_sign_in_came_back_to_is_what_its_app_is_kept_with(hub, path, kept_with):
    await returned(hub, path)
    assert hub.returned_to == [kept_with]


@pytest.mark.asyncio
async def test_the_description_names_the_address_a_sign_in_uses(hub):
    answer = await hub.module.ConnectionHubEntrypoint.remote_mcp_oauth_client_metadata(SimpleNamespace(), request=None)
    assert json.loads(answer.body)["redirect_uris"] == [await begun(hub)]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["//elsewhere.example/x", "https://elsewhere.example/x", "sites/connect", "/a/../b", "/a?b=c", "/a\n"])
async def test_a_setting_that_is_no_plain_path_begins_no_sign_in(hub, path):
    hub.oauth["callback_path"] = path
    answer = await hub.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
        SimpleNamespace(), data={"label": "Notes", "endpoint": "https://notes.example.test/mcp"}, request=SimpleNamespace())
    if path.strip() == "/a":
        assert hub.calls[-1]["callback_url"] == "https://hub.example.test/a"
    else:
        assert answer["ok"] is False and answer["error"] == "oauth_callback_url_invalid" and not hub.calls


async def refused(hub, monkeypatch, reason, **payload):
    async def refuses(**_asked):
        raise hub.module.RemoteMCPOAuthFlowError(reason)

    with monkeypatch.context() as patch:
        patch.setattr(hub.module._remote_mcp_oauth_service(None), "start", refuses)
        return await hub.module.ConnectionHubEntrypoint.remote_mcp_connector_start_oauth(
            SimpleNamespace(), data={"label": "Notes", "endpoint": "https://notes.example.test/mcp", **payload}, request=SimpleNamespace())


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, told", [
    ("oauth_dynamic_client_registration_unavailable", True), ("oauth_provisioned_client_required", True),
    ("oauth_dynamic_client_registration_failed", False), ("oauth_discovery_failed", False)])
@pytest.mark.parametrize("again", [{}, {"connector_id": "one", "expected_revision": 1}])
@pytest.mark.parametrize("short", [True, False])
async def test_a_server_that_wants_an_own_app_is_told_with_the_address_that_app_needs(hub, monkeypatch, reason, told, again, short):
    short or hub.oauth.clear()
    hub.oauth["public_base_url"] = "https://hub.example.test/"
    monkeypatch.setattr(hub.module, "_request_origin", lambda _: "https://elsewhere.example.test")
    answer = await refused(hub, monkeypatch, reason, **again)
    # a page that shows it should have this whole answer in its own test, letter for letter
    address = SHORT if short else LONG
    assert answer == {"ok": False, "error": reason, "status": 400, **({"details": {"oauth_callback_url": address}} if told else {})}
    # and there the browser comes back when the person signs in with the app they made
    monkeypatch.setattr(hub.module, "_request_origin", lambda _: "https://hub.example.test")
    assert await begun(hub, oauth_client_mode="provisioned", oauth_client=OWN_APP) == address


@pytest.mark.asyncio
@pytest.mark.parametrize("kept, address", [(OLD, LONG), ({**OLD, "callback_url": SHORT}, SHORT), ({"client_source": "dcr"}, SHORT)])
async def test_the_refusal_names_the_address_the_next_press_uses(hub, monkeypatch, kept, address):
    hub.oauth["public_base_url"] = "https://hub.example.test"
    hub.kept.clear()
    hub.kept.update(kept)
    answer = await refused(hub, monkeypatch, "oauth_dynamic_client_registration_unavailable", **AGAIN, oauth_client_mode="automatic")
    assert answer["details"] == {"oauth_callback_url": address}
    assert await begun(hub, **AGAIN, oauth_client={**OWN_APP, "client_id": "another"}) == address


@pytest.mark.asyncio
async def test_a_page_is_given_the_address_and_an_account_the_one_its_app_knows(hub):
    module = hub.module
    assert await module._new_app_return(None, None) == {"oauth_callback_url": SHORT}
    said = lambda about: module._known_app_return(None, None, about)
    assert said({"own_app": True, "return_address": ""}) == {"own_app": True, "oauth_callback_url": LONG}
    assert said({"own_app": True, "return_address": SHORT}) == {"own_app": True, "oauth_callback_url": SHORT}
    assert said({}) == {} and said({"app_ended": True}) == {"app_ended": True}   # nobody can say it: none is told
    hub.oauth.clear()
    assert await module._new_app_return(None, None) == {"oauth_callback_url": LONG}
    assert said({"own_app": True, "return_address": SHORT}) == {"own_app": True, "oauth_callback_url": LONG}


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [None, "", "  "])
async def test_without_a_public_address_in_the_settings_the_refusal_names_none(hub, monkeypatch, setting):
    hub.oauth["public_base_url"] = setting
    reason = "oauth_dynamic_client_registration_unavailable"
    assert await refused(hub, monkeypatch, reason) == {"ok": False, "error": reason, "status": 400}


@pytest.mark.asyncio
async def test_an_address_that_can_not_be_made_leaves_the_first_refusal_as_it_is(hub, monkeypatch):
    hub.oauth["public_base_url"] = "https://hub.example.test"
    reason = "oauth_provisioned_client_required"

    def fails(*_args):
        raise hub.module.RemoteMCPOAuthFlowError("oauth_callback_url_invalid")

    real, calls = hub.module._remote_mcp_oauth_callback_url, []

    def once(*args):   # the sign-in itself asks first
        calls.append(1)
        return real(*args) if len(calls) == 1 else fails()

    hub.oauth.pop("callback_path")
    monkeypatch.setattr(hub.module, "_remote_mcp_oauth_callback_url", once)
    assert await refused(hub, monkeypatch, reason) == {"ok": False, "error": reason, "status": 400}
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("short", [True, False])
async def test_the_return_may_have_another_host_name_than_the_hub_itself(hub, monkeypatch, short):
    """People sign in at app.example.test, while the Hub's own name, which agents know, stays example.test."""
    app, own = "https://app.example.test", "https://example.test"
    hub.oauth["public_base_url"] = app
    short or hub.oauth.pop("callback_path")
    settings = {"connections": {"oauth": {"public_base_url": own}, "remote_mcp": {"oauth": hub.oauth}}}
    monkeypatch.setattr(hub.module, "_connections_config", lambda _: settings["connections"])
    path = SHORT if short else LONG
    address = app + path.removeprefix("https://hub.example.test")
    monkeypatch.setattr(hub.service, "client_metadata", lambda callback_url: {"redirect_uris": [callback_url]}, raising=False)
    for came_in_by in (own, app):
        monkeypatch.setattr(hub.module, "_request_origin", lambda _, origin=came_in_by: origin)
        assert await begun(hub) == address
        assert await returned(hub, SITE_ROUTE if short else address.removeprefix(app)) == address
        assert await hub.module._new_app_return(None, None) == {"oauth_callback_url": address}
        described = json.loads((await hub.module.ConnectionHubEntrypoint.remote_mcp_oauth_client_metadata(SimpleNamespace())).body)
        assert described["redirect_uris"] == [address] and described["client_id"].startswith(app + "/api/integrations/bundles/")
    assert [one for one in hub.returned_to if one] == ([address] * 2 if short else [])
    assert hub.module.public_base_url_from_hub_props(settings) == own
