"""The agent's GitHub access through its owner's GitHub key (W371).

An agent pushes, pulls and opens pull requests as its owner: Connection Hub
holds the owner's GitHub connection (the deployment's GitHub App) and, for
an agent that attends the project, issues the owner's short-lived user token
for one repository on the project card. Nothing here stores it:

- ``pb worker git-credential`` is git's credential helper for github.com.
  git asks it per operation; it answers ``x-access-token`` and the token and
  forgets it. The clone's repository-local config names it
  (``credential.https://github.com.helper``, with ``useHttpPath`` so git
  says which repository).
- ``pb worker gh -- <args>`` runs gh with ``GH_TOKEN`` for that one command.

The token is asked of Connection Hub's ``project_agent_github_token_issue``
with this session's own Card bearer, resolved from the native store in this
process and never printed. Connection Hub asks the board whether the agent
attends and the repository is on the card; this side also refuses a host
other than github.com or a repository not on the card it holds.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, Mapping
from urllib.parse import urlsplit

CONNECTION_HUB_BUNDLE_ID = "connection-hub@1-0"
ISSUE_OPERATION = "project_agent_github_token_issue"
# The Card bearer rides its own header, never Authorization: the platform
# checks every application operation called with a delegated Authorization
# bearer against the Card's selected operations, and no Card can select this
# route; Connection Hub authenticates the Card for identity itself (the first
# real push, 2026-09-28).
CARD_BEARER_HEADER = "X-Connection-Hub-Card-Bearer"
GITHUB_HOST = "github.com"
GIT_USERNAME = "x-access-token"
_REPOSITORY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
# The SSH host alias earlier versions of add-a-worker-host wrote for a
# repository's deploy key (`Host github-<alias>` with `HostName github.com`).
# An old clone's origin on it still names a GitHub repository, so the key is
# asked for that repository; nothing is ever sent over the alias (W416, W1098).
_GITHUB_SSH_ALIAS = re.compile(r"^github-[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
# The URL schemes git runs over SSH; the `github-<alias>` host counts only in these and the scp form.
SSH_SCHEMES = frozenset({"ssh", "git+ssh"})


def _github_host(host: str) -> bool:
    """github.com itself, or the procedure's own `github-<alias>` SSH alias."""

    name = host.lower()
    return name == GITHUB_HOST or bool(_GITHUB_SSH_ALIAS.fullmatch(name))

Post = Callable[[str, Mapping[str, Any], str], Awaitable[tuple[int, Any]]]


# Where gh is installed when the process PATH does not say: a relay service
# (launchd, systemd) runs with /usr/bin:/bin:/usr/sbin:/sbin, and Homebrew puts
# gh in /opt/homebrew/bin (W371 line 5, 2026-09-28 17:18Z).
GH_LOCATIONS = (
    "/opt/homebrew/bin/gh",
    "/usr/local/bin/gh",
    "~/.local/bin/gh",
    "/home/linuxbrew/.linuxbrew/bin/gh",
    "/usr/bin/gh",
    "/snap/bin/gh",
)


def _is_script(path: str) -> bool:
    """Whether an executable is a script (``#!``): a wrapper, not gh itself."""

    try:
        with open(path, "rb") as handle:
            return handle.read(2) == b"#!"
    except OSError:
        return True


def find_gh(*, locations: tuple[str, ...] = GH_LOCATIONS) -> str:
    """The absolute path of the real gh binary, or empty when none (W762).

    Never PATH, and never a script: a host may put a gh wrapper first on PATH
    that swaps ``GH_TOKEN`` for a host-saved account (dev-main's
    ``~/.local/bin/gh``, 2026-10-12), and the Card's key must reach gh itself.
    """

    for location in locations:
        candidate = os.path.realpath(os.path.expanduser(location))
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK) and not _is_script(candidate):
            return candidate
    return ""


