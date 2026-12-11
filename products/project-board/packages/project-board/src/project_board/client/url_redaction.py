"""Reduce every URL in a message to its scheme and host (with its port, never its userinfo).

Transcription messages can carry short-lived signed links (a recording, a
result sink). Anything logged, returned or attached goes through
:func:`redact` first, so a link never leaves the process whole.
"""

from __future__ import annotations

import re

MAX_ERROR_CHARS = 400

_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>]+")


def redact(text: str) -> str:
    """Every URL reduced to scheme and host, then bounded.

    The host is the authority without its userinfo: ``https://user:secret@proxy:8080/x`` becomes
    ``https://proxy:8080/…``. The authority ends at the first ``/`` or ``?``, and its userinfo is everything up to
    and including its last ``@``, so an ``@`` in the path is never read as one.

    Residual, by choice: a malformed URL whose password holds a raw ``/``, ``?`` or ``#`` (``https://u:p/x@host/a``)
    is cut at that character before its ``@`` is seen, so the user and the start of the password stay. Reading
    userinfo up to the match's last ``@`` would close that, but would show the wrong host for every well-formed URL
    with an ``@`` in its path (``https://registry.example/@scope/pkg``).
    """

    def short(match: re.Match[str]) -> str:
        value = match.group(0)
        scheme, _, rest = value.partition("://")
        authority = rest.split("/", 1)[0].split("?", 1)[0]
        host = authority.rpartition("@")[2]
        return f"{scheme}://{host}/…"

    cleaned = _URL.sub(short, str(text or "")).strip()
    return cleaned[:MAX_ERROR_CHARS]
