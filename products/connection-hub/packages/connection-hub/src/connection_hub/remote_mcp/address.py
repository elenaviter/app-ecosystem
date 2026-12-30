# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Whether the address of an outside server could hold a key, and what may be told of one that could."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

HIDDEN = re.compile(r"/hidden/[a-p]{24}")   # the name we give in place of an address with a key: no key itself
ORDINARY = re.compile(r"mcp|sse|api|http|stream|streamable|v\d{1,2}", re.I)   # what stands in a path at every service
NO_HOST = "https://hidden.invalid"   # in place of a host whose name could be the key; a name that is nobody's


def looks_like_a_key(part: str) -> bool:
    """Digits, capitals and small letters take turns: "streamable-http-v2" doesn't, "a1b2c3d4" does.

    A mistake costs little, the address is only shown shorter. What stays unrecognised: fewer than eight letters and
    digits, and fewer than twenty of one kind."""
    kinds = ["0" if one.isdigit() else "A" if one.isupper() else "a" for one in part if one.isalnum()]
    turns = sum(one != other for one, other in zip(kinds, kinds[1:]))
    if len(kinds) >= 16:
        return turns >= 4
    return len(kinds) >= 8 and turns >= 3 and ("0" in kinds or turns * 2 >= len(kinds) - 1)


def path_part_is_a_key(part: str) -> bool:
    """In a path also twenty letters and digits in one piece: a word is seldom so long. A host's name can be."""
    return looks_like_a_key(part) or (len(part) >= 20 and part.isalnum())


def holds_a_key(address: str) -> bool:
    """Whether an address could be made for one person: anything after ``?`` or ``#``, a name before ``@``, a part of the
    host's name that looks like a key, or any word in its path beside the usual ones. Nobody has to judge what a key looks
    like: such an address is kept as a secret, and others are told its host."""
    try:
        parts = urlsplit(address)
    except ValueError:
        return True
    if "?" in address or "#" in address or "@" in parts.netloc:
        return True
    path = "" if HIDDEN.fullmatch(parts.path) else unquote(parts.path)
    return any(one and not ORDINARY.fullmatch(one) for one in path.split("/")) \
        or any(map(looks_like_a_key, (parts.hostname or "").split(".")))


def host_of(address: str) -> str:
    """Enough to know which service it is: another port is another service. Nothing when the host's name could be the key."""
    try:
        parts = urlsplit(address)
        host, port = parts.hostname or "", parts.port or 443
    except ValueError:
        return ""
    if not host or any(map(looks_like_a_key, host.split("."))):
        return ""
    return f"https://{host}" if port == 443 else f"https://{host}:{port}"


__all__ = ["HIDDEN", "NO_HOST", "ORDINARY", "holds_a_key", "host_of", "looks_like_a_key", "path_part_is_a_key"]
