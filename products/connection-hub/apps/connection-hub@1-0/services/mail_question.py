# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Which mail a call means, for the account's owner who is asked about it. The call itself only holds an id nobody can read.

The mailbox is asked after the question is there: neither the agent's answer nor the question waits for it, and the agent hears nothing of
it. What was read only stands beside the question: the yes is bound to the id, as before. It goes when the question is answered or over.

Whoever wrote the mail chose these words. So the address comes first, each value is one short line, and a page shows them as plain text.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping
from typing import Any

WHICH = "productivity_mail_which"   # the mail server's tool for this app alone
MESSAGE_ID = "message_id"
SECONDS = 5.0          # for the mailbox; after it the question says that it couldn't be read
READS_AN_HOUR = 60     # of one account, over all projects: made-up ids lead to no more than that
LINE_MOST = 200
ASKING, UNREAD = "asking", "unread"   # as a row keeps them; anything else in it is the mail, "" is a call that means none
_WRAPS = ("structuredContent", "structured_content", "result")


def named_mail(entry: Any, tool: str, arguments: Mapping[str, Any]) -> str:
    """The id of the mail this call means, or ""."""
    value = arguments.get(MESSAGE_ID) if entry.which is not None and tool in entry.mail else None
    return value if isinstance(value, str) and 0 < len(value) <= 2000 else ""


def line(value: Any) -> str:
    """One line without what hides or turns text: no control signs, no signs for the direction of writing."""
    text = "".join(" " if one.isspace() else one for one in str(value or "") if one.isspace() or unicodedata.category(one)[0] != "C")
    text = " ".join(text.split())
    return text if len(text) <= LINE_MOST else text[:LINE_MOST - 1] + "…"


def _ret(answer: Any, depth: int = 0) -> Mapping[str, Any]:
    if not isinstance(answer, Mapping) or depth > 3:
        return {}
    if isinstance(answer.get("ret"), Mapping):
        return answer["ret"]
    return next((found for name in _WRAPS if (found := _ret(answer.get(name), depth + 1))), {})


def mail_from(answer: Any, *, account_id: str) -> str:
    """The mail as a row keeps it, or UNREAD: also when nobody can say by which address it came."""
    said = _ret(answer)
    address, name = line(said.get("from_address")), line(said.get("from_name"))
    if said.get("account_id") != account_id or "@" not in address or len(address) >= LINE_MOST:
        return UNREAD
    return json.dumps({"from": line(f"{address} ({name})" if name and name != address else address),
                       "subject": line(said.get("subject")), "date": line(said.get("date"))})


def for_owner(kept: Any, *, seconds: float) -> dict[str, Any]:
    """The field ``mail`` of a page, or nothing for a call that means none. ``seconds``: since the question was asked. A reading that
    never ended, as when this app was started anew, counts as one that failed."""
    if not kept:
        return {}
    if kept == ASKING and seconds < 2 * SECONDS:
        return {"mail": {"pending": True}}
    try:
        said = json.loads(kept)
        return {"mail": {name: str(said[name]) for name in ("from", "subject", "date")}}
    except (ValueError, KeyError, TypeError):
        return {"mail": {"unread": True}}


__all__ = ["ASKING", "MESSAGE_ID", "READS_AN_HOUR", "SECONDS", "UNREAD", "WHICH", "for_owner", "line", "mail_from", "named_mail"]
