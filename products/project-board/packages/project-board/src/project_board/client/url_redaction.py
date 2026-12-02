"""Reduce every URL in a message to its scheme and host.

Transcription messages can carry short-lived signed links (a recording, a
result sink). Anything logged, returned or attached goes through
:func:`redact` first, so a link never leaves the process whole.
"""

from __future__ import annotations

import re

MAX_ERROR_CHARS = 400

_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>]+")


def redact(text: str) -> str:
    """Every URL reduced to scheme and host, then bounded."""

    def short(match: re.Match[str]) -> str:
        value = match.group(0)
        scheme, _, rest = value.partition("://")
        host = rest.split("/", 1)[0].split("?", 1)[0]
        return f"{scheme}://{host}/…"

    cleaned = _URL.sub(short, str(text or "")).strip()
    return cleaned[:MAX_ERROR_CHARS]
