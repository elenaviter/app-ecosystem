# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A new account is asked only for what the page wants. One that is here already and may do more is asked once more, for
all of it, and nothing of it is touched before the person has agreed."""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from connection_hub.delegated_to_kdcube import oauth as oauth_module
from connection_hub.delegated_to_kdcube.adapters import DelegatedToKdcubeAdapter
from connection_hub.delegated_to_kdcube.models import DelegatedToKdcubeConfig
from connection_hub.delegated_to_kdcube.oauth import MemoryOAuthStateStore, peek_state_payload, state_digest
from connection_hub.delegated_to_kdcube.operations import (
    ASK_AGAIN_SECONDS,
    AnotherAccountChosen,
    DelegatedToKdcubeOperations,
    NothingGranted,
)
from connection_hub.delegated_to_kdcube.providers.google import GoogleOAuthAdapter
from connection_hub.delegated_to_kdcube.providers.linkedin import LinkedInMemberAdapter
from connection_hub.delegated_to_kdcube.providers.slack import SlackUserTokenAdapter
from connection_hub.delegated_to_kdcube.store import DelegatedToKdcubeStore
from test_github_app_provider import _MemoryBackend, _secret
from test_granted_rights import AUTH, CLAIMS

DOCS, SHEETS, WRITE = "docs:open", "sheets:read", "sheets:write"
BACK = "https://hub.example/callback"


class _Google:
    """A person at Google: signs in with one of their accounts and allows what the page asks for, or less."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, person: str = "person-1", states: Any = None, backend: Any = None):
        self.backend, self.states = backend or _MemoryBackend(), states or MemoryOAuthStateStore()
        self.person = person
        self.store = DelegatedToKdcubeStore(user_id=person, backend=self.backend)
        self.ends: list[str] = []
        self.monkeypatch, self.answers = monkeypatch, 0
        self.config = DelegatedToKdcubeConfig.from_config({"enabled": True, "providers": {"google": {
            "adapter": "google.oauth", "claims": CLAIMS["google"],
            "connector_apps": {"app": {"client_id": "client", "allowed_claims": list(CLAIMS["google"])}}}}})
        self.operations = DelegatedToKdcubeOperations(config=self.config, store=self.store)

        async def end(operations: Any, account: Any, *_: Any, **__: Any) -> bool:
            self.ends.append(account.account_id)
            return True

        monkeypatch.setattr(DelegatedToKdcubeOperations, "_end_access", end)

    async def press(self, *claims: str, account_id: str = "", **more: Any) -> dict[str, Any]:
        started = await self.operations.start_oauth(
            {"provider_id": "google", "connector_app_id": "app", "claims": list(claims), "account_id": account_id, **more},
            user_id=self.person, callback_url=BACK, state_store=self.states, state_secret="state-secret")
        return self.page(started["authorize_url"])

    @staticmethod
    def page(address: str) -> dict[str, Any]:
        asked = {key: values[0] for key, values in parse_qs(urlsplit(address).query).items()}
        return {**asked, "rights": {scope[len(AUTH):] for scope in asked["scope"].split() if scope.startswith(AUTH)}}

    async def agree(self, page: dict[str, Any], who: str, *, only: set[str] | None = None) -> dict[str, Any]:
        self.answers += 1
        key, allowed = f"key-{self.answers}", page["rights"] if only is None else only

        async def exchange(_adapter: Any, **_: Any) -> dict[str, Any]:
            return {"access_token": key, "refresh_token": f"refresh-{key}",
                    "scope": " ".join(["openid", *(AUTH + one for one in allowed)])}

        async def profile(_adapter: Any, **_: Any) -> dict[str, Any]:
            return {"external_subject": f"subject-{who}", "email": f"{who}@library.example"}

        self.monkeypatch.setattr(GoogleOAuthAdapter, "exchange_code", exchange)
        self.monkeypatch.setattr(GoogleOAuthAdapter, "fetch_profile", profile)
        return await self.operations.complete_oauth(
            code="code", state=page["state"], callback_url=BACK, state_store=self.states, state_secret="state-secret",
            client_secret_resolver=_secret)

    async def kept(self) -> dict[str, tuple[list[str], str]]:
        """Each account: what it may do, and which sign-in is stored."""
        return {account.email.split("@")[0]: (sorted(account.claims), (await self.store.get_credential(
            account.credential_id))["access_token"]) for account in await self.store.list_accounts()}


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> _Google:
    return _Google(monkeypatch)


