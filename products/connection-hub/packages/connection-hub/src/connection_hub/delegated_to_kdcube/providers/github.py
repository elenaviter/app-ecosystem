# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""GitHub App user-token adapter registration for delegated to KDCube.

A person connects GitHub by authorizing the deployment's GitHub App. The App
acts for that person with a user access token (8 hours) and a refresh token
(6 months) that GitHub rotates on every refresh. What the token can reach is
the intersection of what the person can reach and what the App was installed
on, with the App's permissions: GitHub App authorization takes no scopes.

Besides the adapter, this module reads the person's App installations so a
caller can say, per repository, whether the App covers it (``covered``), is
installed on its owner but not on it (``missing``), is not installed on its
owner (``not_installed``), or could not be read (``unknown``), with the link
that installs it. Provider config (``adapter_config``): ``app_slug`` names
the App for install links.
"""

from __future__ import annotations

import asyncio
import copy
import re
import time
from typing import Any, Mapping

import httpx

from connection_hub.delegated_to_kdcube.adapters import (
    AccessRefused,
    DelegatedToKdcubeAdapter,
    adapter,
)
from connection_hub.delegated_to_kdcube.models import as_dict, as_str

GITHUB_WEB = "https://github.com"
GITHUB_API = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
PAGE_SIZE = 100
MAX_PAGES = 10
# A person waits for the disconnect that asks for this.
END_ACCESS_TIMEOUT_SECONDS = 5.0
# Each of these two is for the whole, not for a single request. Who wasn't read by then is told as unread.
REACH_TIMEOUT_SECONDS = 10.0
REACH_AT_ONCE = 5
# The sign-in's own window waits for it before it goes on.
SETUP_TIMEOUT_SECONDS = 5.0

REPOSITORY_COVERED = "covered"
REPOSITORY_MISSING = "missing"
REPOSITORY_NOT_INSTALLED = "not_installed"
REPOSITORY_UNKNOWN = "unknown"


def _api_headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }


async def _get_json(client: httpx.AsyncClient, url: str, *, access_token: str, params: Mapping[str, Any] | None = None) -> Any:
    try:
        response = await client.get(url, headers=_api_headers(access_token), params=dict(params or {}))
    except httpx.HTTPError as exc:
        raise RuntimeError(f"GitHub request failed: {exc}") from exc
    if response.status_code == 401:
        raise AccessRefused("GitHub request failed: HTTP 401")
    if response.status_code >= 400:
        raise RuntimeError(f"GitHub request failed: HTTP {response.status_code}")
    try:
        return response.json()
    except Exception as exc:
        raise RuntimeError("GitHub returned a response that is not JSON") from exc


async def _paged(client: httpx.AsyncClient, url: str, *, access_token: str, field: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        data = await _get_json(client, url, access_token=access_token, params={"per_page": PAGE_SIZE, "page": page})
        batch = [item for item in (as_dict(data).get(field) or []) if isinstance(item, Mapping)]
        items.extend(dict(item) for item in batch)
        if len(batch) < PAGE_SIZE:
            break
    return items


def install_url(app_slug: str, *, target_id: int | str | None = None) -> str:
    """The page that installs the App; with ``target_id`` it opens on that owner."""

    slug = as_str(app_slug)
    if not slug:
        return ""
    url = f"{GITHUB_WEB}/apps/{slug}/installations/new"
    target = as_str(target_id)
    return f"{url}/permissions?target_id={target}" if target else url


async def list_user_installations(access_token: str, *, client: httpx.AsyncClient | None = None) -> list[dict[str, Any]]:
    """The App's installations this person can reach: owner, selection and settings link."""

    async def _run(http: httpx.AsyncClient) -> list[dict[str, Any]]:
        raw = await _paged(http, f"{GITHUB_API}/user/installations", access_token=access_token, field="installations")
        out = []
        for item in raw:
            account = as_dict(item.get("account"))
            out.append(
                {
                    "installation_id": item.get("id"),
                    "owner": as_str(account.get("login")),
                    "owner_id": account.get("id"),
                    "owner_type": as_str(account.get("type")),
                    "repository_selection": as_str(item.get("repository_selection")),
                    "settings_url": as_str(item.get("html_url")),
                }
            )
        return out

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=30.0) as http:
        return await _run(http)


def _read_only(item: Mapping[str, Any]) -> bool:
    """GitHub says that this person may read the repository and not save there; without its word nothing is claimed."""

    permissions = item.get("permissions")
    return isinstance(permissions, Mapping) and permissions.get("push") is False


async def _installation_repositories(access_token: str, installation_id: int | str, *, client: httpx.AsyncClient) -> list[dict[str, Any]]:
    raw = await _paged(
        client,
        f"{GITHUB_API}/user/installations/{installation_id}/repositories",
        access_token=access_token,
        field="repositories",
    )
    return [item for item in raw if as_str(item.get("full_name"))]


