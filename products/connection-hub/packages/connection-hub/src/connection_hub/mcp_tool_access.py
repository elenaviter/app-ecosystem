# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What an MCP server says about the access each of its tools needs.

A server that runs on connected accounts knows, for each tool, the service it
belongs to and the account rights a call is checked against. It says both in
the tool's own ``_meta``, in its answer to ``tools/list``::

    "_meta": {"kdcube.tech/access": {
        "service":  {"id": "slack", "label": "Slack"},
        "grants":   ["slack:search"],
        "accounts": [{"provider_id": "slack", "claims": ["slack:search"]}],
        "stricter_way": false
    }}

``grants`` are the rights a Card needs at the server's door for this tool, the
ones the server hands to its endpoint's policy (``door_policies``); an empty
list says that the tool being ticked on the Card is enough.

``accounts`` has the shape of ``ToolClaimRequirement``: every entry is needed,
an ``any_of`` group is satisfied by one of its members, and an empty list says
that the tool runs on no account. ``stricter_way`` marks a tool that is only
used through a door of its own.

Some tools say more, and only what holds for them:

- ``recipients``: the arguments that hold the addresses it writes to; with
  ``sends: true`` it goes out at the call. Whoever lets others use it checks
  those addresses first;
- ``publishes: true``: what it writes is at once before others than the
  account's owner, and no argument says before whom: a post, or a comment on
  one. Whoever lets others use it decides first who may do that unasked;
- ``asked_only: true``, beside ``sends`` or ``publishes``: it works only where the account's owner is asked first. The server's
  own address refuses it to every caller but the door that asks, whoever connected it and whatever their Card allows;
- ``others_text: true``: its answer can hold what somebody else wrote: a message,
  a document, a table. Words in it could be meant for the agent that reads them.
  Whoever lets others use it keeps who was given such text;
- ``not_given``: arguments nobody may use through somebody else's account;
- ``shown_files``: those of ``not_given`` that hold files: a JSON list of ``{filename, content_base64, mime_type}``, or a list
  of ``{staged_ref, filename, size, sha256}`` that only names files in this platform's store. Whoever
  shows a person each of them before the call goes out may take them after all. On a write that neither sends nor
  publishes, these fields describe an upload to the linked account, or, beside ``recipients``, what a letter carries that
  its owner sends themselves;
- ``opens``, beside ``sends`` or ``publishes``: arguments that name what the call changes by its address, each with how that
  address begins: ``{"post": "https://service.example/posts/"}``. Whoever asks a person first lets them open it. Only an address
  that begins so and goes on with one plain name is one;
- ``place_for_files: true``: it only gives a place in that store for one file, which another tool's ``shown_files`` then names.
  Nothing leaves by it, so whoever lets others use such a tool lets them use this one without a question of its own;
- ``for_host: true``: only for the host that asks a person before another tool of the same service goes out. It is offered to
  nobody, and no agent can call it;
- ``mailbox``: ``"search"`` or ``"read"``, when it does just that on a mailbox,
  so that a host can do the same on one this server doesn't know;
- ``lists_accounts: true``: it only lists the caller's accounts of its service;
- ``several_accounts: true`` in ``service``: several accounts of the service can
  stand side by side, and each tool takes the one that is meant.

Writing and reading stand side by side here, so the two ends can't drift. What
a server says is a wish, never a grant: a reader offers the tool with it and
lets a person decide. A tool that says nothing, or says it in another form, has
no known access and isn't offered; ``read_tool_access`` answers ``None`` then.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from connection_hub.delegated_to_kdcube.models import ToolClaimRequirement

TOOL_ACCESS_META_KEY = "kdcube.tech/access"

_SERVICE_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_WORD = re.compile(r"[^\s\x00-\x1f\x7f]{1,200}")
_LABEL_MAX = 80
_ENTRIES_MAX = 32
_MARKS = ("recipients", "sends", "publishes", "others_text", "not_given", "shown_files", "place_for_files", "mailbox", "lists_accounts", "asked_only", "for_host", "opens")
_FIELDS = {"service", "grants", "accounts", "stricter_way", *_MARKS}
_ARGUMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_BEGINS = re.compile(r"https://[a-z0-9-]+(\.[a-z0-9-]+)+(/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)*/")
MAILBOX = ("search", "read")


