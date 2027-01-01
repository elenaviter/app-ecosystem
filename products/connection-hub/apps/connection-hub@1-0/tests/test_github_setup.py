# SPDX-License-Identifier: MIT
"""What the GitHub App may open with one person's account, and the way there in the sign-in's own window."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from hub_services import hub_service

from connection_hub.delegated_to_kdcube.models import (
    REASON_RECONNECT_REQUIRED,
    ConnectorApp,
    DelegatedToKdcubeConfig,
    IntegrationProvider,
    ProviderClaim,
)
from connection_hub.delegated_to_kdcube.oauth import MemoryOAuthStateStore, consume_oauth_state
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations
from connection_hub.delegated_to_kdcube.refresh_lock import LocalRefreshLock
from connection_hub.delegated_to_kdcube.store import DelegatedToKdcubeStore

setup = hub_service("github_setup")

CLAIM = "repositories:write"


class _MemoryBackend:
    def __init__(self) -> None:
        self.props: dict[str, Any] = {}
        self.secrets: dict[str, str] = {}

    async def get_user_prop(self, key: str, **kwargs: Any) -> Any:
        return self.props.get(key)

    async def set_user_prop(self, key: str, value: Any, **kwargs: Any) -> None:
        self.props[key] = value

    async def delete_user_prop(self, key: str, **kwargs: Any) -> None:
        self.props.pop(key, None)

    async def set_user_secret(self, key: str, value: str, **kwargs: Any) -> None:
        self.secrets[f"u:{key}"] = value

    async def get_secret(self, key: str, **kwargs: Any) -> Any:
        return self.secrets.get(key)

    async def delete_user_secret(self, key: str, **kwargs: Any) -> None:
        self.secrets.pop(f"u:{key}", None)

    def clear_secret_cache(self, **kwargs: Any) -> None:
        return None


def _config(adapter: str = "github.app") -> DelegatedToKdcubeConfig:
    provider = IntegrationProvider(
        provider_id="github", label="GitHub", adapter=adapter, adapter_config={"app_slug": "example-kdcube"},
        claims={CLAIM: ProviderClaim(claim_id=CLAIM)},
        connector_apps={"app": ConnectorApp(connector_app_id="app", provider_id="github", client_id="Iv1.example")},
    )
    return DelegatedToKdcubeConfig(enabled=True, providers={"github": provider})


async def _secret(**_: Any) -> str:
    return "client-secret"


async def _connected(store: DelegatedToKdcubeStore, credential: dict[str, Any], name: str = "person") -> str:
    result = await DelegatedToKdcubeOperations(config=_config(), store=store).connect_credential({
        "provider_id": "github", "connector_app_id": "app", "external_subject": "1001", "display_name": name, "claims": [CLAIM],
        "credential": {"oauth": True, **credential},
    })
    return result["account"]["account_id"]


def _mock_client(handler: Any) -> Any:
    real = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(handler), timeout=kwargs.get("timeout"))

    return client


INSTALL = "https://github.com/apps/example-kdcube/installations/new"


def _installation(number: int, login: str, *, selection: str = "selected", page: str = "") -> dict[str, Any]:
    return {
        "id": number, "account": {"login": login, "id": number * 10, "type": "User"}, "repository_selection": selection,
        "html_url": page or f"https://github.com/settings/installations/{number}",
    }


class _GitHub:
    """GitHub's answers by path; a missing one is a 500."""

    def __init__(self, installations: list[dict[str, Any]] | None, repositories: dict[int, list[dict[str, Any]]] | None = None) -> None:
        self.installations, self.repositories = installations, repositories or {}
        self.tokens: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "ghu_new", "expires_in": 28800})
        self.tokens.add(request.headers.get("authorization", ""))
        if path == "/user":
            return httpx.Response(200, json={"id": 1001, "login": "person"})
        if path == "/user/installations" and self.installations is not None:
            return httpx.Response(200, json={"total_count": len(self.installations), "installations": self.installations})
        parts = path.split("/")
        if len(parts) == 5 and int(parts[3]) in self.repositories:
            size, page = int(request.url.params["per_page"]), int(request.url.params["page"])
            every = self.repositories[int(parts[3])]
            return httpx.Response(200, json={"total_count": len(every), "repositories": every[(page - 1) * size: page * size]})
        return httpx.Response(500)


