# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Who may finish a connection that was started here.

A provider sends the browser back to a public address. The link to the provider
can be opened by anybody, so the state alone proves only who started. Every
return compares that person with the one signed in in the returning browser,
before it exchanges the provider's code.
"""

from __future__ import annotations

import hmac

CONNECT_RETURN_SIGNED_OUT = "connect_return_signed_out"
CONNECT_RETURN_OTHER_PERSON = "connect_return_other_person"

_REASONS = {
    CONNECT_RETURN_SIGNED_OUT: (
        "Nothing was connected, because nobody is signed in here in this browser. "
        "Sign in, then start the connection again."
    ),
    CONNECT_RETURN_OTHER_PERSON: (
        "Nothing was connected, because somebody else started this connection. "
        "To connect your account, start from your own page."
    ),
}


class ConnectReturnRefused(PermissionError):
    """The returning browser isn't signed in as the person who started."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
        self.reason = _REASONS[code]


def require_person_who_started(*, started_by: str, signed_in: str) -> None:
    """Raise unless the person signed in is the one who started the connection."""

    returning = str(signed_in or "").strip()
    if not returning:
        raise ConnectReturnRefused(CONNECT_RETURN_SIGNED_OUT)
    starter = str(started_by or "").strip()
    if not starter or not hmac.compare_digest(starter.encode("utf-8"), returning.encode("utf-8")):
        raise ConnectReturnRefused(CONNECT_RETURN_OTHER_PERSON)


__all__ = [
    "CONNECT_RETURN_OTHER_PERSON",
    "CONNECT_RETURN_SIGNED_OUT",
    "ConnectReturnRefused",
    "require_person_who_started",
]