class GitHubKeyRefused(Exception):
    """A named refusal: no token, and the reason to show.

    ``availability`` marks a failure to reach an answer (Connection Hub down,
    a 5xx, a timeout) apart from a refusal (not_attending, card_denies,
    github_not_linked...). Neither falls back to another credential (W416).
    """

    def __init__(self, code: str, message: str, *, availability: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.availability = availability


_AVAILABILITY_STATUSES = frozenset({408, 429})


def classify_failure(exc: BaseException) -> tuple[str, bool]:
    """(code, availability) of a failed issue: only availability may fall back."""

    if isinstance(exc, GitHubKeyRefused):
        return exc.code, exc.availability
    try:
        from connection_hub.caller.errors import CredentialError, UpstreamError
    except ImportError:  # pragma: no cover - the caller package ships with pb
        CredentialError = UpstreamError = ()  # type: ignore[assignment,misc]
    if UpstreamError and isinstance(exc, UpstreamError):
        return str(getattr(exc, "code", "") or "connection_hub_unreachable"), True
    if CredentialError and isinstance(exc, CredentialError):
        return str(getattr(exc, "code", "") or "card_credential_refused"), False
    if isinstance(exc, (TimeoutError, ConnectionError)) or type(exc).__module__.startswith("aiohttp"):
        return "connection_hub_unreachable", True
    return str(getattr(exc, "code", "") or type(exc).__name__), False


@dataclass(frozen=True)
class GitHubToken:
    token: str
    expires_at: int
    login: str
    commit_email: str
    repository: str

    def __repr__(self) -> str:  # never the token
        return f"GitHubToken(repository={self.repository!r}, login={self.login!r}, expires_at={self.expires_at})"


def repository_name(value: str) -> str:
    """``owner/name`` from owner/name, a github.com URL or an SSH remote; empty otherwise.

    An SSH remote may name github.com or the procedure's `github-<alias>`
    host alias (W416): ``git@github.com:o/r.git``, ``github-x:o/r.git``,
    ``git@github-x:o/r.git`` and ``ssh://git@github-x/o/r.git``. Any other
    host is not a GitHub repository. The name only selects which card
    repository's key is asked for: the key is still issued only for a
    repository on the project card, and only gh or git over HTTPS to
    github.com ever receives it.
    """

    text = str(value or "").strip()
    if "://" in text:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        if parts.scheme.lower() in SSH_SCHEMES:
            if not _github_host(host):
                return ""
        elif host != GITHUB_HOST:
            return ""
        text = parts.path
    elif text.startswith(("/", ".", "~")):
        # A local path, never a GitHub repository.
        return ""
    elif ":" in text:
        # scp-like SSH: [user@]host:owner/name(.git)
        host, _, path = text.partition(":")
        user, at, bare_host = host.rpartition("@")
        if at and user != "git":
            return ""
        if not _github_host(bare_host if at else host):
            return ""
        text = path
    text = text.strip("/")
    if text.lower().endswith(".git"):
        text = text[:-4]
    return text if _REPOSITORY.fullmatch(text) else ""


def card_repositories(rows: Iterable[Mapping[str, Any]]) -> set[str]:
    """The github.com repositories on the project card, lower-cased for comparison."""

    names = set()
    for row in rows or ():
        name = repository_name(str(row.get("url") or ""))
        if name:
            names.add(name.lower())
    return names


def issue_url(endpoint: str, tenant: str, platform_project: str, bundle_id: str = CONNECTION_HUB_BUNDLE_ID) -> str:
    """Connection Hub's issue route on the platform the board endpoint names."""

    parts = urlsplit(endpoint)
    return (
        f"{parts.scheme}://{parts.netloc}/api/integrations/bundles/"
        f"{tenant}/{platform_project}/{bundle_id}/public/{ISSUE_OPERATION}"
    )


async def issue_token(*, post: Post, url: str, bearer: str, project_ref: str, repository: str) -> GitHubToken:
    """Ask Connection Hub for the owner's token for one repository; refusals are named."""

    status, body = await post(url, {"data": {"project_ref": project_ref, "repository": repository}}, bearer)
    result = body.get(ISSUE_OPERATION, body) if isinstance(body, Mapping) else {}
    if not isinstance(result, Mapping):
        result = {}
    if status == 404:
        # The route has shipped since W371; a 404 now means Connection Hub is not loaded or not reachable (a
        # platform restart, the public address down), so it is an availability failure the caller retries.
        raise GitHubKeyRefused(
            "github_key_route_missing",
            "Connection Hub did not answer the GitHub key route (HTTP 404). The platform may be restarting or "
            "its public address may be down; retry in a minute.",
            availability=True,
        )
    if status in (401, 403) and not result.get("error"):
        raise GitHubKeyRefused("github_key_card_refused", "Connection Hub refused this agent's Card.")
    if status >= 500 or status in _AVAILABILITY_STATUSES:
        raise GitHubKeyRefused(
            f"http_{status}", f"Connection Hub did not answer (HTTP {status}).", availability=True
        )
    if result.get("ok") is not True or not str(result.get("token") or ""):
        code = str(result.get("error") or f"http_{status}")
        # Connection Hub names its own availability failures (a store, the
        # project host or the provider unreachable) with an "unavailable" code.
        unavailable = code.endswith("_unavailable") or int(result.get("status") or 0) == 503
        raise GitHubKeyRefused(code, str(result.get("message") or code), availability=unavailable)
    return GitHubToken(
        token=str(result["token"]),
        expires_at=int(result.get("expires_at") or 0),
        login=str(result.get("login") or ""),
        commit_email=str(result.get("commit_email") or ""),
        repository=str(result.get("repository") or repository),
    )


# -- git's credential helper protocol ----------------------------------------


def parse_credential_request(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in str(text or "").splitlines():
        if not line.strip():
            break
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value
    return fields


def credential_repository(fields: Mapping[str, str], on_card: set[str]) -> str:
    """The repository git asks for, when this helper may answer it; else a refusal."""

    if fields.get("protocol") != "https" or (fields.get("host") or "").lower() != GITHUB_HOST:
        raise GitHubKeyRefused("github_key_host_refused", "The GitHub key answers only https://github.com.")
    repository = repository_name(fields.get("path") or "")
    if not repository:
        raise GitHubKeyRefused(
            "github_key_path_missing",
            "git did not name the repository; set credential.useHttpPath true for github.com in this clone.",
        )
    if repository.lower() not in on_card:
        raise GitHubKeyRefused(
            "repository_not_on_card", f"{repository} is not on the project card; the GitHub key serves only those."
        )
    return repository


def credential_answer(token: GitHubToken) -> str:
    lines = [f"username={GIT_USERNAME}", f"password={token.token}"]
    if token.expires_at:
        lines.append(f"password_expiry_utc={token.expires_at}")
    return "\n".join(lines) + "\n"


def helper_command(runtime_kind: str, runtime_session_id: str) -> str:
    """The helper line a clone's config names: this session's own pb, no secret."""

    return "!pb worker git-credential " + " ".join(
        shlex.quote(part)
        for part in ("--runtime-kind", runtime_kind, "--runtime-session-id", runtime_session_id)
    )


# W762: the Card's account and project, stamped next to the Card email in each
# clone's own config. Non-secret metadata for the host's safety net; never
# proof on its own (the key's GitHub login is checked before push and gh).
STAMP_ACCOUNT_KEY = "pb.githubAccount"
STAMP_PROJECT_KEY = "pb.projectRef"


def clone_config(
    helper: str, *, name: str = "", email: str = "", account: str = "", project_ref: str = ""
) -> list[list[str]]:
    """``git config`` argument lists that make a clone use the GitHub key.

    The empty helper first clears any helper inherited from global config
    (a keychain would otherwise answer with another account) for github.com.
    With the Card's ``account`` and ``project_ref`` the clone is stamped (W762).
    """

    steps = [
        ["config", "--replace-all", "credential.https://github.com.helper", ""],
        ["config", "--add", "credential.https://github.com.helper", helper],
        ["config", "credential.https://github.com.useHttpPath", "true"],
    ]
    if name:
        steps.append(["config", "user.name", name])
    if email:
        steps.append(["config", "user.email", email])
    if account and project_ref:
        steps.append(["config", STAMP_ACCOUNT_KEY, account])
        steps.append(["config", STAMP_PROJECT_KEY, project_ref])
    return steps


GITHUB_USER_URL = "https://api.github.com/user"
Get = Callable[[str, str], Awaitable[tuple[int, Any]]]


async def _get_user(url: str, token: str) -> tuple[int, Any]:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=20)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers=headers) as reply:
            try:
                body = await reply.json(content_type=None)
            except (aiohttp.ContentTypeError, ValueError):
                body = {}
            return reply.status, body