_REAL_CLIENT = httpx.AsyncClient


def _ops(monkeypatch: pytest.MonkeyPatch, github: Any, user: str = "person-1", backend: Any = None) -> DelegatedToKdcubeOperations:
    monkeypatch.setattr(httpx, "AsyncClient", _REAL_CLIENT)
    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(github))
    return DelegatedToKdcubeOperations(config=_config(), store=DelegatedToKdcubeStore(user_id=user, backend=backend or _MemoryBackend()))


def _step(ops: DelegatedToKdcubeOperations, config: Any = None) -> Any:
    return setup.GitHubSetup(config=config or _config(), store=ops.store, client_secret_resolver=_secret, refresh_lock=LocalRefreshLock())


async def _reach(ops: DelegatedToKdcubeOperations, account_id: str) -> dict[str, Any]:
    return await _step(ops).reach(account_id)


def _valid() -> dict[str, Any]:
    return {"access_token": "ghu_0", "refresh_token": "ghr_0", "expires_at": int(time.time()) + 3600}


@pytest.mark.asyncio
async def test_reach_names_each_owner_with_its_repositories_and_no_credential(monkeypatch):
    github = _GitHub(
        [_installation(1, "person"), _installation(2, "garden-club", selection="all")],
        {1: [{"full_name": "person/seeds", "private": True}], 2: [{"full_name": "garden-club/plan", "private": False}]},
    )
    ops = _ops(monkeypatch, github)
    answer = await _reach(ops, await _connected(ops.store, _valid()))

    assert answer["ok"] is True and answer["login"] == "person" and answer["setup_url"] == INSTALL
    assert answer["owners"] == [
        {"owner": "person", "settings_url": "https://github.com/settings/installations/1", "all": False,
         "repositories": [{"name": "person/seeds", "private": True}]},
        {"owner": "garden-club", "settings_url": "https://github.com/settings/installations/2", "all": True,
         "repositories": [{"name": "garden-club/plan", "private": False}]},
    ]
    assert github.tokens == {"Bearer ghu_0"}, "read with the person's own key"
    assert "ghu_0" not in str(answer) and "ghr_0" not in str(answer)


@pytest.mark.asyncio
async def test_an_owner_github_says_nothing_about_is_unread_and_the_others_stay(monkeypatch):
    ops = _ops(monkeypatch, _GitHub([_installation(1, "person"), _installation(2, "silent")], {1: [{"full_name": "person/seeds"}]}))
    owners = (await _reach(ops, await _connected(ops.store, _valid())))["owners"]
    assert [(one["owner"], one.get("unread", False), len(one["repositories"])) for one in owners] == [("person", False, 1), ("silent", True, 0)]


@pytest.mark.asyncio
async def test_a_list_that_was_cut_says_so(monkeypatch):
    many = [{"full_name": f"person/r{number}", "private": True} for number in range(1001)]
    ops = _ops(monkeypatch, _GitHub([_installation(1, "person")], {1: many}))
    [owner] = (await _reach(ops, await _connected(ops.store, _valid())))["owners"]
    assert owner["more"] is True and len(owner["repositories"]) == 1000


@pytest.mark.asyncio
async def test_a_settings_page_that_is_not_githubs_is_left_out(monkeypatch):
    ops = _ops(monkeypatch, _GitHub([_installation(1, "person", page="https://github.com.example.org/x")], {1: []}))
    [owner] = (await _reach(ops, await _connected(ops.store, _valid())))["owners"]
    assert owner["settings_url"] == ""


@pytest.mark.asyncio
async def test_no_answer_from_github_is_an_error_and_never_an_empty_reach(monkeypatch):
    ops = _ops(monkeypatch, _GitHub(None))
    answer = await _reach(ops, await _connected(ops.store, _valid()))
    assert answer["ok"] is False and answer["error"] == "provider_unreachable" and "owners" not in answer
    assert answer["message"] == "GitHub didn't answer. Try again."


