from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Mapping

from .errors import DomainError


REPOSITORY_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class RepositoryRef:
    repository: str
    path: str

    def __str__(self) -> str:
        return f"repo:{self.repository}/{self.path}"


def parse_repository_ref(value: str, *, field: str = "repository_ref") -> RepositoryRef:
    text = str(value or "").strip()
    if not text.startswith("repo:"):
        raise DomainError(
            "work_repository_ref_invalid",
            f"{field} must use repo:<alias>/<relative-path>.",
            details={"field": field},
        )
    repository, separator, raw_path = text[5:].partition("/")
    path = PurePosixPath(raw_path)
    if (
        not separator
        or not REPOSITORY_ALIAS_RE.fullmatch(repository)
        or not raw_path
        or raw_path.startswith("/")
        or "\\" in raw_path
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise DomainError(
            "work_repository_ref_invalid",
            f"{field} must use repo:<alias>/<relative-path> without traversal.",
            details={"field": field},
        )
    return RepositoryRef(repository=repository, path=path.as_posix())


def normalize_repository_ref(value: str, *, field: str = "repository_ref") -> str:
    return str(parse_repository_ref(value, field=field))


# W1165: a place a project keeps in a folder on one of its machines, with no repository and no upstream. The same
# syntax as the card's Knowledge location (knowledge_location.py): host:<machine id>:<path>, the path absolute or under
# ~/ (the machine user's home). Only the machine whose own host id it names reads it; pb resolves it there.
MACHINE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
MACHINE_PATH_MAX = 256


@dataclass(frozen=True)
class MachinePlaceRef:
    host: str
    path: str
    # A machine place has no repository: a clone, read root or workspace lookup by this name finds nothing.
    repository: str = ""

    def __str__(self) -> str:
        return f"host:{self.host}:{self.path}"


def parse_machine_place_ref(value: str, *, field: str = "place_ref") -> MachinePlaceRef:
    text = str(value or "").strip()
    host, separator, raw_path = text[5:].partition(":") if text.startswith("host:") else ("", "", "")
    parts = raw_path.split("/")
    if (
        not separator
        or not MACHINE_ID_RE.fullmatch(host)
        or not raw_path
        or len(raw_path) > MACHINE_PATH_MAX
        or any(ord(c) < 32 or ord(c) == 127 for c in raw_path)
        or "\\" in raw_path
        or not ((raw_path.startswith("/") and raw_path != "/") or (raw_path.startswith("~/") and raw_path != "~/"))
        or any(part in {".", ".."} for part in parts)
        or any(not part for part in parts[1:-1])
    ):
        raise DomainError(
            "work_machine_place_ref_invalid",
            f"{field} must use host:<machine id>:<path>, the path absolute or under ~/, without traversal.",
            details={"field": field},
        )
    return MachinePlaceRef(host=host, path=raw_path.rstrip("/"))


def is_machine_place_entry(entry: Any) -> bool:
    """Whether a repository-preset entry names a folder on a machine (url ``host:<machine id>``), not a repository.

    W1165: only the journal entry may; nothing clones, fetches, pushes, keys or edits it.
    """

    return isinstance(entry, Mapping) and str(entry.get("url") or "").strip().startswith("host:")


def parse_journal_home_ref(value: str, *, field: str = "journal_home_ref") -> RepositoryRef | MachinePlaceRef:
    """A journal home: a folder in a repository (``repo:``) or on one of the project's machines (``host:``, W1165)."""

    if str(value or "").strip().startswith("host:"):
        return parse_machine_place_ref(value, field=field)
    return parse_repository_ref(value, field=field)


def normalize_journal_home_ref(value: str, *, field: str = "journal_home_ref") -> str:
    return str(parse_journal_home_ref(value, field=field))


__all__ = [
    "MACHINE_ID_RE",
    "MachinePlaceRef",
    "is_machine_place_entry",
    "REPOSITORY_ALIAS_RE",
    "RepositoryRef",
    "normalize_journal_home_ref",
    "normalize_repository_ref",
    "parse_journal_home_ref",
    "parse_machine_place_ref",
    "parse_repository_ref",
]
