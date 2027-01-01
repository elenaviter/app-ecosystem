# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Whether a call of an allowed tool waits for the account's owner, or goes without asking.

For each tool an owner allows they pick one of two: "each time" or "always". The record keeps it beside the tool, together with the
version of the tool it was picked for and with what its server said then that the tool does. A record without any pick is from
before there was one: there only what sends, posts or deletes asks.

What a tool does is its server's own word, and an outside server's word may change after the pick, without changing the tool's
fingerprint. So both words count, the one from then and the one from now, and the stricter of them decides. A word can save a
question or make one necessary. It never allows a tool nobody allowed.

Above the owner's pick stands the project's own table: which tools its admins allow, and for which "always" is the most (``most_of``).
The smaller of the two counts, for a tool that only reads too.

Nothing is read and nothing is written here.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from .account_lender_proof import AS_BEFORE
from .platform_loans import PlatformConnector, is_platform
from .post_question import is_post, posts_to_channel
from .project_account_loan import ProjectAccountLoanError
from .project_account_use import LETTER, TEXT, ProjectAccountRefused

READS, CHANGES, UNSAID, DELETES, SENDS = "reads", "changes", "unsaid", "deletes", "sends"
UPLOADS = "uploads"
_NO_TICK: Mapping[str, str] = {}
# Prefix on a stored tick mark. It distinguishes choices that include files and still apply after the agent has read
# what others wrote from older choices bound to a tick with narrower effects.
_NOBODY_IS_ASKED = "2:"

# The one place that says whether anything is sent or published from an account that is lent to everybody's agents. False: the
# window in which its owner says yes names the agent, and not yet whose agent it is. Then nobody's agent does, not the owner's
# own either; reading goes on. An account for the owner's own agents is another record, and asks.
A_SHARED_ACCOUNT_SENDS = False

_STRICTER = (READS, CHANGES, UNSAID, DELETES, UPLOADS, SENDS)   # each one asks at least where those before it ask


def effect_of_call(connector: Any, tool: str) -> str:
    """What this tool does, as its server says it now. ``SENDS``: it sends or posts. ``UNSAID``: an outside server has no word
    for sending, so of its tools that don't only read nobody knows."""
    if isinstance(connector, PlatformConnector):
        need = connector.entry.needs.get(tool)
        if need is None or need.sends or need.publishes:
            return SENDS
        return UPLOADS if need.uploads else connector.entry.effects.get(tool, CHANGES)
    # a list that changed waits beside the one accepted before, and what the server says now stands in the new one
    said = next((one for one in (*connector.pending_tools, *connector.tools) if one.name == tool), None)
    if said is None:
        return UNSAID
    return DELETES if said.deletes else READS if said.reads is True else UNSAID


def _may_send(connector: Any, effect: str) -> bool:
    """An outside server has no word for sending: there everything may that doesn't only read, also what deletes."""
    return effect == SENDS or (effect != READS and not isinstance(connector, PlatformConnector))


# The one place that says whether anything is sent without a question at all. False: no page offers it, nobody can pick it, and
# what was picked asks.
A_TICK_COUNTS = True


def a_tick_lets(need: Any) -> bool:
    """Whether a project's tick can allow sending, publishing or uploading without a question."""
    return A_TICK_COUNTS and (need.uploads or need.publishes or (need.sends and bool(need.recipients)))


def with_tick(connector: Any, tool: str) -> bool:
    """Whether the project can turn on Always for this tool. Outside tools that change anything also require a tick."""
    if not isinstance(connector, PlatformConnector):
        return A_TICK_COUNTS and _may_send(connector, effect_of_call(connector, tool))
    need = connector.entry.needs.get(tool)
    return need is not None and a_tick_lets(need)


def _has_a_table(connector: Any) -> bool:
    """Whether the project's table counts for this server. For a mailbox it doesn't, whoever keeps it, and only here is it said."""
    return not isinstance(connector, PlatformConnector) or not connector.entry.mailbox


def most_of(connector: Any, allowed: Collection[str] | str | None, ticks: Mapping[str, str] | None) -> dict[str, bool] | None:
    """The project's table for this server: each allowed tool, and whether "always" is allowed for it. A tool that isn't in it isn't
    allowed; a table nobody filled allows none. None: this server has no such table, or not yet, being in use from before there were any."""
    if not _has_a_table(connector) or allowed == AS_BEFORE:
        return None
    return {tool: tool in (ticks or _NO_TICK) for tool in allowed or ()}


def needs_a_list(connector: Any, tool: str) -> bool:
    """Whether "always" also needs a list of whom or where it may write to: a mail its addresses, a post in a channel its channels. What is
    published for everybody has none."""
    return isinstance(connector, PlatformConnector) and with_tick(connector, tool) and (bool(connector.entry.needs[tool].recipients) or is_post(connector.entry, tool))