class _Refusing(_GitHub):
    """Refuses these keys with a 401, though their times look valid."""

    def __init__(self, *refused: str, renews: bool = True) -> None:
        super().__init__([_installation(1, "person")], {1: [{"full_name": "person/seeds", "private": True}]})
        self.refused, self.renews, self.renewed = {f"Bearer {one}" for one in refused}, renews, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            self.renewed += 1
            if not self.renews:
                return httpx.Response(200, json={"error": "bad_refresh_token"})
        elif request.headers.get("authorization", "") in self.refused:
            return httpx.Response(401, json={"message": "Bad credentials"})
        return super().__call__(request)


@pytest.mark.asyncio
async def test_a_refused_key_is_renewed_once(monkeypatch):
    github = _Refusing("ghu_0")
    ops = _ops(monkeypatch, github)
    answer = await _reach(ops, await _connected(ops.store, _valid()))
    assert answer["ok"] is True and github.renewed == 1
    assert answer["owners"][0]["repositories"] == [{"name": "person/seeds", "private": True}]


@pytest.mark.asyncio
@pytest.mark.parametrize("github", [_Refusing("ghu_0", renews=False), _Refusing("ghu_0", "ghu_new")], ids=["no renewal", "renewed and refused again"])
async def test_access_taken_away_at_github_says_connect_again_and_never_try_again(monkeypatch, github):
    ops = _ops(monkeypatch, github)
    answer = await _reach(ops, await _connected(ops.store, _valid()))
    assert answer["ok"] is False and answer["error"] == REASON_RECONNECT_REQUIRED and "retryable" not in answer
    assert answer["message"] == "Connect this account again." and github.renewed == 1


class _Slow:
    """Answers about these paths only after the time is over."""

    def __init__(self, github: _GitHub, *slow: str) -> None:
        self.github, self.slow = github, slow

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if any(one in request.url.path for one in self.slow):
            await asyncio.sleep(5)
        return self.github(request)


@pytest.mark.asyncio
async def test_the_time_is_for_the_whole_and_who_was_read_by_then_stays(monkeypatch):
    monkeypatch.setattr(setup, "REACH_TIMEOUT_SECONDS", 0.3)
    owners = [_installation(number, f"owner-{number}") for number in range(1, 13)]
    github = _GitHub(owners, {number: [{"full_name": f"owner-{number}/r", "private": True}] for number in range(1, 13)})
    ops = _ops(monkeypatch, _Slow(github, "/installations/2/", "/installations/3/"))
    account_id = await _connected(ops.store, _valid())
    begun = time.monotonic()
    answer = await _reach(ops, account_id)
    assert time.monotonic() - begun < 1.5
    assert [one["owner"] for one in answer["owners"]] == [f"owner-{number}" for number in range(1, 13)], "in GitHub's order"
    assert [one["owner"] for one in answer["owners"] if one.get("unread")] == ["owner-2", "owner-3"]


@pytest.mark.asyncio
async def test_the_sign_ins_window_never_waits_longer_than_its_time(monkeypatch):
    monkeypatch.setattr(setup, "SETUP_TIMEOUT_SECONDS", 0.2)
    ops = _ops(monkeypatch, _Slow(_GitHub([]), "/user/installations"))
    begun = time.monotonic()
    _, done, _ = await _sign_in(ops, then_setup=True)
    assert done["ok"] is True and done["setup_url"] == "" and time.monotonic() - begun < 1.5


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [{}, [], {"installations": None}, {"installations": {"id": 1}}, {"installations": ["x"]},
                                    {"total_count": 1, "installations": []}, {"installations": []}], ids=str)
async def test_an_odd_answer_never_looks_like_nothing_installed(monkeypatch, answer):
    ops = _ops(monkeypatch, lambda request: httpx.Response(200, json=answer))
    account_id = await _connected(ops.store, _valid())
    assert (await _reach(ops, account_id))["error"] == "provider_unreachable"
    assert await _step(ops).next_page({"then_setup": True}, account_id) == "", "nobody is sent to install what may be there"