@pytest.mark.asyncio
async def test_a_new_account_gets_only_what_was_asked_whatever_another_one_may_do(google):
    await google.agree(await google.press(SHEETS, WRITE), "ana")
    page = await google.press(DOCS)
    assert page["rights"] == {"documents.readonly"} and "login_hint" not in page
    assert (await google.agree(page, "team"))["account"]["claims"] == [DOCS]
    assert await google.kept() == {"ana": ([SHEETS, WRITE], "key-1"), "team": ([DOCS], "key-2")}


@pytest.mark.asyncio
async def test_one_that_may_do_more_is_asked_once_more_for_all_of_it_and_keeps_it(google, caplog):
    caplog.set_level(logging.DEBUG)
    await google.agree(await google.press(SHEETS), "ana")
    first = await google.press(DOCS, return_hint="/back")
    answer = await google.agree(first, "ana")
    # nothing of the account is touched, and the first answer is kept nowhere and ended nowhere
    assert set(answer) == {"ok", "ask_again_url", "provider_id", "connector_app_id", "user_id"}
    assert await google.kept() == {"ana": ([SHEETS], "key-1")} and google.ends == []
    assert "key-2" not in repr(google.backend.__dict__) + repr(google.states.items) + repr(answer) + caplog.text
    second = google.page(answer["ask_again_url"])
    assert second["rights"] == {"documents.readonly", "spreadsheets.readonly"} and second["login_hint"] == "subject-ana"
    assert second["state"] != first["state"] and second["prompt"] == "consent" and "include_granted_scopes" not in second
    done = await google.agree(second, "ana")
    assert "ask_again_url" not in done and done["return_hint"] == "/back"
    assert await google.kept() == {"ana": ([DOCS, SHEETS], "key-3")} and google.ends == []


@pytest.mark.asyncio
async def test_stopping_halfway_changes_nothing(google):
    await google.agree(await google.press(SHEETS), "ana")
    second = google.page((await google.agree(await google.press(DOCS), "ana"))["ask_again_url"])
    assert await google.kept() == {"ana": ([SHEETS], "key-1")}
    with pytest.raises(NothingGranted):   # agreed to nothing on the second page
        await google.agree(second, "ana", only=set())
    assert await google.kept() == {"ana": ([SHEETS], "key-1")}


@pytest.mark.asyncio
async def test_the_second_question_is_one_persons_one_attempt_and_ends_soon(google, monkeypatch):
    await google.agree(await google.press(SHEETS), "ana")
    page = await google.press(DOCS)
    second = google.page((await google.agree(page, "ana"))["ask_again_url"])
    said = peek_state_payload(second["state"])
    assert said["user_id"] == "person-1" and 0 < said["exp"] - time.time() <= ASK_AGAIN_SECONDS <= 600
    other = _Google(monkeypatch, person="person-2", states=google.states, backend=google.backend)
    waiting = dict(google.states.items)
    with pytest.raises(ValueError, match="user does not match"):
        await other.agree(second, "ana")
    google.states.items.update(waiting)
    await google.agree(second, "ana")
    for used in (page, second):
        with pytest.raises(Exception):
            await google.agree(used, "ana")
    third = google.page((await google.agree(await google.press(WRITE), "ana"))["ask_again_url"])
    assert state_digest(third["state"]) in google.states.items
    now = time.time()
    monkeypatch.setattr(oauth_module.time, "time", lambda: now + ASK_AGAIN_SECONDS + 5)
    with pytest.raises(ValueError, match="expired"):
        await google.agree(third, "ana")
    assert (await google.kept())["ana"][0] == [DOCS, SHEETS]


@pytest.mark.asyncio
async def test_one_that_may_do_no_more_is_connected_at_once(google):
    await google.agree(await google.press(DOCS), "ana")
    assert "ask_again_url" not in await google.agree(await google.press(DOCS, SHEETS), "ana")
    assert await google.kept() == {"ana": ([DOCS, SHEETS], "key-2")}


