# SPDX-License-Identifier: MIT
"""GitHub's second step: what a GitHub App may open for a person, and the way on to the page that installs it.

A sign-in with a GitHub App opens nothing by itself: the person also installs the App and picks the repositories. This is
the flow of this application around the sign-in, so it lives here. It uses the package's broker for the account's key and
the App's address, registers no adapter and changes nothing of the package: other applications of the process use it too.
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from connection_hub.delegated_to_kdcube.broker import DelegatedToKdcubeBroker
from connection_hub.delegated_to_kdcube.models import REASON_RECONNECT_REQUIRED
from connection_hub.delegated_to_kdcube.oauth import OAuthStateStore
from connection_hub.delegated_to_kdcube.providers.github import app_slug_for, install_url

LOGGER = logging.getLogger(__name__)

ADAPTER = "github.app"
GITHUB_API = "https://api.github.com"
GITHUB_WEB = "https://github.com"
API_VERSION = "2022-11-28"
PAGE_SIZE = 100
MAX_PAGES = 10
# Each of these two is for the whole: the account, the key, a second try and every page. Who wasn't read by then is told as unread.
REACH_TIMEOUT_SECONDS = 10.0
REACH_AT_ONCE = 5
# The sign-in's own window waits for it before it goes on.
SETUP_TIMEOUT_SECONDS = 5.0

THEN_SETUP = "then_setup"

# GitHub's documentation calls the right "Repository creation"; an installation names it with this key. Is it not given, then
# ``creates`` is missing and the page opens GitHub's own form, as it does without the right.
CREATION = "repository_creation"
NOT_ALLOWED = "creation_not_allowed"
NAME_REFUSED = "name_refused"
TRY_LATER = "try_later"
_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
_NO = {
    NOT_ALLOWED: "GitHub doesn't let this app create a repository there. Create it at GitHub.",
    NAME_REFUSED: "GitHub didn't take this name. Perhaps you have a repository with it already.",
    TRY_LATER: "GitHub takes no more for now. Try again in a few minutes.",
}

_KEYS: set[asyncio.Task[Any]] = set()


class AccessRefused(RuntimeError):
    """GitHub no longer takes this key, though its times still look valid: the person took the access away there."""


class ThenSetup(OAuthStateStore):
    """The store of a sign-in's state, which also keeps that its window goes on to the install page.

    It stands in the state that stays on the server, so it is used once, runs out with the sign-in and belongs to the
    person who began it. Nothing of it is in an address."""

    def __init__(self, inner: OAuthStateStore) -> None:
        self._inner = inner

    async def put(self, state: str, payload: Mapping[str, Any], *, ttl_seconds: int) -> None:
        await self._inner.put(state, {**payload, THEN_SETUP: True}, ttl_seconds=ttl_seconds)

    async def pop(self, state: str) -> dict[str, Any] | None:
        return await self._inner.pop(state)


def _github(config: Any, provider_id: str) -> Any:
    """The configured provider when it is a GitHub App, else None."""
    provider = config.provider(provider_id)
    return provider if provider is not None and str(getattr(provider, "adapter", "") or "") == ADAPTER else None


async def which_account(started: Mapping[str, Any], payload: Mapping[str, Any], *, config: Any, store: Any) -> dict[str, Any]:
    """The started sign-in, whose address makes GitHub ask for the account, or offer the one that is connected again."""
    started = dict(started)
    address = str(started.get("authorize_url") or "")
    provider_id = str(started.get("provider_id") or "")
    if not started.get("ok") or not address.startswith(f"{GITHUB_WEB}/") or _github(config, provider_id) is None:
        return started
    more: dict[str, str] = {}
    account_id = str(payload.get("account_id") or "").strip()
    if payload.get("choose_account") is True:
        more = {"prompt": "select_account"}
    elif account_id:
        again = await store.get_account(account_id)
        name = str(again.display_name or "") if again is not None and again.provider_id == provider_id else ""
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
            more = {"login": name}
    if more:
        parts = urlsplit(address)
        query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key not in more]
        started["authorize_url"] = urlunsplit(parts._replace(query=urlencode([*query, *more.items()])))
    return started


async def _page(client: httpx.AsyncClient, path: str, *, access_token: str, page: int) -> Any:
    try:
        response = await client.get(
            f"{GITHUB_API}{path}", params={"per_page": PAGE_SIZE, "page": page},
            headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {access_token}", "X-GitHub-Api-Version": API_VERSION},
        )
    except httpx.HTTPError as exc:
        raise RuntimeError("GitHub request failed") from exc
    if response.status_code == 401:
        raise AccessRefused("GitHub request failed: HTTP 401")
    if response.status_code >= 400:
        raise RuntimeError(f"GitHub request failed: HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise RuntimeError("GitHub returned a response that is not JSON") from exc


class NotCreated(RuntimeError):
    """GitHub said no, and nothing was made. ``code`` says which no."""

    def __init__(self, code: str) -> None:
        super().__init__(f"GitHub made no repository: {code}")
        self.code = code


async def _create(client: httpx.AsyncClient, name: str, *, access_token: str) -> dict[str, Any]:
    """One private, empty repository of the person the key belongs to. Asked once: a lost answer may have made it."""
    response = await client.post(
        f"{GITHUB_API}/user/repos", json={"name": name, "private": True},
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {access_token}", "X-GitHub-Api-Version": API_VERSION},
    )
    if response.status_code == 401:
        raise AccessRefused("GitHub request failed: HTTP 401")
    if response.status_code == 429 or (response.status_code == 403 and (
            "retry-after" in response.headers or response.headers.get("x-ratelimit-remaining") == "0")):
        raise NotCreated(TRY_LATER)   # GitHub's limit for calls says nothing of the app's rights
    if response.status_code in (403, 404):
        raise NotCreated(NOT_ALLOWED)
    if response.status_code == 422:
        raise NotCreated(NAME_REFUSED)
    if response.status_code != 201:
        raise RuntimeError(f"GitHub request failed: HTTP {response.status_code}")
    made = response.json()
    if not isinstance(made, Mapping) or not made.get("full_name") or made.get("private") is not True:
        raise RuntimeError("GitHub returned a repository that is none")
    return _repository(made)


async def _all(client: httpx.AsyncClient, path: str, *, access_token: str, field: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        data = await _page(client, path, access_token=access_token, page=page)
        batch = data.get(field) if isinstance(data, Mapping) else None
        if not isinstance(batch, list) or not all(isinstance(item, Mapping) for item in batch):
            raise RuntimeError("GitHub returned a list that is none")   # never the same as an empty one
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
    if not items and data.get("total_count") != 0:
        raise RuntimeError("GitHub returned an empty list and no zero beside it")   # only both together mean nothing
    return items


async def _installations(client: httpx.AsyncClient, access_token: str) -> list[dict[str, Any]]:
    return await _all(client, "/user/installations", access_token=access_token, field="installations")


def _in(seconds: float) -> float:
    return asyncio.get_running_loop().time() + seconds


def _repository(item: Mapping[str, Any]) -> dict[str, Any]:
    permissions = item.get("permissions")
    # GitHub says that this person may read it and not save there; without its word nothing is claimed
    read_only = isinstance(permissions, Mapping) and permissions.get("push") is False
    return {"name": str(item["full_name"]), "private": bool(item.get("private")), **({"read_only": True} if read_only else {})}


async def app_reach(access_token: str, *, app_slug: str, until: float | None = None, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Each owner that installed the App, as far as this person sees it, with the repositories it may open there.

    An owner whose repositories GitHub didn't tell carries ``unread``, one with more than were read ``more``: neither
    ever looks like an owner with nothing, or with no more than these.
    """
    until = _in(REACH_TIMEOUT_SECONDS) if until is None else until
    places = asyncio.Semaphore(REACH_AT_ONCE)

    async def _owner(http: httpx.AsyncClient, installation: Mapping[str, Any]) -> dict[str, Any]:
        account = installation.get("account")
        settings = str(installation.get("html_url") or "")
        rights = installation.get("permissions")
        owner: dict[str, Any] = {
            "owner": str(account.get("login") or "") if isinstance(account, Mapping) else "",
            "settings_url": settings if settings.startswith(f"{GITHUB_WEB}/") else "",
            "all": installation.get("repository_selection") == "all",
            **({"creates": True} if isinstance(rights, Mapping) and rights.get(CREATION) == "write" else {}),
            "repositories": [],
        }
        try:
            async with asyncio.timeout_at(until), places:
                raw = await _all(http, f"/user/installations/{int(installation['id'])}/repositories", access_token=access_token, field="repositories")
        except AccessRefused:
            raise
        except (RuntimeError, TimeoutError, KeyError, TypeError, ValueError):
            return {**owner, "unread": True}
        owner["repositories"] = [_repository(item) for item in raw if item.get("full_name")]
        return {**owner, "more": True} if len(raw) >= PAGE_SIZE * MAX_PAGES else owner

    async def _run(http: httpx.AsyncClient) -> dict[str, Any]:
        async with asyncio.timeout_at(until):
            installations = await _installations(http, access_token)
        owners = await asyncio.gather(*(_owner(http, one) for one in installations))
        return {"setup_url": install_url(app_slug), "owners": owners}

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=REACH_TIMEOUT_SECONDS) as http:
        return await _run(http)


