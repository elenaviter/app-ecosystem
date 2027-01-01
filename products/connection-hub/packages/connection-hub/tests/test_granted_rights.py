# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A connected account has the rights the person allowed at the provider, not the ones that were asked for."""

from __future__ import annotations

from typing import Any

import pytest

from connection_hub.delegated_to_kdcube import operations as operations_module
from connection_hub.delegated_to_kdcube.adapters import resolve_adapter
from connection_hub.delegated_to_kdcube.models import DelegatedToKdcubeConfig
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations, NothingGranted
from connection_hub.delegated_to_kdcube.providers.github import GitHubAppAdapter
from connection_hub.delegated_to_kdcube.providers.google import GoogleOAuthAdapter
from connection_hub.delegated_to_kdcube.providers.slack import SlackUserTokenAdapter
from connection_hub.delegated_to_kdcube.store import DelegatedToKdcubeStore
from test_github_app_provider import CLAIM, _config, _MemoryBackend, _secret

AUTH = "https://www.googleapis.com/auth/"
IDENTITY = ["openid", "email", "profile"]
# As Google writes them in its answer.
WHO = f"openid {AUTH}userinfo.email {AUTH}userinfo.profile"
CLAIMS = {
    "google": {
        "docs:open": {"label": "Read documents", "provider_scopes": [*IDENTITY, AUTH + "documents.readonly"]},
        "sheets:read": {"label": "Read sheets", "provider_scopes": [*IDENTITY, AUTH + "spreadsheets.readonly"]},
        "sheets:write": {"label": "Edit sheets", "provider_scopes": [
            *IDENTITY, AUTH + "spreadsheets", AUTH + "drive.file"]},
        "who": {"label": "Who you are", "provider_scopes": IDENTITY},
    },
    "slack": {
        "read": {"label": "Read", "provider_scopes": ["channels:read", "groups:read"]},
        "post": {"label": "Post", "provider_scopes": ["chat:write"]},
    },
}
ADAPTERS = {"google": ("google.oauth", GoogleOAuthAdapter), "slack": ("slack.oauth_user_token", SlackUserTokenAdapter)}


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.store = DelegatedToKdcubeStore(user_id="person-1", backend=_MemoryBackend())
        self.config = DelegatedToKdcubeConfig.from_config({"enabled": True, "providers": {
            name: {"adapter": ADAPTERS[name][0], "claims": claims, "connector_apps": {
                "app": {"client_id": "client", "allowed_claims": list(claims)}}}
            for name, claims in CLAIMS.items()}})

    async def signs_in(self, asked: list[str], scope: Any, *, service: str = "google", key: str = "key-1") -> dict[str, Any]:
        async def state(*_: Any, **__: Any) -> dict[str, Any]:
            return {"user_id": "person-1", "provider_id": service, "connector_app_id": "app", "claims": asked}

        async def exchange(self: Any, **_: Any) -> dict[str, Any]:
            return {"access_token": key, **({} if scope is None else {"scope": scope})}

        async def profile(self: Any, **_: Any) -> dict[str, Any]:
            return {"external_subject": "subject-1", "email": "reader@library.example"}

        adapter = ADAPTERS[service][1]
        self.monkeypatch.setattr(operations_module, "consume_oauth_state", state)
        self.monkeypatch.setattr(adapter, "exchange_code", exchange)
        self.monkeypatch.setattr(adapter, "fetch_profile", profile)
        return await DelegatedToKdcubeOperations(config=self.config, store=self.store).complete_oauth(
            code="code", state="state", callback_url="https://example.com/callback", state_store=None,
            state_secret="state-secret", client_secret_resolver=_secret, signed_in_user_id="person-1")

    async def kept(self) -> list[tuple[str, ...]]:
        return [tuple(sorted(account.claims)) for account in await self.store.list_accounts()]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


@pytest.mark.asyncio
async def test_only_the_rights_that_were_allowed_are_kept_and_the_others_are_named(world):
    result = await world.signs_in(["docs:open", "sheets:read"], f"{WHO} {AUTH}spreadsheets.readonly")
    assert result["left_out"] == ["Read documents"] and result["provider_label"] == "Google"
    assert await world.kept() == [("sheets:read",)]
    account = (await world.store.list_accounts())[0]
    assert (await world.store.get_credential(account.credential_id))["claims"] == ["sheets:read"]


@pytest.mark.asyncio
async def test_a_right_needs_every_scope_it_names(world):
    await world.signs_in(["docs:open", "sheets:write"], f"{WHO} {AUTH}documents.readonly {AUTH}spreadsheets")
    assert await world.kept() == [("docs:open",)]   # drive.file is missing


@pytest.mark.asyncio
async def test_the_wider_right_of_a_pair_counts_for_the_read_only_one(world):
    result = await world.signs_in(["sheets:read", "sheets:write"], f"{WHO} {AUTH}spreadsheets {AUTH}drive.file")
    assert result["left_out"] == [] and await world.kept() == [("sheets:read", "sheets:write")]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "", "  ", ["a", "list"]])
async def test_an_answer_that_names_no_scope_keeps_what_was_asked_for(world, scope):
    result = await world.signs_in(["docs:open", "sheets:read"], scope)
    assert result["left_out"] == [] and await world.kept() == [("docs:open", "sheets:read")]


@pytest.mark.asyncio
async def test_who_the_person_is_never_costs_a_right(world):
    await world.signs_in(["docs:open", "who"], AUTH + "documents.readonly")
    assert await world.kept() == [("docs:open", "who")]


@pytest.mark.asyncio
async def test_a_service_that_separates_its_scopes_by_commas(world):
    result = await world.signs_in(["read", "post"], "channels:read,groups:read", service="slack")
    assert result["left_out"] == ["Post"] and await world.kept() == [("read",)]


def test_a_service_whose_rights_name_no_scope_keeps_them():
    claims = _config().providers["github"].claims
    assert [GitHubAppAdapter().granted_claims([CLAIM], claims, scope) for scope in ("", None, "read:user")] == [[CLAIM]] * 3


@pytest.mark.parametrize(("setting", "kept"), [({}, ["read", "write"]), ({"check_granted_scopes": True}, ["read"]),
                                               ({"check_granted_scopes": "yes"}, ["read", "write"])])
def test_a_configured_provider_is_checked_only_where_its_settings_say_so(setting, kept):
    provider = DelegatedToKdcubeConfig.from_config({"enabled": True, "providers": {"s1": {
        "adapter": "oidc.generic", "oauth": {"token_url": "https://s1.example/token", **setting},
        "claims": {"read": {"provider_scopes": ["s1.read"]}, "write": {"provider_scopes": ["s1.write"]}}}}}).providers["s1"]
    adapter = resolve_adapter(provider.adapter).bind(provider=provider)
    assert adapter.granted_claims(["read", "write"], provider.claims, "openid s1.read") == kept


@pytest.mark.asyncio
async def test_when_nothing_was_allowed_no_account_is_made_and_one_that_exists_stays(world):
    with pytest.raises(NothingGranted) as nothing:
        await world.signs_in(["docs:open"], WHO)
    assert nothing.value.left_out == ["Read documents"] and nothing.value.provider_label == "Google"
    assert await world.kept() == []
    await world.signs_in(["sheets:read"], f"{WHO} {AUTH}spreadsheets.readonly")
    with pytest.raises(NothingGranted):
        await world.signs_in(["docs:open"], WHO, key="key-2")
    assert await world.kept() == [("sheets:read",)]
    account = (await world.store.list_accounts())[0]
    assert (await world.store.get_credential(account.credential_id))["access_token"] == "key-1"