def writes_to(connector: Any, tool: str) -> str:
    """Where what this tool sends or publishes goes, as its own marks say: ``addresses``, ``channels``, or ``nobody_named`` where everybody
    may see it. Empty for a tool that does neither, and for an outside server's, of which nobody knows."""
    need = connector.entry.needs.get(tool) if isinstance(connector, PlatformConnector) else None
    if need is None or not (need.sends or need.publishes):
        return ""
    return "addresses" if need.recipients else "channels" if is_post(connector.entry, tool) else "nobody_named"


def may_be_always(connector: Any, tool: str, ticks: Mapping[str, str] = _NO_TICK, most: Mapping[str, bool] | None = None) -> bool:
    """Whether this tool can be picked as Always with the project's current tick, where it requires one, and within its table."""
    if most is not None and not most.get(tool):
        return False
    return bool(ticks.get(tool)) if with_tick(connector, tool) else effect_of_call(connector, tool) not in (SENDS, UPLOADS)


def kept_from_shared(connector: Any, tool: str) -> bool:
    """Whether an account lent to everybody's agents doesn't give them this tool: one of our own servers that sends or publishes."""
    return isinstance(connector, PlatformConnector) and platform_tool_kept_from_shared(connector.entry.needs.get(tool))


def platform_tool_kept_from_shared(need: Any) -> bool:
    return need is not None and (posts_to_channel(need) or not A_SHARED_ACCOUNT_SENDS and (need.sends or need.publishes))


def _takes_files(connector: Any, tool: str) -> bool:
    need = connector.entry.needs.get(tool) if isinstance(connector, PlatformConnector) else None
    return need is not None and bool(need.shown_files) and not need.place


def for_page(connector: Any, tool: str) -> dict[str, Any]:
    """``always``: whether it can be picked; ``always_with_tick``: in a project that has ticked it. ``outward``: it sends or posts, or nobody knows, so no "all of them" picks it.
    ``shared``, only ever False: an account lent to everybody's agents doesn't give it. ``still_asks``: when "always" asks after all,
    ``after_mail`` (the agent has read what others wrote) or ``with_file``. ``writes_to``: where it goes (``writes_to``)."""
    effect, always = effect_of_call(connector, tool), may_be_always(connector, tool)
    still = "after_mail" if always and _may_send(connector, effect) else "with_file" if always and _takes_files(connector, tool) else ""
    return {"always": always, **({"always_with_tick": True} if with_tick(connector, tool) else {}), **({"outward": True} if _may_send(connector, effect) else {}),
            **({"shared": False} if kept_from_shared(connector, tool) else {}), **({"still_asks": still} if still else {}),
            **({"writes_to": where} if (where := writes_to(connector, tool)) else {})}


def checked_always(value: Any, tools: Collection[str], connector: Any, ticks: Mapping[str, str] = _NO_TICK,
                   most: Mapping[str, bool] | None = None) -> list[str] | None:
    """The names an owner picked "always" for. None: the page knows no choice, and it counts as a yes from before."""
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(one, str) for one in value) or not set(value) <= set(tools):
        raise ProjectAccountLoanError("project_server_always_invalid")
    if any(not may_be_always(connector, one, ticks, most) for one in value):
        raise ProjectAccountRefused("project_server_always_asks")
    return sorted(set(value))


def ways_of(connector: Any, tools: Mapping[str, str], always: Collection[str] | None,
            ticks: Mapping[str, str] = _NO_TICK) -> dict[str, dict[str, Any]] | None:
    """As the record keeps it: for each tool its version, the pick, and what the server said of it. A pick that needed the
    project's tick keeps the mark of that tick: with another one it is over."""
    if always is None:
        return None
    return {name: {"digest": digest, "always": name in always, "said": effect_of_call(connector, name),
                   **({"tick": _NOBODY_IS_ASKED + ticks[name]} if name in always and name in ticks and (_has_a_table(connector) or with_tick(connector, name)) else {})}
            for name, digest in sorted(tools.items())}


def _picked(loan: Mapping[str, Any], tool: str) -> Mapping[str, Any]:
    """The pick for the tool's version that is allowed now, else nothing."""
    one = (loan.get("ways") or {}).get(tool) or {}
    return one if one.get("digest") and one["digest"] == loan["tools_allowed"].get(tool) else {}


def _effect(loan: Mapping[str, Any], connector: Any, tool: str) -> str:
    now, then = effect_of_call(connector, tool), _picked(loan, tool).get("said")
    return max(now, then, key=_STRICTER.index) if then in _STRICTER else now


def _always(loan: Mapping[str, Any], connector: Any, tool: str, ticks: Mapping[str, str],
            removed: frozenset[str] | None, most: Mapping[str, bool] | None) -> bool:
    if most is not None and not most.get(tool):
        return False
    now = effect_of_call(connector, tool)
    if loan.get("ways") is None:
        return now not in (DELETES, SENDS, UPLOADS) and not _may_send(connector, now)
    one = _picked(loan, tool)
    # picked for a tool that did less: what it does now nobody has said yes to without a question
    if one.get("always") is not True or one.get("said") not in _STRICTER or _STRICTER.index(now) > _STRICTER.index(one["said"]):
        return False
    if now == UPLOADS and one["said"] != UPLOADS:
        return False
    if now == UPLOADS or _may_send(connector, now) or "tick" in one:
        return _approved_tick(loan, connector, tool, ticks, removed)
    return most is None or isinstance(removed, frozenset) and tool not in removed   # the project took "always" back since: it is picked anew