@pytest.mark.asyncio
async def test_another_account_never_takes_the_place_of_the_one_that_was_asked_for(google):
    await google.agree(await google.press(SHEETS), "ana")
    second = google.page((await google.agree(await google.press(DOCS), "ana"))["ask_again_url"])
    ana = (await google.store.list_accounts())[0].account_id
    for page in (second, await google.press(DOCS, account_id=ana)):
        with pytest.raises(AnotherAccountChosen) as chosen:
            await google.agree(page, "ben")
        assert chosen.value.provider_label == "Google"
    assert await google.kept() == {"ana": ([SHEETS], "key-1")} and google.ends == []


@pytest.mark.asyncio
async def test_a_right_that_is_no_longer_offered_asks_nobody_again(google):
    await google.agree(await google.press(SHEETS), "ana")
    google.config.providers["google"].connector_apps["app"].__dict__["allowed_claims"] = (DOCS,)
    assert "ask_again_url" not in await google.agree(await google.press(DOCS), "ana")


@pytest.mark.asyncio
async def test_replacing_what_an_account_may_do_asks_once(google):
    await google.agree(await google.press(SHEETS), "ana")
    ana = (await google.store.list_accounts())[0].account_id
    page = await google.press(DOCS, account_id=ana, claims_mode="replace")
    assert page["rights"] == {"documents.readonly"} and "ask_again_url" not in await google.agree(page, "ana")
    assert await google.kept() == {"ana": ([DOCS], "key-2")}


@pytest.mark.asyncio
@pytest.mark.parametrize(("service", "person", "workspace", "refused"), [
    ("slack", "subject-ana", "library", False), ("slack", "subject-ana", "garden", True),
    ("slack", "subject-ben", "library", True), ("slack", "subject-ana", "", False),
    # at LinkedIn it is the first organization the person administers, and that can change
    ("linkedin", "subject-ana", "garden", False), ("linkedin", "subject-ben", "library", True)])
async def test_the_same_person_in_another_workspace_is_another_account_at_slack_alone(monkeypatch, service, person, workspace, refused):
    adapter_id, adapter = {"slack": ("slack.oauth_user_token", SlackUserTokenAdapter), "linkedin": ("linkedin.oauth_member", LinkedInMemberAdapter)}[service]
    states, store = MemoryOAuthStateStore(), DelegatedToKdcubeStore(user_id="person-1", backend=_MemoryBackend())
    config = DelegatedToKdcubeConfig.from_config({"enabled": True, "providers": {service: {
        "adapter": adapter_id, "claims": CLAIMS["slack"],
        "connector_apps": {"app": {"client_id": "client", "allowed_claims": list(CLAIMS["slack"])}}}}})
    operations = DelegatedToKdcubeOperations(config=config, store=store)

    async def signs_in(subject: str, team: str, key: str, account_id: str = "") -> None:
        async def exchange(_adapter: Any, **_: Any) -> dict[str, Any]:
            return {"access_token": key, "scope": "channels:read,groups:read"}

        async def profile(_adapter: Any, **_: Any) -> dict[str, Any]:
            return {"external_subject": subject, "workspace": team, "display_name": subject}

        monkeypatch.setattr(adapter, "exchange_code", exchange)
        monkeypatch.setattr(adapter, "fetch_profile", profile)
        started = await operations.start_oauth(
            {"provider_id": service, "connector_app_id": "app", "claims": ["read"], "account_id": account_id},
            user_id="person-1", callback_url=BACK, state_store=states, state_secret="state-secret")
        state = parse_qs(urlsplit(started["authorize_url"]).query)["state"][0]
        await operations.complete_oauth(code="code", state=state, callback_url=BACK, state_store=states,
                                        state_secret="state-secret", client_secret_resolver=_secret)

    await signs_in("subject-ana", "library", "key-1")
    account = (await store.list_accounts())[0]
    if refused:
        with pytest.raises(AnotherAccountChosen):
            await signs_in(person, workspace, "key-2", account.account_id)
    else:
        await signs_in(person, workspace, "key-2", account.account_id)
    assert (await store.get_credential(account.credential_id))["access_token"] == ("key-1" if refused else "key-2")


def test_only_google_is_told_which_account():
    assert DelegatedToKdcubeAdapter.authorize_account_params(object(), "subject") == {}
    assert GoogleOAuthAdapter().authorize_account_params("") == {}
