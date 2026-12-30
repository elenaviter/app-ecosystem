"""A sign-in at a configured provider, such as Google, returns to the deployment's own short address, when one is set."""
from types import SimpleNamespace

import pytest

from test_remote_mcp_entrypoint import _entrypoint_module

HOST = "https://hub.example.test"
LONG_PATH = "/api/integrations/bundles/tenant/project/connection-hub@1-0/public/delegated_to_kdcube_oauth_callback"
SHORT_PATH = "/sites/connect/account"
SITE_ROUTE = "/api/integrations/sites/connect/account"


@pytest.fixture()
def hub(monkeypatch):
    module = _entrypoint_module()
    oauth, told = {"public_base_url": HOST, "callback_path": SHORT_PATH}, []

    class Operations:
        async def start_oauth(self, _payload, *, callback_url, **_asked):
            told.append(callback_url)
            return {"ok": True}

        async def complete_oauth(self, *, callback_url, **_asked):
            told.append(callback_url)
            return {"account": {"display_name": "Rosa"}, "provider_id": "google"}

    async def secret(*_args, **_kwargs):
        return "kept"

    async def state(*_args, **_kwargs):
        return {"user_id": "user-1", "provider_id": "google"}

    for name, value in {
        "_runtime_tenant_project": lambda _: ("tenant", "project"),
        "_request_origin": lambda _: "https://another.example.test",
        "_platform_user_id": lambda *_a, **_k: "user-1",
        "_returning_person": lambda *_a: "user-1",
        "_delegated_to_kdcube_operations": lambda *_a: Operations(),
        "_delegated_to_kdcube_oauth_state_store": lambda _: object(),
        "_delegated_to_kdcube_refresh_lock": lambda _: None,
        "_account_connect_state_secret": secret, "_consumed_account_connect_state": state,
    }.items():
        monkeypatch.setattr(module, name, value)
    # the Hub's own name is another one: a return address never takes it
    connections = {"oauth": {"public_base_url": "https://example.test"}, "delegated_to_kdcube": {"oauth": oauth}}
    app = SimpleNamespace(bundle_prop=lambda key, default=None: connections if key == "connections" else default)
    return SimpleNamespace(entry=module.ConnectionHubEntrypoint, app=app, oauth=oauth, told=told)


async def begun(hub):
    answer = await hub.entry.delegated_to_kdcube_start_oauth(hub.app, data={"provider_id": "google"}, request=SimpleNamespace())
    return hub.told[-1] if answer.get("ok") else answer


async def returned(hub, path):
    page = await hub.entry.delegated_to_kdcube_oauth_callback(
        hub.app, code="code", state="s" * 43, request=SimpleNamespace(url=SimpleNamespace(path=path)))
    assert b"Connection complete" in page.body
    return hub.told[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [SITE_ROUTE, SHORT_PATH, SITE_ROUTE + "/"])
async def test_it_names_the_short_address_and_comes_back_to_it(hub, path):
    assert await begun(hub) == HOST + SHORT_PATH
    assert await returned(hub, path) == HOST + SHORT_PATH


@pytest.mark.asyncio
@pytest.mark.parametrize("unset", [{}, {"callback_path": ""}, {"callback_path": None}])
async def test_without_the_setting_everything_is_as_before(hub, unset):
    del hub.oauth["callback_path"]
    hub.oauth.update(unset)
    assert await begun(hub) == HOST + LONG_PATH
    assert await returned(hub, LONG_PATH) == HOST + LONG_PATH


@pytest.mark.asyncio
async def test_a_sign_in_begun_before_the_setting_still_ends(hub):
    assert await returned(hub, LONG_PATH) == HOST + LONG_PATH


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/integrations/sites/connect/callback", SITE_ROUTE + "/more", ""])
async def test_a_return_by_another_path_is_not_taken_for_the_short_one(hub, path):
    assert await returned(hub, path) == HOST + LONG_PATH


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["sites/connect/account", "//elsewhere.example.test/account", "/sites/../account", "/account?x=1", "https://elsewhere.example.test"])
async def test_a_path_that_is_none_begins_no_sign_in(hub, path):
    hub.oauth["callback_path"] = path
    assert (await begun(hub))["error"] == "invalid_delegated_to_kdcube_oauth_request"
    assert hub.told == []