class GitHubSetup:
    """GitHub's second step for one person: ``store`` holds the accounts of this person and of nobody else."""

    def __init__(self, *, config: Any, store: Any, client_secret_resolver: Callable[..., Any], refresh_lock: Any = None) -> None:
        self._config, self._store = config, store
        self._broker = DelegatedToKdcubeBroker(
            config=config, store=store, client_secret_resolver=client_secret_resolver, refresh_lock=refresh_lock,
        )

    async def _key(self, account: Any, until: float, *, renew: bool = False) -> tuple[str, str]:
        """The account's key, or the reason why there is none. Whoever asks waits no longer than ``until``, but a renewal that
        has begun is never cut off: GitHub ends the old key with it, and the new one has to be kept."""
        task = asyncio.create_task(self._ask_for_key(account, renew=renew))
        _KEYS.add(task)
        task.add_done_callback(lambda done: (_KEYS.discard(done), done.cancelled() or done.exception()))
        async with asyncio.timeout_at(until):
            return await asyncio.shield(task)

    async def _ask_for_key(self, account: Any, *, renew: bool) -> tuple[str, str]:
        verdict = await self._broker.ensure_claim(
            provider_id=account.provider_id, claim=account.claims[0], force_refresh=renew,
            connector_app_id=account.connector_app_id, account_id=account.account_id,
        )
        credential = verdict.credential.credential if verdict.ok and verdict.credential else None
        key = str(credential.get("access_token") or "") if credential else ""
        return key, "" if key else str(verdict.error or REASON_RECONNECT_REQUIRED)

    async def reach(self, account_id: str) -> dict[str, Any]:
        """What the App may open with one account of this person. Names only, never a credential."""
        until = _in(REACH_TIMEOUT_SECONDS)
        try:
            async with asyncio.timeout_at(until):
                account = await self._store.get_account(account_id) if account_id else None
        except TimeoutError:
            return {"ok": False, "error": "account_unread", "retryable": True, "status": 503, "message": "This took too long. Try again."}
        if account is None:
            return {"ok": False, "error": "account_not_found", "message": "This account is no longer connected.", "status": 404}
        provider = _github(self._config, account.provider_id)
        if provider is None or not account.claims:
            return {"ok": False, "error": "reach_not_available", "message": "This service can't be asked for it.", "status": 409}
        for renew in (False, True):
            # A key GitHub refuses although its times look valid is renewed once. Is it refused then too, the person connects again.
            try:
                key, missing = await self._key(account, until, renew=renew)
                if not key:
                    return {"ok": False, "error": missing, "message": "Connect this account again.", "status": 409}
                reached = await app_reach(key, app_slug=app_slug_for(provider), until=until)
                return {"ok": True, "account_id": account.account_id, "login": account.display_name, **reached}
            except AccessRefused:
                continue
            except Exception as exc:  # noqa: BLE001 - the provider's own text can name internals
                LOGGER.warning("[connection-hub.github_setup] reach unread error=%s", type(exc).__name__)
                return {"ok": False, "error": "provider_unreachable", "retryable": True, "status": 503,
                        "message": "GitHub didn't answer. Try again."}
        return {"ok": False, "error": REASON_RECONNECT_REQUIRED, "message": "Connect this account again.", "status": 409}

    async def create(self, account_id: str, name: str) -> dict[str, Any]:
        """A new private, empty repository in the person's own GitHub account, at their press. The App reaches what it made."""
        if not _NAME.fullmatch(name) or name in (".", ".."):
            return {"ok": False, "error": "name_invalid", "message": "Use letters, numbers, dots, dashes and underscores.", "status": 400}
        until = _in(REACH_TIMEOUT_SECONDS)
        asked = False
        try:
            async with asyncio.timeout_at(until):
                account = await self._store.get_account(account_id) if account_id else None
            if account is None:
                return {"ok": False, "error": "account_not_found", "message": "This account is no longer connected.", "status": 404}
            if _github(self._config, account.provider_id) is None or not account.claims:
                return {"ok": False, "error": "create_not_available", "message": "This service can't be asked for it.", "status": 409}
            for renew in (False, True):
                key, missing = await self._key(account, until, renew=renew)
                if not key:
                    return {"ok": False, "error": missing, "message": "Connect this account again.", "status": 409}
                try:
                    async with asyncio.timeout_at(until), httpx.AsyncClient(timeout=REACH_TIMEOUT_SECONDS) as client:
                        asked = True
                        return {"ok": True, "account_id": account.account_id, "repository": await _create(client, name, access_token=key)}
                except AccessRefused:   # refused at the door: nothing was made, so it may be asked with a renewed key
                    asked = False
        except NotCreated as no:
            return {"ok": False, "error": no.code, "message": _NO[no.code], "status": 409}
        except Exception as exc:  # noqa: BLE001 - the provider's own text can name internals
            LOGGER.warning("[connection-hub.github_setup] repository not created error=%s", type(exc).__name__)
            if asked:
                return {"ok": False, "error": "outcome_unknown", "status": 503,
                        "message": "GitHub didn't answer. The repository may be there already: look before you try again."}
            return {"ok": False, "error": "provider_unreachable", "status": 503, "message": "GitHub didn't answer. Try again."}
        return {"ok": False, "error": REASON_RECONNECT_REQUIRED, "message": "Connect this account again.", "status": 409}

    async def next_page(self, state: Mapping[str, Any], account_id: str) -> str:
        """Where the sign-in's window goes on: GitHub's install page, when the person asked for it with this sign-in and the
        App is installed nowhere they can see; else empty. The address comes from the settings. The account is connected by
        now, so whatever goes wrong here only leaves the person where a sign-in ends anyway."""
        if state.get(THEN_SETUP) is not True or not account_id:
            return ""
        until = _in(SETUP_TIMEOUT_SECONDS)
        try:
            async with asyncio.timeout_at(until):
                account = await self._store.get_account(account_id)
            provider = _github(self._config, account.provider_id) if account is not None else None
            page = install_url(app_slug_for(provider)) if provider is not None else ""
            if not page or not account.claims:
                return ""
            key, _ = await self._key(account, until)
            if not key:
                return ""
            async with asyncio.timeout_at(until), httpx.AsyncClient(timeout=SETUP_TIMEOUT_SECONDS) as client:
                return "" if await _installations(client, key) else page
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("[connection-hub.github_setup] setup page unread error=%s", type(exc).__name__)
            return ""


__all__ = ["AccessRefused", "GitHubSetup", "ThenSetup", "app_reach", "which_account"]