def _ticked(loan: Mapping[str, Any], connector: Any, tool: str, ticks: Mapping[str, str]) -> bool:
    """Whether it was picked under the project's tick of now: then nobody is asked, whatever the agent has read. That holds on for a tool
    that by now does less than what needs a tick."""
    return (with_tick(connector, tool) or A_TICK_COUNTS and not _may_send(connector, effect_of_call(connector, tool))) and (
        bool(ticks.get(tool)) and _picked(loan, tool).get("tick") == _NOBODY_IS_ASKED + ticks[tool])


def _approved_tick(loan: Mapping[str, Any], connector: Any, tool: str, ticks: Mapping[str, str],
                   removed: frozenset[str] | None) -> bool:
    if _ticked(loan, connector, tool, ticks):
        return True
    # An explicit Always from before ticks can use the current tick until its first withdrawal.
    return (with_tick(connector, tool) and bool(ticks.get(tool)) and "tick" not in _picked(loan, tool)
            and isinstance(removed, frozenset) and tool not in removed)


def goes_by_a_tick(loan: Mapping[str, Any], connector: Any, tool: str) -> bool:
    """Whether an unasked call is governed by the project's current tick and its hourly limit."""
    return with_tick(connector, tool) and _always(
        loan, connector, tool, loan.get("without_asking") or _NO_TICK, loan.get("without_asking_removed"), loan.get("most"),
    )


def has_tick_choices(loan: Mapping[str, Any], connector: Any) -> bool:
    """Whether listing this loan needs what the project allows now: its table, ticks and withdrawal history."""
    return loan.get("ways") is None or any(_picked(loan, tool).get("always") is True for tool in loan["tools"])


def always_of(loan: Mapping[str, Any], connector: Any, ticks: Mapping[str, str] = _NO_TICK,
              removed: frozenset[str] | None = None, most: Mapping[str, bool] | None = None) -> list[str]:
    """The choices effective under the project's current ticks, for the page and the agent's list."""
    if connector is None:
        safe = (READS, CHANGES, DELETES) if is_platform(loan.get("connector_id")) else (READS,)
        return sorted(tool for tool in loan["tools"] if (choice := _picked(loan, tool)).get("always") is True
                      and choice.get("said") in safe and "tick" not in choice)
    return sorted(tool for tool in loan["tools"] if _always(loan, connector, tool, ticks, removed, most))


def recipient_choices(loan: Mapping[str, Any], connector: Any) -> list[str]:
    """Recorded Always choices that depend on the recipient list. Removing all recipients ends those choices."""
    return [tool for tool in loan["tools"] if needs_a_list(connector, tool) and _picked(loan, tool).get("always") is True]


def ticks_of(loan: Mapping[str, Any]) -> dict[str, str]:
    """For each sending tool picked for "always" the mark of the tick it was picked under."""
    return {tool: one["tick"].removeprefix(_NOBODY_IS_ASKED) for tool in loan["tools"]
            if (one := _picked(loan, tool)).get("always") is True and str(one.get("tick") or "").startswith(_NOBODY_IS_ASKED)}


def must_ask(loan: Mapping[str, Any], connector: Any, tool: str, *, read: Collection[str] = ()) -> bool:
    """Whether this call waits for the owner's yes. ``read``: what others wrote and this agent was given.

    What sends, posts or uploads asks, unless its owner picked "always" under the project's tick of now (``without_asking``, which the
    application says for this very call). Then it goes, whatever the agent has read and also with a file. To whom it goes, and with what, the door
    looks at. A tool that may send asks after a letter if it lacks an explicit Always choice.
    """
    if isinstance(connector, PlatformConnector) and (need := connector.entry.needs.get(tool)) is not None and need.place:
        return False   # nothing leaves by it, and the call that names the file asks
    effect, ticks = _effect(loan, connector, tool), loan.get("without_asking") or _NO_TICK
    removed = loan.get("without_asking_removed")
    if (LETTER in read and effect != SENDS and _may_send(connector, effect)
            and not _approved_tick(loan, connector, tool, ticks, removed)):
        return True
    return not _always(loan, connector, tool, ticks, removed, loan.get("most"))


__all__ = ["CHANGES", "DELETES", "LETTER", "READS", "SENDS", "TEXT", "UNSAID", "UPLOADS",
           "a_tick_lets", "always_of", "checked_always", "effect_of_call", "for_page", "goes_by_a_tick", "has_tick_choices",
           "kept_from_shared", "may_be_always", "most_of", "must_ask", "needs_a_list", "recipient_choices", "ticks_of", "ways_of", "with_tick", "writes_to"]
