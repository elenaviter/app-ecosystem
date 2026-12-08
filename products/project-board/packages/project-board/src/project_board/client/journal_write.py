"""W1218 part 2: one journal write, applied on the project's serving machine.

The operator, 7 Dec 2026 about 22:47Z: "this is not how i see journal should write. sometimes the write is patching of
many areas in the page. it is not append". So a write is either:

- **a new entry**: its title, product-tree node, summary and text. It lands in the journal root's dated layout,
  ``YYYY/MM/<topic>/<slug>.md``, with the front matter PM Center's journal reader takes (entry_ref, project_ref, title,
  summary, recorded_at, updated_at, product_tree); or
- **edits to an existing entry**: a list of ``{old, new}`` text pairs and the version the agent read. Every ``old``
  must match exactly once. All of them are applied, or none, and only while the entry is still at that version.
  Otherwise the write is refused with the current version, so the agent re-reads and redoes it.

An entry's version is the sha256 of its file's bytes (:func:`entry_version`). This module only computes. The caller
reads and writes the file, under the root's lock.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Mapping, Sequence

import yaml

from ..contract.errors import DomainError

MAX_ENTRY_BYTES = 256 * 1024
MAX_EDITS = 64
_NODE = re.compile(r"^knowledge:ontology:product-tree(?:/[a-z0-9][a-z0-9._-]*)+$")
_UPDATED = re.compile(r"^updated_at:.*$", re.M)


@dataclass(frozen=True)
class Written:
    path: str            # relative to the journal root
    data: bytes
    version: str
    entry_ref: str = ""


def entry_version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _refuse(code: str, reason: str, **details: Any) -> DomainError:
    return DomainError(code, reason, status=409, details=details)


def slug(text: str, *, limit: int = 60) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return (words[:limit].rstrip("-") or "entry")


def _stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_entry(*, title: str, node: str, text: str, summary: str = "", topic: str = "", project_ref: str,
              author: str, now: datetime, taken: Sequence[str] = ()) -> Written:
    """A new entry's path (relative to the root) and bytes; ``taken`` names paths already present."""

    title = " ".join(str(title or "").split())
    if not title:
        raise _refuse("journal_write_title_missing", "A new journal entry needs a title.")
    if not _NODE.fullmatch(str(node or "")):
        raise _refuse("journal_write_node_invalid",
                      "Name the entry's product-tree node, a knowledge:ontology:product-tree/... id.")
    body = str(text or "").strip()
    if not body:
        raise _refuse("journal_write_text_missing", "A new journal entry needs its text.")
    folder = slug(topic or PurePosixPath(node).name, limit=40)
    base = PurePosixPath(now.strftime("%Y")) / now.strftime("%m") / folder
    name = slug(title)
    path = base / f"{name}.md"
    counter = 2
    while str(path) in set(taken):
        path = base / f"{name}-{counter}.md"
        counter += 1
    stamp = _stamp(now)
    entry_ref = f"work:journal:{now.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}:{uuid.uuid4()}:{name}"
    front = {
        "entry_ref": entry_ref,
        "project_ref": project_ref,
        "title": title,
        "summary": " ".join(str(summary or "").split()) or title,
        "author": author,
        "recorded_at": stamp,
        "updated_at": stamp,
        "product_tree": [node],
    }
    heading = "" if body.startswith("# ") else f"# {title}\n\n"
    data = ("---\n" + yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=1000) + "---\n\n"
            + heading + body + "\n").encode("utf-8")
    if len(data) > MAX_ENTRY_BYTES:
        raise _refuse("journal_write_too_large", "The entry is larger than 256 KB; split it.")
    return Written(path=str(path), data=data, version=entry_version(data), entry_ref=entry_ref)


def apply_edits(current: bytes, *, version: str, edits: Sequence[Mapping[str, Any]], now: datetime) -> Written:
    """``current`` with every edit applied, or a refusal naming the current version (or the first edit that fails).

    The path of the result is left empty for the caller to fill in.
    """

    have = entry_version(current)
    if str(version or "") != have:
        raise _refuse("journal_write_conflict",
                      "The entry changed since you read it; read it again and redo your edits.", version=have)
    if not edits or len(edits) > MAX_EDITS:
        raise _refuse("journal_write_edits_invalid", f"Give between 1 and {MAX_EDITS} edits.")
    text = current.decode("utf-8")
    for index, edit in enumerate(edits):
        old, new = edit.get("old") if isinstance(edit, Mapping) else None, \
            edit.get("new") if isinstance(edit, Mapping) else None
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise _refuse("journal_write_edits_invalid", "Each edit is {old, new}: text, and old not empty.",
                          edit=index)
        found = text.count(old)
        if found != 1:
            raise _refuse("journal_write_edit_unmatched",
                          f"Edit {index + 1} matches {found} places; its old text must match exactly once.",
                          edit=index, matches=found, version=have)
        text = text.replace(old, new, 1)
    if text.startswith("---\n") and _UPDATED.search(text.split("\n---", 1)[0]):
        head, sep, rest = text.partition("\n---")
        text = _UPDATED.sub(f"updated_at: '{_stamp(now)}'", head, count=1) + sep + rest
    data = text.encode("utf-8")
    if len(data) > MAX_ENTRY_BYTES:
        raise _refuse("journal_write_too_large", "The entry would be larger than 256 KB.")
    return Written(path="", data=data, version=entry_version(data))


def safe_relative(path: str) -> PurePosixPath:
    """A journal path as the reader names it: relative, no ``..``, a Markdown file."""

    rel = PurePosixPath(str(path or ""))
    if not str(path or "") or rel.is_absolute() or ".." in rel.parts or rel.suffix != ".md":
        raise _refuse("journal_write_path_invalid", "Name the entry by the path journal search gave it.")
    return rel


__all__ = ["MAX_ENTRY_BYTES", "Written", "apply_edits", "entry_version", "new_entry", "safe_relative", "slug"]