@pytest.mark.asyncio
async def test_an_odd_list_of_repositories_is_unread_and_an_empty_one_is_empty(monkeypatch):
    github = _GitHub([_installation(1, "person"), _installation(2, "odd")], {1: []})

    def answers(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"repositories": None}) if "/installations/2/" in request.url.path else github(request)

    ops = _ops(monkeypatch, answers)
    owners = (await _reach(ops, await _connected(ops.store, _valid())))["owners"]
    assert [(one["owner"], one.get("unread", False)) for one in owners] == [("person", False), ("odd", True)]


class _SlowRenewal(_Refusing):
    """Renews a key only after the time is over."""

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            await asyncio.sleep(0.6)
        return super().__call__(request)


@pytest.mark.asyncio
async def test_a_slow_renewal_ends_the_wait_but_is_never_cut_off(monkeypatch):
    monkeypatch.setattr(setup, "REACH_TIMEOUT_SECONDS", 0.2)
    github = _SlowRenewal("ghu_0")
    ops = _ops(monkeypatch, github)
    account_id = await _connected(ops.store, _valid())
    begun = time.monotonic()
    answer = await _reach(ops, account_id)
    assert answer["error"] == "provider_unreachable" and time.monotonic() - begun < 0.5
    await asyncio.sleep(0.8)
    monkeypatch.setattr(setup, "REACH_TIMEOUT_SECONDS", 5.0)
    assert (await _reach(ops, account_id))["ok"] is True and github.renewed == 1, "the new key was kept"


@pytest.mark.asyncio
async def test_a_slow_look_up_of_the_account_counts_too(monkeypatch):
    ops = _ops(monkeypatch, _GitHub([]))
    account_id = await _connected(ops.store, _valid())
    step, look_up = _step(ops), ops.store.get_account

    async def slowly(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0.4)
        return await look_up(*args, **kwargs)

    monkeypatch.setattr(ops.store, "get_account", slowly)
    for limit in ("REACH_TIMEOUT_SECONDS", "SETUP_TIMEOUT_SECONDS"):
        monkeypatch.setattr(setup, limit, 0.05)
    begun = time.monotonic()
    answer = await step.reach(account_id)
    assert (answer["error"], answer["retryable"]) == ("account_unread", True)
    assert await step.next_page({"then_setup": True}, account_id) == ""
    assert time.monotonic() - begun < 0.3


@pytest.mark.asyncio
async def test_the_second_try_gets_no_time_of_its_own(monkeypatch):
    monkeypatch.setattr(setup, "REACH_TIMEOUT_SECONDS", 0.5)
    github = _Refusing("ghu_0")

    async def answers(request: httpx.Request) -> httpx.Response:
        if "/user/installations" in request.url.path:
            await asyncio.sleep(0.35)
        return github(request)

    ops = _ops(monkeypatch, answers)
    account_id = await _connected(ops.store, _valid())
    begun = time.monotonic()
    assert (await _reach(ops, account_id))["error"] == "provider_unreachable"
    assert time.monotonic() - begun < 0.8


@pytest.mark.asyncio
async def test_nobody_reads_the_reach_of_somebody_elses_account(monkeypatch):
    github = _GitHub([_installation(1, "person")], {1: []})
    account_id = await _connected(_ops(monkeypatch, github).store, _valid())
    for asked in (account_id, ""):
        answer = await _reach(_ops(monkeypatch, github, user="person-2"), asked)
        assert answer["ok"] is False and answer["error"] == "account_not_found"
    assert github.tokens == set(), "GitHub isn't asked"


