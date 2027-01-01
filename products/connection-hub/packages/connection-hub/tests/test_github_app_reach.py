# SPDX-License-Identifier: MIT
"""What the GitHub App may open with one person's account, and the way there in the sign-in's own window."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from connection_hub.delegated_to_kdcube import adapters as adapters_module
from connection_hub.delegated_to_kdcube.models import REASON_RECONNECT_REQUIRED
from connection_hub.delegated_to_kdcube.oauth import verify_state
from connection_hub.delegated_to_kdcube.operations import DelegatedToKdcubeOperations
from connection_hub.delegated_to_kdcube.providers import github as github_module
from connection_hub.delegated_to_kdcube.providers.github import GitHubAppAdapter, repository_coverage
from connection_hub.delegated_to_kdcube.refresh_lock import LocalRefreshLock
from connection_hub.delegated_to_kdcube.store import DelegatedToKdcubeStore

from test_github_app_provider import CLAIM, _config, _connected, _MemoryBackend, _mock_client, _secret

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
            return httpx.Response(200, json={"installations": self.installations})
        parts = path.split("/")
        if len(parts) == 5 and int(parts[3]) in self.repositories:
            size, page = int(request.url.params["per_page"]), int(request.url.params["page"])
            return httpx.Response(200, json={"repositories": self.repositories[int(parts[3])][(page - 1) * size: page * size]})
        return httpx.Response(500)


class _States:
    def __init__(self) -> None:
        self.kept: dict[str, dict[str, Any]] = {}

    async def put(self, state: str, payload: dict[str, Any], *, ttl_seconds: int) -> None:
        self.kept[state] = payload

    async def pop(self, state: str) -> dict[str, Any] | None:
        return self.kept.pop(state, None)


def _ops(monkeypatch: pytest.MonkeyPatch, github: _GitHub, user: str = "person-1", backend: Any = None) -> DelegatedToKdcubeOperations:
    monkeypatch.setattr(adapters_module.httpx, "AsyncClient", _mock_client(github))
    return DelegatedToKdcubeOperations(config=_config(), store=DelegatedToKdcubeStore(user_id=user, backend=backend or _MemoryBackend()))


async def _reach(ops: DelegatedToKdcubeOperations, account_id: str) -> dict[str, Any]:
    return await ops.reach(account_id=account_id, client_secret_resolver=_secret, refresh_lock=LocalRefreshLock())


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
    monkeypatch.setattr(github_module, "REACH_TIMEOUT_SECONDS", 0.3)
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
    monkeypatch.setattr(github_module, "SETUP_TIMEOUT_SECONDS", 0.2)
    ops = _ops(monkeypatch, _Slow(_GitHub([]), "/user/installations"))
    begun = time.monotonic()
    _, done, _ = await _sign_in(ops, then_setup=True)
    assert done["ok"] is True and done["setup_url"] == "" and time.monotonic() - begun < 1.5


@pytest.mark.asyncio
async def test_nobody_reads_the_reach_of_somebody_elses_account(monkeypatch):
    github = _GitHub([_installation(1, "person")], {1: []})
    account_id = await _connected(_ops(monkeypatch, github).store, _valid())
    for asked in (account_id, ""):
        answer = await _reach(_ops(monkeypatch, github, user="person-2"), asked)
        assert answer["ok"] is False and answer["error"] == "account_not_found"
    assert github.tokens == set(), "GitHub isn't asked"


async def _sign_in(ops: DelegatedToKdcubeOperations, **wishes: Any) -> tuple[dict[str, list[str]], dict[str, Any], dict[str, Any]]:
    states = _States()
    begun = await ops.start_oauth(
        {"provider_id": "github", "connector_app_id": "app", "claims": [CLAIM], **wishes},
        user_id="person-1", callback_url="https://board.example/callback", state_store=states, state_secret="state-secret",
    )
    asked = parse_qs(urlsplit(begun["authorize_url"]).query)
    done = await ops.complete_oauth(
        code="code", state=asked["state"][0], callback_url="https://board.example/callback", state_store=states,
        state_secret="state-secret", client_secret_resolver=_secret, refresh_lock=LocalRefreshLock(),
    )
    return asked, done, verify_state(asked["state"][0], "state-secret")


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
    _, done, state = await _sign_in(ops, **wishes)
    assert done["ok"] is True and done["account"]["account_id"], "the account is connected either way"
    assert done["setup_url"] == goes_on
    assert state.get("then_setup", False) is (wishes.get("then_setup") is True)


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
    assert GitHubAppAdapter().same_account_params("GitHub account") == {}, "a label is no name at GitHub"


@pytest.mark.asyncio
async def test_binding_leaves_the_shared_adapter_as_it_is():
    shared = GitHubAppAdapter()
    bound = shared.bind(provider=_config().provider("github"))
    assert (bound.app_slug, shared.app_slug) == ("example-kdcube", "")


@pytest.mark.asyncio
async def test_a_repository_the_person_may_only_read_says_so_in_both_answers(monkeypatch):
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
    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as client:
        coverage = await repository_coverage("ghu_1", ["person/seeds", "Person/Plan", "person/old"], client=client)
    assert [(row["state"], row.get("read_only")) for row in coverage["owners"][0]["repositories"]] == [
        ("covered", None), ("covered", True), ("covered", None)]


@pytest.mark.asyncio
async def test_past_the_last_page_that_is_read_a_repository_is_unknown_and_never_missing():
    many = [{"full_name": f"person/r{number}"} for number in range(1001)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(_GitHub([_installation(1, "person")], {1: many}))) as client:
        coverage = await repository_coverage("ghu_1", ["person/r0", "person/r1000"], client=client)
    assert [row["state"] for row in coverage["owners"][0]["repositories"]] == ["covered", "unknown"]