@dataclass(frozen=True)
class ToolAccess:
    """The access one tool needs, as its server says it."""

    service_id: str
    service_label: str
    grants: tuple[str, ...] = ()
    accounts: tuple[ToolClaimRequirement, ...] = ()
    stricter_way: bool = False
    recipients: tuple[str, ...] = ()
    sends: bool = False
    publishes: bool = False
    others_text: bool = False
    not_given: tuple[str, ...] = ()
    shown_files: tuple[str, ...] = ()
    place_for_files: bool = False
    mailbox: str = ""
    lists_accounts: bool = False
    for_host: bool = False
    several_accounts: bool = False
    asked_only: bool = False
    opens: tuple[tuple[str, str], ...] = ()

    def marks(self) -> dict[str, Any]:
        """What it says beyond its rights and accounts, as far as it says any of it."""
        said = {name: getattr(self, name) for name in _MARKS}
        return {name: dict(value) if name == "opens" else list(value) if isinstance(value, tuple) else value
                for name, value in said.items() if value}

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": {"id": self.service_id, "label": self.service_label,
                        **({"several_accounts": True} if self.several_accounts else {})},
            "grants": list(self.grants),
            "accounts": [item.to_dict() for item in self.accounts],
            "stricter_way": self.stricter_way,
            **self.marks(),
        }


def tool_access_meta(
    *,
    service_id: str,
    service_label: str,
    grants: Iterable[str],
    accounts: Iterable[Mapping[str, Any]],
    stricter_way: bool = False,
    several_accounts: bool = False,
    **marks: Any,
) -> dict[str, Any]:
    """The ``_meta`` entry for one tool. ``accounts`` are the requirements its
    calls are checked against, ``marks`` what else it says. Raises ``ValueError``
    for what no reader takes."""
    said = {
        **{name: list(value) if isinstance(value, tuple) else value for name, value in marks.items()},
        "service": {"id": service_id, "label": service_label, **({"several_accounts": several_accounts} if several_accounts else {})},
        "grants": list(grants),
        "accounts": [dict(item) for item in accounts],
        "stricter_way": stricter_way,
    }
    access = _parse(said)
    if access is None:
        raise ValueError("tool_access_invalid")
    return {TOOL_ACCESS_META_KEY: access.to_dict()}


def read_tool_access(tool: Any) -> ToolAccess | None:
    """What this tool of a ``tools/list`` answer says about its access, or
    ``None`` when it says nothing or nothing this reader knows."""
    if isinstance(tool, Mapping):
        meta = tool.get("_meta")
    else:
        meta = getattr(tool, "meta", None)
    return _parse(meta.get(TOOL_ACCESS_META_KEY)) if isinstance(meta, Mapping) else None


def _parse(value: Any) -> ToolAccess | None:
    # An unknown field could narrow what the known ones say, so it isn't passed over.
    if not isinstance(value, Mapping) or not set(value) <= _FIELDS:
        return None
    service, accounts, grants = value.get("service"), value.get("accounts"), value.get("grants")
    stricter_way = value.get("stricter_way", False)
    if (
        not isinstance(service, Mapping)
        or not isinstance(accounts, (list, tuple))
        or len(accounts) > _ENTRIES_MAX
        or not isinstance(stricter_way, bool)
        or not isinstance(grants, (list, tuple))
        or len(grants) > _ENTRIES_MAX
        or not all(isinstance(grant, str) and _WORD.fullmatch(grant) for grant in grants)
    ):
        return None
    service_id, label = service.get("id"), service.get("label")
    if not isinstance(service_id, str) or not _SERVICE_ID.fullmatch(service_id):
        return None
    if (
        not isinstance(label, str)
        or label != label.strip()
        or not 0 < len(label) <= _LABEL_MAX
        or not label.isprintable()
    ):
        return None
    parsed = tuple(_requirement(item) for item in accounts)
    if any(item is None for item in parsed):
        return None
    publishes, others_text = value.get("publishes", False), value.get("others_text", False)
    several, sends, lists = service.get("several_accounts", False), value.get("sends", False), value.get("lists_accounts", False)
    for_host = value.get("for_host", False)
    recipients, not_given = _arguments(value, "recipients"), _arguments(value, "not_given")
    shown_files = _arguments(value, "shown_files")
    mailbox, place = value.get("mailbox", ""), value.get("place_for_files", False)
    asked_only, opens = value.get("asked_only", False), _opens(value)
    if (
        not set(service) <= {"id", "label", "several_accounts"}
        or not all(isinstance(one, bool) for one in (several, sends, publishes, others_text, lists, place, asked_only, for_host))
        or (asked_only and not (sends or publishes))   # only for these does the door always have a question
        or recipients is None or not_given is None or shown_files is None or opens is None
        or (opens and not (sends or publishes))   # only for these a person is shown the call
        or not set(shown_files) <= set(not_given)   # a reader that knows no files has to keep them closed
        or (shown_files and not (sends or publishes) and (lists or for_host or mailbox or not accounts))
        or (sends and not recipients)   # it goes out, and nobody could check to whom
        or mailbox not in ("", *MAILBOX)
        or (place and (sends or recipients or publishes or others_text or not_given or mailbox or lists or for_host))
        or (lists and (accounts or mailbox or recipients or publishes or others_text))
        or (for_host and (not accounts or lists or mailbox or recipients or publishes))   # it only answers the host
    ):
        return None
    return ToolAccess(
        service_id=service_id,
        service_label=label,
        grants=tuple(grants),
        accounts=tuple(item for item in parsed if item is not None),
        stricter_way=stricter_way,
        recipients=recipients,
        sends=sends,
        publishes=publishes,
        others_text=others_text,
        not_given=not_given,
        shown_files=shown_files,
        place_for_files=place,
        mailbox=mailbox,
        lists_accounts=lists,
        for_host=for_host,
        several_accounts=several,
        asked_only=asked_only,
        opens=opens,
    )