async def _sign_in(ops: DelegatedToKdcubeOperations, **wishes: Any) -> tuple[dict[str, list[str]], dict[str, Any], dict[str, Any]]:
    """The sign-in as the application runs it: what stood in GitHub's address, how it ended, and the state kept on the server."""
    states, payload = MemoryOAuthStateStore(), {"provider_id": "github", "connector_app_id": "app", "claims": [CLAIM], **wishes}
    started = await ops.start_oauth(
        payload, user_id="person-1", callback_url="https://board.example/callback", state_secret="state-secret",
        state_store=setup.ThenSetup(states) if payload.get("then_setup") is True else states,
    )
    started = await setup.which_account(started, payload, config=_config(), store=ops.store)
    asked = parse_qs(urlsplit(started["authorize_url"]).query)
    state = await consume_oauth_state(states, state=asked["state"][0], secret="state-secret")
    done = await ops.complete_oauth(
        code="code", state=asked["state"][0], callback_url="https://board.example/callback", state_store=states,
        state_secret="state-secret", client_secret_resolver=_secret, refresh_lock=LocalRefreshLock(),
        signed_in_user_id="person-1", consumed_state=state,
    )
    return asked, {**done, "setup_url": await _step(ops).next_page(state, done["account"]["account_id"])}, state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("installations", "wishes", "goes_on"),
    [
        ([], {"then_setup": True}, INSTALL),
        ([], {}, ""),
        ([], {"then_setup": "https://elsewhere.example"}, ""),
        ([_installation(1, "person")], {"then_setup": True}, ""),
        (None, {"then_setup": True}, ""),
    ],
    ids=["nothing opened yet", "not asked for", "an address is no wish", "opened already", "GitHub silent"],
)
async def test_the_window_goes_on_only_when_asked_and_only_to_the_apps_own_page(monkeypatch, installations, wishes, goes_on):
    ops = _ops(monkeypatch, _GitHub(installations))
    asked, done, state = await _sign_in(ops, **wishes)
    assert done["ok"] is True and done["account"]["account_id"], "the account is connected either way"
    assert done["setup_url"] == goes_on
    assert state.get("then_setup", False) is (wishes.get("then_setup") is True)
    assert "then_setup" not in str(asked), "nothing of it stands in GitHub's address"


@pytest.mark.asyncio
async def test_another_account_makes_github_ask_which_one(monkeypatch):
    ops = _ops(monkeypatch, _GitHub([]))
    assert (await _sign_in(ops, choose_account=True))[0]["prompt"] == ["select_account"]
    assert "prompt" not in (await _sign_in(ops))[0]


@pytest.mark.asyncio
async def test_connecting_an_account_again_offers_that_one(monkeypatch):
    ops = _ops(monkeypatch, _GitHub([]))
    account_id = await _connected(ops.store, _valid())
    asked, done, _ = await _sign_in(ops, account_id=account_id)
    assert asked["login"] == ["person"] and "prompt" not in asked and done["ok"] is True
    assert "login" not in (await _sign_in(ops))[0]
    labelled = await _connected(ops.store, _valid(), name="GitHub account")
    assert "login" not in (await _sign_in(ops, account_id=labelled))[0], "a label is no name at GitHub"


@pytest.mark.asyncio
async def test_another_service_is_left_alone(monkeypatch):
    github = _GitHub([])
    ops = _ops(monkeypatch, github)
    account_id = await _connected(ops.store, _valid())
    other = _config(adapter="shelf.oauth")
    assert (await _step(ops, other).reach(account_id))["error"] == "reach_not_available"
    assert await _step(ops, other).next_page({"then_setup": True}, account_id) == ""
    started = {"ok": True, "provider_id": "github", "authorize_url": "https://github.com/login/oauth/authorize?state=s"}
    assert await setup.which_account(started, {"choose_account": True}, config=other, store=ops.store) == started
    assert github.tokens == set(), "GitHub isn't asked"


@pytest.mark.asyncio
async def test_only_githubs_own_address_is_added_to():
    for address in ("https://github.com.example.org/x?state=s", "https://elsewhere.example/?state=s", ""):
        started = {"ok": True, "provider_id": "github", "authorize_url": address}
        assert await setup.which_account(started, {"choose_account": True}, config=_config(), store=SimpleNamespace()) == started


@pytest.mark.asyncio
async def test_a_repository_the_person_may_only_read_says_so(monkeypatch):
    rows = [
        {"full_name": "person/seeds", "permissions": {"pull": True, "push": True}},
        {"full_name": "person/plan", "permissions": {"pull": True, "push": False}},
        {"full_name": "person/old"},   # GitHub said nothing of its rights: nothing is claimed
    ]
    github = _GitHub([_installation(1, "person")], {1: rows})
    ops = _ops(monkeypatch, github)
    reach = await _reach(ops, await _connected(ops.store, _valid()))
    assert [(row["name"], row.get("read_only")) for row in reach["owners"][0]["repositories"]] == [
        ("person/seeds", None), ("person/plan", True), ("person/old", None)]