def _split_repository(repository: str) -> tuple[str, str]:
    owner, _, name = as_str(repository).strip("/").partition("/")
    return owner, name


async def repository_coverage(
    access_token: str,
    repositories: list[str],
    *,
    app_slug: str = "",
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Per owner: installed, install link, and each repository's coverage state."""

    wanted: dict[str, list[str]] = {}
    for repository in repositories:
        owner, name = _split_repository(repository)
        if owner and name:
            wanted.setdefault(owner.lower(), []).append(f"{owner}/{name}")

    async def _run(http: httpx.AsyncClient) -> dict[str, Any]:
        try:
            installations = await list_user_installations(access_token, client=http)
        except RuntimeError as exc:
            return {
                "owners": [
                    {
                        "owner": _split_repository(repos[0])[0],
                        "installed": None,
                        "install_url": install_url(app_slug),
                        "repositories": [{"repository": repo, "state": REPOSITORY_UNKNOWN} for repo in repos],
                    }
                    for repos in wanted.values()
                ],
                "error": str(exc),
            }
        by_owner = {item["owner"].lower(): item for item in installations if item.get("owner")}
        owners = []
        for key, repos in wanted.items():
            installation = by_owner.get(key)
            owner = _split_repository(repos[0])[0]
            if installation is None:
                owners.append(
                    {
                        "owner": owner,
                        "installed": False,
                        "install_url": install_url(app_slug),
                        "repositories": [{"repository": repo, "state": REPOSITORY_NOT_INSTALLED} for repo in repos],
                    }
                )
                continue
            try:
                raw = await _installation_repositories(access_token, installation["installation_id"], client=http)
                covered = {as_str(item.get("full_name")).lower(): item for item in raw}
                # Past the last page that is read, a repository that wasn't seen isn't missing: nobody knows.
                unseen = REPOSITORY_UNKNOWN if len(raw) >= PAGE_SIZE * MAX_PAGES else REPOSITORY_MISSING
                states = []
                for repo in repos:
                    item = covered.get(repo.lower())
                    state = {"repository": repo, "state": unseen if item is None else REPOSITORY_COVERED}
                    states.append({**state, "read_only": True} if item is not None and _read_only(item) else state)
            except RuntimeError:
                states = [{"repository": repo, "state": REPOSITORY_UNKNOWN} for repo in repos]
            owners.append(
                {
                    "owner": owner,
                    "installed": True,
                    # Adding a repository to an existing installation is done on its settings page.
                    "install_url": installation.get("settings_url")
                    or install_url(app_slug, target_id=installation.get("owner_id")),
                    "repositories": states,
                }
            )
        return {"owners": owners}

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=30.0) as http:
        return await _run(http)


def _settings_page(url: str) -> str:
    return url if url.startswith(f"{GITHUB_WEB}/") else ""


