"""Which Codex account home an agent runs under, chosen by its account email (W1177).

The operator, 6 Dec 2026 (about 20:44Z, on W1177): "what IS really needed is the ability to control (resume, start,
stop) agents on the machines. of any kind supported (codexes and claudes). and by giving the actuall account names so
to respect the claude config dir and and ability to run for any of the available on the machine subscription (user
enter email)".

Codex keeps one login (``auth.json``), one config and one set of sessions per home folder, the one ``CODEX_HOME``
names (``~/.codex`` by default). This module is the Codex counterpart of ``claude_profile``: a person names an account
by its email, and the machine's relay starts Codex with ``CODEX_HOME`` set to the home this machine already has for
that account. A home is only ever chosen from what the machine lists, never built from the email:

1. the registry ``~/.codex-accounts/registry.json`` (the same shape as Claude's: ``{account_id: {email, config_dir}}``);
2. a folder under ``~/.codex-accounts/`` whose name is the normalized email;
3. the default ``~/.codex``, when its own login is that email.

Nothing here reads, copies, prints or returns a credential: only the public claims of the login's ID token (account
id, email, organization), through the client's existing ``_codex_account``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..contract.errors import DomainError
from .runtime_account import _codex_account, _read_json_object
from .claude_profile import _EMAIL

PROFILE_ROOT_NAME = ".codex-accounts"
REGISTRY_NAME = "registry.json"
DEFAULT_HOME_NAME = ".codex"
HOME_ENV = "CODEX_HOME"
AUTH_FILE = "auth.json"


def _home(home: str | Path | None) -> Path:
    return Path(os.path.abspath(Path(home).expanduser() if home is not None else Path.home()))


def profile_root(home: str | Path | None = None) -> Path:
    return _home(home) / PROFILE_ROOT_NAME


def normalize_email(value: Any) -> str:
    """The account email as the board and the folder name carry it: lower case, one plain address, or a refusal."""

    email = str(value or "").strip().lower()
    if not email or len(email) > 254 or not _EMAIL.match(email) or ".." in email or email.startswith("."):
        raise DomainError(
            "work_codex_profile_email_invalid",
            "A Codex account is named by its email, for example ana@example.com.",
        )  # claude-e-main's condition 5: the input is never in a refusal (it can reach a log or an answer)
    return email


def account(codex_home: str | Path) -> dict[str, str] | None:
    """{account_id, email, organization} of the login a Codex home holds, or None (no file, no account, unreadable).

    claude-e-main's condition 3 (W1177): the file is read from inside that folder only (never through a link), and only
    the ID token's claims are decoded; the access and refresh tokens never leave ``_codex_account``."""

    path = Path(codex_home) / AUTH_FILE
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return _codex_account(_read_json_object(path))
    except (DomainError, OSError, ValueError):
        return None


def signed_in(codex_home: str | Path, *, email: str = "") -> bool:
    """Whether this home holds a usable subscription login: its ``auth.json`` names an account, and, with ``email``,
    that account's email is this one. An API-key-only file names no account and reads False. Reads only."""

    found = account(codex_home)
    if not found:
        return False
    if email:
        try:
            wanted = normalize_email(email)
        except DomainError:
            return False
        return str(found.get("email") or "").strip().lower() == wanted
    return True


def _inside(folder: Path, root: Path) -> bool:
    """A real directory (not a link) directly inside ``root`` (claude-e-main's condition 3): never a way out of it."""

    try:
        if folder.is_symlink() or not folder.is_dir():
            return False
        real = folder.resolve(strict=True)
        return real.parent == root.resolve(strict=True)
    except (OSError, RuntimeError):
        return False


def _registry_homes(email: str, root: Path) -> list[Path]:
    path = root / REGISTRY_NAME
    try:
        value = _read_json_object(path) if path.is_file() else {}
    except (DomainError, OSError, ValueError):
        return []
    profiles = value.get("profiles") if isinstance(value, Mapping) else None
    if not isinstance(profiles, Mapping):
        return []
    return [Path(str(row.get("config_dir") or "")) for row in profiles.values()
            if isinstance(row, Mapping) and str(row.get("email") or "").strip().lower() == email
            and str(row.get("config_dir") or "")]


def known_home(email: Any, *, home: str | Path | None = None) -> Path | None:
    """The Codex home this machine already has for ``email``, or None. Raises ``work_codex_profile_email_invalid`` for
    a malformed email. Chosen from the registry, then the folder names under ``~/.codex-accounts``, then the default
    home when its own login is that email; never a path built from the input, never a link (claude-e-main's condition 3)."""

    wanted = normalize_email(email)
    base = _home(home)
    root = profile_root(base)
    # A linked account root is never followed: ``_inside`` compares resolved paths, which would both land in the
    # link's target; the relay's wake (``session_delivery._codex_homes``) refuses it the same way.
    if root.is_dir() and not root.is_symlink():
        for folder in _registry_homes(wanted, root):
            if _inside(folder, root):
                return folder.resolve()
        try:
            names = sorted(os.listdir(root))
        except OSError:
            names = []
        for name in names:
            if name.lower() == wanted and _inside(root / name, root):
                return (root / name).resolve()
    default = base / DEFAULT_HOME_NAME
    if default.is_dir() and not default.is_symlink():
        found = account(default)
        if found and str(found.get("email") or "").strip().lower() == wanted:
            return default
    return None


__all__ = ["AUTH_FILE", "HOME_ENV", "PROFILE_ROOT_NAME", "account", "known_home", "normalize_email",
           "profile_root", "signed_in"]