class _Creating(_GitHub):
    """Answers a new repository with this status, or breaks off."""

    def __init__(self, status: int = 201, *, refused: str = "", breaks: bool = False, private: bool = True, headers: dict[str, str] | None = None) -> None:
        super().__init__([_installation(1, "person")], {1: []})
        self.headers = headers
        self.status, self.refused, self.breaks, self.private = status, refused, breaks, private
        self.asked: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/user/repos":
            return super().__call__(request)
        self.asked.append(json.loads(request.content))
        if self.breaks:
            raise httpx.ReadTimeout("too late", request=request)
        if request.headers["authorization"] == f"Bearer {self.refused}":
            return httpx.Response(401)
        return httpx.Response(self.status, headers=self.headers, json={"full_name": "person/garden", "private": self.private} if self.status == 201 else {"message": "internal words"})


async def _create(monkeypatch: pytest.MonkeyPatch, github: _Creating, name: str = "garden") -> dict[str, Any]:
    ops = _ops(monkeypatch, github)
    return await _step(ops).create(await _connected(ops.store, _valid()), name)


@pytest.mark.asyncio
async def test_a_new_repository_is_private_empty_and_asked_for_once(monkeypatch):
    github = _Creating()
    answer = await _create(monkeypatch, github)
    assert answer["ok"] is True and answer["repository"] == {"name": "person/garden", "private": True}
    assert github.asked == [{"name": "garden", "private": True}] and "ghu_" not in json.dumps(answer)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "error"), [(403, "creation_not_allowed"), (404, "creation_not_allowed"), (422, "name_refused"), (500, "outcome_unknown")])
async def test_a_no_says_which_and_is_never_asked_twice(monkeypatch, status, error):
    github = _Creating(status)
    answer = await _create(monkeypatch, github)
    assert answer["ok"] is False and answer["error"] == error and len(github.asked) == 1
    assert "internal words" not in json.dumps(answer) and "retryable" not in answer


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "headers"), [(429, {}), (403, {"retry-after": "60"}), (403, {"x-ratelimit-remaining": "0"})])
async def test_the_limit_for_calls_is_no_missing_right(monkeypatch, status, headers):
    github = _Creating(status, headers=headers)
    assert (await _create(monkeypatch, github))["error"] == "try_later" and len(github.asked) == 1


@pytest.mark.asyncio
async def test_a_lost_answer_says_that_it_may_be_there(monkeypatch):
    github = _Creating(breaks=True)
    answer = await _create(monkeypatch, github)
    assert answer["error"] == "outcome_unknown" and len(github.asked) == 1


@pytest.mark.asyncio
async def test_a_repository_that_is_not_private_is_no_success(monkeypatch):
    assert (await _create(monkeypatch, _Creating(private=False)))["error"] == "outcome_unknown"


@pytest.mark.asyncio
async def test_a_refused_key_is_renewed_and_makes_one_repository(monkeypatch):
    github = _Creating(refused="ghu_0")
    answer = await _create(monkeypatch, github)
    assert answer["ok"] is True and len(github.asked) == 2   # the first was refused at the door


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "..", "a/b", "garden plan", "x" * 101, "garden\n"])
async def test_a_name_github_would_change_never_goes_there(monkeypatch, name):
    github = _Creating()
    assert (await _create(monkeypatch, github, name))["error"] == "name_invalid" and github.asked == []


@pytest.mark.asyncio
async def test_nobody_creates_with_somebody_elses_account(monkeypatch):
    github = _Creating()
    ops = _ops(monkeypatch, github)
    account = await _connected(ops.store, _valid())
    other = _ops(monkeypatch, github, user="person-2")
    assert (await _step(other).create(account, "garden"))["error"] == "account_not_found" and github.asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("rights", "creates"), [({"repository_creation": "write"}, True), ({"repository_creation": "read"}, False), ({"contents": "write"}, False), (None, False)])
async def test_reach_says_where_the_app_may_create(monkeypatch, rights, creates):
    ops = _ops(monkeypatch, _GitHub([{**_installation(1, "person"), "permissions": rights}], {1: []}))
    answer = await _reach(ops, await _connected(ops.store, _valid()))
    assert answer["owners"][0].get("creates", False) is creates