async def app_reach(access_token: str, *, app_slug: str, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Each owner that installed the App, as far as this person sees it, with the repositories it may open there.

    An owner whose repositories GitHub didn't tell carries ``unread``, one with more than were read ``more``: neither
    ever looks like an owner with nothing, or with no more than these.
    """

    until = asyncio.get_running_loop().time() + REACH_TIMEOUT_SECONDS
    places = asyncio.Semaphore(REACH_AT_ONCE)

    async def _owner(http: httpx.AsyncClient, installation: Mapping[str, Any]) -> dict[str, Any]:
        owner: dict[str, Any] = {
            "owner": installation["owner"],
            "settings_url": _settings_page(installation["settings_url"]),
            "all": installation["repository_selection"] == "all",
            "repositories": [],
        }
        try:
            async with asyncio.timeout_at(until), places:
                raw = await _installation_repositories(access_token, installation["installation_id"], client=http)
        except AccessRefused:
            raise
        except (RuntimeError, TimeoutError):
            return {**owner, "unread": True}
        owner["repositories"] = [
            {"name": as_str(item.get("full_name")), "private": bool(item.get("private")), **({"read_only": True} if _read_only(item) else {})}
            for item in raw
        ]
        return {**owner, "more": True} if len(raw) >= PAGE_SIZE * MAX_PAGES else owner

    async def _run(http: httpx.AsyncClient) -> dict[str, Any]:
        async with asyncio.timeout_at(until):
            installations = await list_user_installations(access_token, client=http)
        owners = await asyncio.gather(*(_owner(http, one) for one in installations))
        return {"setup_url": install_url(app_slug), "owners": owners}

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=REACH_TIMEOUT_SECONDS) as http:
        return await _run(http)


@adapter("github.app")
class GitHubAppAdapter(DelegatedToKdcubeAdapter):
    label = "GitHub"
    kind = "oauth2"
    authorize_url = f"{GITHUB_WEB}/login/oauth/authorize"
    token_url = f"{GITHUB_WEB}/login/oauth/access_token"
    access_settings_url = f"{GITHUB_WEB}/settings/apps/authorizations"
    app_slug = ""

    def bind(self, *, provider: Any = None, connector_app: Any = None) -> "GitHubAppAdapter":
        del connector_app
        bound = copy.copy(self)
        bound.app_slug = app_slug_for(provider)
        return bound

    def choose_account_params(self) -> dict[str, Any]:
        return {"prompt": "select_account"}

    def same_account_params(self, account_name: str) -> dict[str, Any]:
        return {"login": account_name} if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", account_name) else {}

    async def reach(self, *, access_token: str) -> dict[str, Any]:
        return await app_reach(access_token, app_slug=self.app_slug)

    async def setup_page(self, *, access_token: str) -> str:
        page = install_url(self.app_slug)
        if not page:
            return ""
        async with asyncio.timeout(SETUP_TIMEOUT_SECONDS), httpx.AsyncClient(timeout=SETUP_TIMEOUT_SECONDS) as client:
            return "" if await list_user_installations(access_token, client=client) else page

    async def end_access(self, credential: dict[str, Any], *, client_id: str, client_secret: str) -> bool:
        """End the user access token at GitHub; a refresh has already ended each older one.

        Only this token, not the person's whole authorization of the App: the
        same person may have connected the App elsewhere too. An answer other
        than 204 can mean that the token had already ended, so GitHub is then
        asked whether it still accepts the token.
        """
        access_token = as_str(credential.get("access_token"))
        if not access_token:
            return True
        async with httpx.AsyncClient(timeout=END_ACCESS_TIMEOUT_SECONDS) as client:
            if client_id and client_secret:
                response = await client.request(
                    "DELETE",
                    f"{GITHUB_API}/applications/{client_id}/token",
                    auth=(client_id, client_secret),
                    headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": GITHUB_API_VERSION},
                    json={"access_token": access_token},
                )
                if response.status_code == 204:
                    return True
            check = await client.get(f"{GITHUB_API}/user", headers=_api_headers(access_token))
        return check.status_code == 401

    def provider_scopes_for_claims(self, claims: list[str], claim_map: dict[str, Any]) -> list[str]:
        # A GitHub App's reach is its installation and permissions, not scopes.
        del claims, claim_map
        return []

    def token_request_headers(self) -> dict[str, str]:
        # Without Accept, GitHub answers form-encoded.
        return {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}

    def extract_token(self, raw: dict[str, Any]) -> dict[str, Any]:
        data = dict(raw or {})
        # GitHub answers a refused exchange or refresh with 200 and an error field.
        if data.get("error"):
            raise RuntimeError(f"GitHub OAuth error: {as_str(data.get('error'))}")
        if "refresh_token_expires_in" in data and "refresh_token_expires_at" not in data:
            try:
                data["refresh_token_expires_at"] = int(time.time()) + int(data["refresh_token_expires_in"])
            except Exception:
                pass
        return data

    def credential_refreshable(self, credential: dict[str, Any]) -> bool:
        if not super().credential_refreshable(credential):
            return False
        try:
            refresh_expires_at = int(credential.get("refresh_token_expires_at") or 0)
        except Exception:
            refresh_expires_at = 0
        return not refresh_expires_at or refresh_expires_at > int(time.time())

    async def fetch_profile(self, *, access_token: str, token: dict[str, Any] | None = None) -> dict[str, Any]:
        del token
        async with httpx.AsyncClient(timeout=30.0) as client:
            data = as_dict(await _get_json(client, f"{GITHUB_API}/user", access_token=access_token))
        login = as_str(data.get("login"))
        return {
            "external_subject": as_str(data.get("id")),
            "email": as_str(data.get("email")),
            "display_name": login or as_str(data.get("name")) or "GitHub account",
            "login": login,
            "workspace": "",
        }

    async def normalize_profile(self, credential: dict[str, Any]) -> dict[str, Any]:
        return {
            "external_subject": as_str(credential.get("external_subject") or credential.get("user_id")),
            "email": as_str(credential.get("email")),
            "display_name": as_str(credential.get("login")),
            "workspace": "",
        }


def app_slug_for(provider: Any) -> str:
    """The App slug from the provider's ``adapter_config``."""

    return as_str(as_dict(getattr(provider, "adapter_config", None)).get("app_slug"))


__all__ = [
    "GitHubAppAdapter",
    "REPOSITORY_COVERED",
    "REPOSITORY_MISSING",
    "REPOSITORY_NOT_INSTALLED",
    "REPOSITORY_UNKNOWN",
    "app_reach",
    "app_slug_for",
    "install_url",
    "list_user_installations",
    "repository_coverage",
]
