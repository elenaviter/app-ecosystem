# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A person's yes to a tool that a server of this platform says itself, with the access it needs.

Such a yes is bound to two things: what the tool is (its name, its words, its form) and which access it asks for. The record
holds both, side by side (``tools_allowed``, ``access_allowed``). When one of them changes, the yes no longer counts and its
person says it again. The tool's own fingerprint stays what it was: a tool's name at the gateway is made of it.

A yes from before knew nothing of the access. It goes over once, without a word of anybody, when the server asks for no more than
that yes was given for. The measure is the loan's own Card: the rights at the server and at the account that it holds, also after
its access has run out. A tool that says to whom it writes, or which arguments no agent may use, never goes over: the Card
doesn't say what was agreed about those. Neither does one whose Card is gone or can't say. Those stop until their person says yes
again.

Going over is no change of the yes: its revision and its date stay, and no Card gets a right by it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from connection_hub.delegated_credentials.catalog.descriptors import same_server_access, yes_to_files
from connection_hub.delegated_gateway.models import canonical_digest

LOGGER = logging.getLogger("kdcube.connection_hub.said_yeses")


def yes_digest(descriptor_digest: str, access_digest: str) -> str:
    """One fingerprint for both. Of a tool whose access the settings say, it is the tool's own."""
    return canonical_digest(["yes", descriptor_digest, access_digest]) if access_digest else descriptor_digest


def agreed(loan: Mapping[str, Any], entry: Any, tool: str) -> bool:
    """Whether the yes was given for the access the tool asks for now. For a tool of the settings there is nothing to compare."""
    given = str((loan.get("access_allowed") or {}).get(tool) or "")
    needs = (getattr(entry, "needs", None) or {}).get(tool)
    return tool not in entry.said or given == entry.said[tool] or same_server_access(
        given, entry.said[tool], (needs.shown_files or needs.closed_files) if needs is not None else ())


def agreed_to_files(loan: Mapping[str, Any], entry: Any, tool: str) -> bool:
    """Whether this yes was given when the tool already took files. One from before goes on for everything else."""
    return tool not in entry.said or yes_to_files(str((loan.get("access_allowed") or {}).get(tool) or ""), entry.said[tool])


def file_places(entry: Any, file_tools: Iterable[str]) -> list[str]:
    """Choose one upload companion covered by an approved file-taking tool.

    A sending tool can share its place with a draft when both actions are
    approved. Clients that know one place per service can use that same place.
    """
    needs = (entry.needs[tool] for tool in file_tools)
    rights = [(set(need.grants), set(need.claims), need.sends) for need in needs]
    places: list[str] = []
    sending: list[str] = []
    for tool, need in entry.needs.items():
        if not need.place:
            continue
        matching = [
            sends for grants, claims, sends in rights
            if grants.issuperset(need.grants) and claims.issuperset(need.claims)
        ]
        if matching:
            places.append(tool)
        if any(matching):
            sending.append(tool)
    preferred = sending or places
    if len(preferred) > 1:   # a tool with wider rights fits several: the place with just the rights of one of them is its own
        own = [(grants, claims) for grants, claims, sends in rights if sends or not sending]
        preferred = [tool for tool in preferred if (set(entry.needs[tool].grants), set(entry.needs[tool].claims)) in own]
        if len(preferred) != 1:
            LOGGER.warning("[connection-hub.said-yeses] no upload place: %s fit equally well, none alone", len(sending or places))
            return []
    return preferred


def counting(loan: Mapping[str, Any], entry: Any) -> list[str]:
    """The allowed tools a Card may be made for. One the server says itself is among them only as it was agreed to: a Card
    that is renewed takes its rights from what the server asks for now, and must not get more by that."""
    own = sorted(tool for tool in loan["tools_allowed"] if tool in entry.needs and agreed(loan, entry, tool))
    # the owner's side only: whether the project lets files go now is the door's to say, else each call would make another Card
    files = (
        tool for tool in own
        if (entry.needs[tool].shown_files or entry.needs[tool].closed_files)
        and agreed_to_files(loan, entry, tool)
    )
    return sorted({*own, *file_places(entry, files)})


def access_of(entry: Any, tools: Iterable[str]) -> dict[str, str]:
    """What a yes to these tools is bound to beside the tools themselves."""
    return {tool: entry.said[tool] for tool in tools if tool in entry.said}


def _no_more(entry: Any, tool: str, held: Mapping[str, Any]) -> bool:
    needs = entry.needs.get(tool)
    if needs is None or needs.sends or needs.publishes or needs.recipients or needs.not_given or not needs.grants or not needs.claims:
        return False
    # the server gets no right at a mailbox this app reads itself, and its Card has none
    account = not held["claims"] if needs.our_reader else set(needs.claims) <= set(held["claims"])
    return account and tool in held["tools"] and set(needs.grants) <= set(held["grants"])


async def gone_over(loan: Mapping[str, Any], entry: Any, *, cards: Any, records: Any) -> Mapping[str, Any]:
    """The record as it counts now: with its earlier yeses bound to the access too, where they may be. Raises when the Card or
    the record can't be read: then nobody knows, and nothing is said about the yes."""
    known = loan.get("access_allowed") or {}
    earlier = [tool.name for tool in entry.tools if tool.name in entry.said and tool.name not in known
               and loan["tools_allowed"].get(tool.name) == tool.descriptor_digest]
    held = await cards.holds(loan, entry) if earlier else None
    over = access_of(entry, [tool for tool in earlier if held is not None and _no_more(entry, tool, held)])
    return (await records.goes_over(loan, over) or loan) if over else loan


__all__ = ["access_of", "agreed", "agreed_to_files", "counting", "gone_over", "yes_digest"]