def _opens(value: Mapping[str, Any]) -> tuple[tuple[str, str], ...] | None:
    """The arguments with the beginning of their addresses, () when it says none, None for what no reader takes."""
    if "opens" not in value:
        return ()
    said = value["opens"]
    if not isinstance(said, Mapping) or not 0 < len(said) <= _ENTRIES_MAX:
        return None
    if not all(isinstance(name, str) and _ARGUMENT.fullmatch(name) and isinstance(begins, str) and len(begins) <= 200
               and _BEGINS.fullmatch(begins) for name, begins in said.items()):
        return None
    return tuple(sorted(said.items()))


def _arguments(value: Mapping[str, Any], name: str) -> tuple[str, ...] | None:
    """The named arguments, () when it says none. An empty list is no answer."""
    if name not in value:
        return ()
    said = value[name]
    if not isinstance(said, (list, tuple)) or not 0 < len(said) <= _ENTRIES_MAX:
        return None
    if not all(isinstance(one, str) and _ARGUMENT.fullmatch(one) for one in said):
        return None
    return tuple(sorted(set(said)))


def _requirement(value: Any, *, member: bool = False) -> ToolClaimRequirement | None:
    """One entry, read strictly: ``ToolClaimRequirement.from_config`` drops a
    member it can't read, and a requirement dropped here would be a right that
    nobody is asked for."""
    if not isinstance(value, Mapping):
        return None
    if "any_of" in value:
        group = value.get("any_of")
        if member or set(value) != {"any_of"} or not isinstance(group, (list, tuple)):
            return None
        if not 0 < len(group) <= _ENTRIES_MAX:
            return None
        members = tuple(_requirement(item, member=True) for item in group)
        if any(item is None for item in members):
            return None
        return ToolClaimRequirement(
            provider_id="", any_of=tuple(item for item in members if item is not None)
        )
    if not set(value) <= {"provider_id", "claims", "connector_app_id"}:
        return None
    provider_id, claims = value.get("provider_id"), value.get("claims")
    app = value.get("connector_app_id", "")
    if not isinstance(provider_id, str) or not _WORD.fullmatch(provider_id):
        return None
    if not isinstance(claims, (list, tuple)) or not 0 < len(claims) <= _ENTRIES_MAX:
        return None
    if not all(isinstance(claim, str) and _WORD.fullmatch(claim) for claim in claims):
        return None
    if not isinstance(app, str) or (app and not _WORD.fullmatch(app)):
        return None
    return ToolClaimRequirement(
        provider_id=provider_id, connector_app_id=app, claims=tuple(claims)
    )


__all__ = [
    "TOOL_ACCESS_META_KEY",
    "ToolAccess",
    "read_tool_access",
    "tool_access_meta",
]
