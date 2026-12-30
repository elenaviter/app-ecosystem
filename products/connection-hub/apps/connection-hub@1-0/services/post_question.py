# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A post in a channel, which its account's owner is asked about each time: what they are shown beside the text, and what their yes
is bound to.

A name such as ``#reading-room`` can mean another channel tomorrow. So before the question the service is asked which channel it is,
with a tool that is for this app alone (``for_host``). No service and no tool is known here by its name: a tool that writes into one channel
says so itself, for it takes the channel's id from this app and from no agent (``FILLED``). The channel's id and the agent's name are part of the question and of its
checksum. When the call goes out this app fills in both, and the service posts nothing if the name means another channel by then.

Without a clear answer there is no question, and nothing is posted. Names that lead to no channel are counted: nobody finds out by trying
which channels there are.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from .project_account_use import ProjectAccountRefused
from .project_mail_recipients import MayWriteTo

CHANNEL_ID, SENT_BY = "channel_id", "sent_by"
FILLED = frozenset({CHANNEL_ID, SENT_BY})   # what this app writes into the post itself; an agent that does is refused
NAME_MAX = 80   # the service takes no longer name of an agent
WRONG_NAMES_AN_HOUR = 10   # of one account, over all projects
NOT_THIS_CHANNEL, NOT_READ, NOT_KNOWN = "project_post_channel_not_possible", "project_post_channel_not_read", "project_post_not_known"
OTHER_LETTERS, TOO_MANY = "project_post_channel_other_letters", "project_post_channel_too_many"

NOT_LISTED = "project_post_channel_not_allowed"
MOST_CHANNELS = 20   # in one list: each new one is looked up at the service

_NAME = re.compile(r"#[^\s#@,;]{1,80}")
_ID = re.compile(r"[A-Z0-9]{2,40}")
_ITS_FAULT = frozenset({"channel_invalid", "channel_shared_outside", "channel_not_found", "channel_not_clear"})
_WRAPS = ("structuredContent", "structured_content", "result")


class ChannelRefused(ProjectAccountRefused):
    """A name that leads to no channel. ``said``: what the agent is told beside the words."""

    def __init__(self, reason: str, **said: Any) -> None:
        super().__init__(reason)
        self.said = said


def is_post(entry: Any, tool: str) -> bool:
    """A tool that writes into one channel its call names. One that takes only one of the two values is such a tool too, and is refused
    (``can_ask``)."""
    return tool in entry.needs and posts_to_channel(entry.needs[tool])


def posts_to_channel(need: Any) -> bool:
    return need.publishes and bool(FILLED & set(need.not_given))


def posts_of(entry: Any) -> list[str]:
    return sorted(tool for tool in entry.needs if is_post(entry, tool))


def can_ask(entry: Any, tool: str) -> bool:
    """Whether the service can say the channel first, and takes the two values from this app alone."""
    return entry.channel is not None and FILLED <= set(entry.needs[tool].not_given)


def _ret(answer: Any, depth: int = 0) -> Mapping[str, Any]:
    if not isinstance(answer, Mapping) or depth > 3:
        return {}
    if isinstance(answer.get("ret"), Mapping):
        return answer["ret"]
    return next((found for name in _WRAPS if (found := _ret(answer.get(name), depth + 1))), {})


def not_known(answer: Any) -> bool:
    """The service says that nobody knows whether it was done."""
    return _ret(answer).get("outcome_unknown") is True


def _line(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable() and value == value.strip()


def channel_from(answer: Any, *, refused: set[str] | None, name: str, account_id: str) -> dict[str, Any]:
    """``{channel_id, channel, workspace, private}`` from the service's answer. ``refused``: the words of a refusal, or None."""
    if refused is not None:
        raise ChannelRefused(NOT_THIS_CHANNEL) if refused & _ITS_FAULT else ProjectAccountRefused(NOT_READ, retryable=True)
    said = _ret(answer)
    if (not isinstance(said.get("id"), str) or not _ID.fullmatch(said["id"]) or not _line(said.get("name")) or not _line(said.get("workspace"))
            or name.strip().casefold() != f"#{said['name']}".casefold() or type(said.get("private")) is not bool
            or said.get("account_id") != account_id):
        raise ProjectAccountRefused(NOT_READ, retryable=True)
    if name.strip() != f"#{said['name']}":   # its owner would read another name than the one in the call
        raise ChannelRefused(OTHER_LETTERS, channel=f"#{said['name']}")
    return {CHANNEL_ID: said["id"], "channel": f"#{said['name']}", "workspace": said["workspace"], "private": said["private"]}


def checked_channels(everyone: Any, names: Any) -> MayWriteTo:
    """The channels its account's owner lists, by name, or ``ProjectAccountRefused``. Which channel each name is, the service says
    (``kept_channel``)."""
    if not isinstance(everyone, bool) or not isinstance(names, list) or len(names) > MOST_CHANNELS:
        raise ProjectAccountRefused("project_mail_recipients_invalid")
    found = {one.strip().lower(): one.strip() for one in names if isinstance(one, str) and _NAME.fullmatch(one.strip())}
    if len(found) != len({one.strip().lower() if isinstance(one, str) else "" for one in names}):
        raise ProjectAccountRefused("project_mail_recipients_invalid")
    return MayWriteTo(everyone, tuple(found[name] for name in sorted(found)))


def kept_channel(said: Mapping[str, Any]) -> str:
    """One channel as a list keeps it: its id counts, its name is for whoever reads the list."""
    return f"{said[CHANNEL_ID]} {said['channel']}"


def is_listed(may: MayWriteTo, channel_id: str, *, unasked: bool = False) -> bool:
    """Whether a post may go to this channel at all: without a list its owner decides each time. Another channel that has the name of a
    listed one by now is not listed. ``unasked``: nobody decides about this post, so no list allows nothing."""
    return (not unasked and may.names_nobody()) or channel_id in {one.partition(" ")[0] for one in may.recipients}


def is_for(post: Any, name: Any) -> bool:
    """Whether a yes was given for exactly this name. With another one its agent could try names without end."""
    try:
        said = json.loads(post) if isinstance(post, str) else post
    except ValueError:
        return False
    return isinstance(said, Mapping) and isinstance(name, str) and bool(said.get("channel")) and said["channel"] == name.strip()


def for_owner(post: Any) -> dict[str, Any]:
    """What a page shows of it: where, by which agent and whose agent that is."""
    return {name: post[name] for name in ("workspace", "channel", "private", "agent", "person")}


def filled(arguments: Mapping[str, Any], post: Mapping[str, Any]) -> dict[str, Any]:
    """The post as it goes out. Whoever reads it there needs no machine's name; its owner was shown the whole one."""
    return {**arguments, CHANNEL_ID: post[CHANNEL_ID], SENT_BY: post["agent"].partition("@")[0]}


__all__ = ["MOST_CHANNELS", "NAME_MAX", "NOT_KNOWN", "NOT_LISTED", "NOT_READ", "NOT_THIS_CHANNEL", "OTHER_LETTERS", "TOO_MANY", "WRONG_NAMES_AN_HOUR",
           "ChannelRefused", "can_ask", "channel_from", "checked_channels", "filled", "is_for", "is_listed", "for_owner", "is_post", "kept_channel", "not_known", "posts_of"]
