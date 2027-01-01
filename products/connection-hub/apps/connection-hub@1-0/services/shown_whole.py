# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Whether a person can see everything a waiting call carries, before they say yes to it.

A yes is only worth what was seen. So a call that holds something no window can show whole is refused and never waits: characters
nobody sees, the content of a file, or more than anybody reads. That counts for the values and for the names they stand under.

It can't know that a value only names something, such as the number of a file or of a draft kept elsewhere: a tool with such an
argument has to say so itself (``not_given``), or stay with its stricter way.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import unicodedata
from collections.abc import Collection, Iterator, Mapping
from typing import Any

from .project_account_use import ProjectAccountRefused

REASON = "project_call_can_not_be_shown"
MOST_CHARACTERS, MOST_VALUES, MOST_DEPTH = 100_000, 2_000, 20
FILES_REASON = "project_call_files_can_not_be_shown"
MOST_FILES, MOST_FILE_BYTES = 10, 5 * 1024 * 1024   # of one call, all together
MOST_NAMED_BYTES = 25 * 1024 * 1024   # of one call that names files in the store
_NAMED_FIELDS = {"staged_ref", "filename", "size", "sha256"}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_FILE_FIELDS = {"filename", "content_base64", "mime_type"}
_KIND = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}")   # no parameters: nobody would see them
_SIGNS = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"), (b"%PDF-", "application/pdf"),
          (b"PK\x03\x04", "application/zip"), (b"MZ", "program"), (b"\x7fELF", "program"), (b"\xcf\xfa\xed\xfe", "program"))
_SURE = {"image/webp", "image/png", "image/jpeg", "image/gif", "application/pdf"}
_LAYOUT = frozenset("\n\r\t")
_SHOWN_AS = frozenset("\ufe0e\ufe0f")   # after a visible sign: whether it is drawn in color
# these count as letters or marks, and yet nothing is drawn
_BLANK = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0")
_NOT_DRAWN = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
_FILE = re.compile(r"[A-Za-z0-9+/_=-]{2000}")   # no word and no link is that long; a file written as text is


def _hidden(text: str) -> bool:
    before = ""
    for sign in text:
        if sign in _SHOWN_AS:
            if not before or before.isspace() or before in _SHOWN_AS:
                return True
        elif sign not in _LAYOUT and (sign in _BLANK or unicodedata.category(sign) in _NOT_DRAWN
                                      or 0xFE00 <= ord(sign) <= 0xFE0D or 0xE0100 <= ord(sign) <= 0xE01EF):
            return True
        before = sign
    return False


def _values(value: Any, depth: int = 0) -> Iterator[Any]:
    if depth > MOST_DEPTH:
        raise ProjectAccountRefused(REASON)
    if isinstance(value, Mapping):
        for name, one in value.items():
            yield name
            yield from _values(one, depth + 1)
    elif isinstance(value, (list, tuple)):
        for one in value:
            yield from _values(one, depth + 1)
    else:
        yield value


def _a_name(name: Any) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= 120 and name == name.strip() and name not in (".", "..") and not _hidden(name)
            and not set(name) & set("/\\\n\r\t"))


def named_files(value: Any) -> list[dict[str, Any]]:
    """The other form: the call only names files that lie in the platform's store, and says of each what a person is shown."""
    if not isinstance(value, list) or not 0 < len(value) <= MOST_FILES:
        raise ProjectAccountRefused(FILES_REASON)
    for one in value:
        if (not isinstance(one, Mapping) or set(one) != _NAMED_FIELDS or not _a_name(one["filename"]) or type(one["size"]) is not int
                or one["size"] <= 0 or not isinstance(one["sha256"], str) or not _SHA256.fullmatch(one["sha256"])
                or not isinstance(one["staged_ref"], str) or not 0 < len(one["staged_ref"]) <= 512 or _hidden(one["staged_ref"])):
            raise ProjectAccountRefused(FILES_REASON)
    if sum(one["size"] for one in value) > MOST_NAMED_BYTES or len({one["staged_ref"] for one in value}) != len(value):
        raise ProjectAccountRefused(FILES_REASON)
    return [dict(one) for one in value]


def _checked_files(value: Any) -> list[bytes]:
    """A tool's argument that holds files, in the one form a window opens: each is seen by name, kind and size, and opened."""
    if isinstance(value, list):   # no content is in it: whoever asks reads the files where they lie
        named_files(value)
        return []
    try:
        files = json.loads(value) if isinstance(value, str) and len(value) <= MOST_FILE_BYTES * 2 else None
    except (ValueError, RecursionError):
        files = None
    if not isinstance(files, list) or not 0 < len(files) <= MOST_FILES:
        raise ProjectAccountRefused(FILES_REASON)
    contents: list[bytes] = []
    for one in files:
        if not isinstance(one, dict) or not {"filename", "content_base64"} <= set(one) <= _FILE_FIELDS or any(
                not isinstance(part, str) for part in one.values()):
            raise ProjectAccountRefused(FILES_REASON)
        name, kind = one["filename"], one.get("mime_type", "")
        if not _a_name(name) or (kind and not _KIND.fullmatch(kind)):
            raise ProjectAccountRefused(FILES_REASON)
        try:
            contents.append(base64.b64decode(one["content_base64"], validate=True))
        except (binascii.Error, ValueError):
            raise ProjectAccountRefused(FILES_REASON) from None
        if sum(map(len, contents)) > MOST_FILE_BYTES or not _says_what_it_is(contents[-1], kind):
            raise ProjectAccountRefused(FILES_REASON)
    return contents


def _says_what_it_is(data: bytes, kind: str) -> bool:
    """Whether a file's own beginning fits the kind the agent wrote beside it. A person decides by that kind, so a program that
    calls itself a picture is refused. A kind without a sure sign passes: the window shows it as written."""
    found = next((name for start, name in _SIGNS if data.startswith(start)), "")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        found = "image/webp"
    if found == "program":
        return kind in ("", "application/octet-stream")
    if found == "application/zip":   # documents of the usual programs are such archives too
        return not kind or (kind.startswith("application/") and kind not in _SURE)
    return kind == found if found and kind else kind not in _SURE


def shown_whole(arguments: Any, files: Collection[str] = ()) -> list[bytes]:
    """Raises when a window couldn't show all of it. The refusal says nothing of what was found: it goes to the agent. ``files``: the
    arguments of this tool whose files the window opens; what is in them is the answer."""
    contents: list[bytes] = []
    if files and isinstance(arguments, Mapping):
        for name in files:
            if arguments.get(name):
                contents += _checked_files(arguments[name])
        arguments = {name: value for name, value in arguments.items() if name not in files or not value}
    characters = 0
    for number, value in enumerate(_values(arguments), 1):
        if number > MOST_VALUES or not (value is None or isinstance(value, (str, bool, int, float))):
            raise ProjectAccountRefused(REASON)
        characters += len(value) if isinstance(value, str) else len(str(value))
        if characters > MOST_CHARACTERS or (isinstance(value, str) and (_hidden(value) or _FILE.search(value))):
            raise ProjectAccountRefused(REASON)
    return contents


__all__ = ["FILES_REASON", "REASON", "named_files", "shown_whole"]