async def verified_login(token: GitHubToken, *, get: Get | None = None) -> str:
    """The GitHub login the issued token really acts as, checked against the Card (W762).

    Connection Hub's ``login`` is the connected account's stored name, not a
    fresh GitHub answer, so the token itself is asked (``GET /user``, which a
    GitHub App user access token supports). Any other answer refuses: an
    unverifiable token never passes.
    """

    try:
        status, body = await (get or _get_user)(GITHUB_USER_URL, token.token)
    except Exception as exc:  # noqa: BLE001 - named, never the token
        raise GitHubKeyRefused(
            "card_account_unverified", "GitHub could not be asked which account the key acts as.", availability=True
        ) from exc
    actual = str(body.get("login") or "") if isinstance(body, Mapping) and status == 200 else ""
    if not actual:
        raise GitHubKeyRefused(
            "card_account_unverified",
            f"GitHub did not confirm which account the key acts as (HTTP {status}); nothing was done.",
            availability=status >= 500,
        )
    if not token.login or actual.lower() != token.login.lower():
        raise GitHubKeyRefused(
            "card_account_mismatch",
            f"The key acts as {actual}, but the Card names {token.login or 'no account'}: "
            "ask the operator to reconnect GitHub on the Card in Connection Hub.",
        )
    return actual


def gh_repository(args: list[str], origin_url: str) -> str:
    """The repository a gh command acts on: its -R/--repo, else the clone's origin."""

    for index, arg in enumerate(args):
        if arg in ("-R", "--repo") and index + 1 < len(args):
            return repository_name(args[index + 1])
        if arg.startswith("--repo="):
            return repository_name(arg.split("=", 1)[1])
    return repository_name(origin_url)


def gh_forwarded_args(args: list[str]) -> list[str]:
    """gh's arguments as gh receives them (W416).

    `gh api` has no -R/--repo flag and refuses one, so for `api` the flag
    only selects which repository's key is issued and is not forwarded.
    Every other gh command takes -R itself and keeps it.
    """

    if not args or args[0] != "api":
        return list(args)
    forwarded: list[str] = []
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
            continue
        if arg in ("-R", "--repo") and index + 1 < len(args):
            skip = True
            continue
        if arg.startswith("--repo="):
            continue
        forwarded.append(arg)
    return forwarded


__all__ = [
    "CARD_BEARER_HEADER",
    "classify_failure",
    "GH_LOCATIONS",
    "find_gh",
    "CONNECTION_HUB_BUNDLE_ID",
    "GIT_USERNAME",
    "GITHUB_USER_URL",
    "STAMP_ACCOUNT_KEY",
    "STAMP_PROJECT_KEY",
    "GitHubKeyRefused",
    "GitHubToken",
    "ISSUE_OPERATION",
    "card_repositories",
    "clone_config",
    "credential_answer",
    "credential_repository",
    "gh_forwarded_args",
    "gh_repository",
    "helper_command",
    "issue_token",
    "issue_url",
    "parse_credential_request",
    "repository_name",
    "verified_login",
]
