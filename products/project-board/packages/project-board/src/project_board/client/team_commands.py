"""W1250: a team's own commands, listed from the project's utility records.

A team adds a command to the board by giving one of its utility records a ``command`` block (PM Center's built-in
Utility kind): a name dotted with the team's prefix first, one line saying what it does, its inputs, who may run it
and the contract it is written against. ``pb worker commands`` lists them, read through the project's serving machine
like every PM Center read; ``pb do <name>`` (the next slice) runs one through ``pb worker run-utility``, with the
utility's own approval of its code and secrets.

The operator approved the design on 8 Dec 2026: "i approve design as is until it keeps the idea of closed code and
ability to call something with pb and can leevrage the project secrets".

A command pb could not run as listed is refused here by name, with its code, never silently dropped: a name that is
malformed, that starts with one of pb's own command names, or that two records claim, and a contract this pb doesn't
know.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from .knowledge_reads import _native

CONTRACT = "pb-extension/1"
COMPONENT = "records/utility"
PAGE_LIMIT = 50
MAX_PAGES = 4
NAME = re.compile(r"^[a-z][a-z0-9-]*(\.[a-z][a-z0-9-]*)+$")
DEFAULT_WHO = ("members",)


def browse_input(cursor: str = "") -> dict[str, Any]:
    """The flat browse of every current utility record, one page."""

    value = _native("browse", mode="flat", text="", limit=PAGE_LIMIT,
                    filters={"components": [COMPONENT], "statuses": ["current"]})
    if cursor:
        value["cursor"] = cursor
    return value


def read_input(record_id: str) -> dict[str, Any]:
    return _native("read", entity="item", id=record_id)


def structured(answer: Mapping[str, Any]) -> Mapping[str, Any]:
    """The reader's own answer inside a held PM Center answer, or {}.

    A refusal arrives as an ordinary answer with ``isError`` (the serving machine publishes the viewer's refusal as it
    is, most often ``core_view_snapshot_not_ready`` after each merge until its warm-up ends), so it is raised here with
    its code, never read as an empty list (claude-e-main's review of #1363)."""

    from ..contract.errors import DomainError
    from .knowledge_reads import refusal

    mcp = answer.get("answer") if isinstance(answer.get("answer"), Mapping) else {}
    content = mcp.get("structuredContent") if isinstance(mcp.get("structuredContent"), Mapping) else {}
    if mcp.get("isError"):
        code = str(content.get("code") or "core_view_read_refused")
        raise DomainError(code, refusal(code, str(content.get("message") or "")), status=409,
                          details={"request_id": str(answer.get("request_id") or "")})
    return content


def browse_page(content: Mapping[str, Any]) -> tuple[list[str], str]:
    """(the record ids on this page, the next page's cursor or "")."""

    ids = []
    for row in content.get("results") or []:
        if isinstance(row, Mapping) and row.get("kind") != "folder" and str(row.get("id") or ""):
            ids.append(str(row["id"]))
    return ids, str(content.get("next_cursor") or "")


def front_matter(content: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The one record a read returned, its front matter; None when the read found nothing."""

    results = [r for r in content.get("results") or [] if isinstance(r, Mapping)]
    if not results or not isinstance(results[0].get("front_matter"), Mapping):
        return None
    return results[0]["front_matter"]


def reserved_names(parser: Any) -> frozenset[str]:
    """pb's own command names, top level and under ``worker``: a team's command may not start with one."""

    names: set[str] = set()

    def choices(p: Any) -> Iterable[tuple[str, Any]]:
        for action in getattr(p, "_actions", []):
            sub = getattr(action, "choices", None)
            if isinstance(sub, Mapping):
                yield from sub.items()

    for name, sub in choices(parser):
        names.add(name)
        if name == "worker":
            names.update(child for child, _ in choices(sub))
    names.update({"pb", "do"})
    return frozenset(names)


def _text(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def command_list(records: Iterable[tuple[str, Mapping[str, Any]]], reserved: Iterable[str]) -> dict[str, Any]:
    """The project's commands from (record id, front matter) pairs: {"commands": [...], "refused": [...]}.

    Each command carries what ``pb do`` needs to run it through run-utility (the utility's id, code reference and
    secret names), never a secret's value: a record holds only names.
    """

    reserved = frozenset(reserved)
    candidates: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for record_id, fm in records:
        block = fm.get("command")
        if not isinstance(block, Mapping):
            continue
        name = str(block.get("name") or "")

        def refuse(code: str, reason: str) -> None:
            refused.append({"utility_id": record_id, "name": name, "code": code, "reason": reason})

        if str(block.get("contract") or "") != CONTRACT:
            refuse("command_contract_unknown",
                   f"It is written against {block.get('contract') or 'no contract'}; this pb runs {CONTRACT} only.")
            continue
        if not NAME.fullmatch(name) or len(name) > 64:
            refuse("command_name_invalid", "A name is lowercase and dotted, the team's own prefix first "
                                           "(tasks.estimate).")
            continue
        if name.split(".", 1)[0] in reserved:
            refuse("command_name_reserved",
                   f"It starts with {name.split('.', 1)[0]!r}, one of pb's own command names.")
            continue
        who = [str(w) for w in block.get("who") or [] if str(w or "").strip()] or list(DEFAULT_WHO)
        candidates.append({
            "name": name,
            "summary": _text(block.get("summary"), 200),
            "inputs": _text(block.get("inputs"), 500),
            "who": who,
            "utility_id": record_id,
            "code": str(fm.get("code") or ""),
            "secrets": [str(s) for s in fm.get("secrets") or [] if str(s or "").strip()],
            "contract": CONTRACT,
        })
    claims: dict[str, list[str]] = {}
    for command in candidates:
        claims.setdefault(command["name"], []).append(command["utility_id"])
    commands = []
    for command in candidates:
        holders = claims[command["name"]]
        if len(holders) > 1:
            others = ", ".join(h for h in holders if h != command["utility_id"])
            refused.append({"utility_id": command["utility_id"], "name": command["name"], "code": "command_name_taken",
                            "reason": f"{others} claims the same name; neither runs until one is renamed."})
            continue
        commands.append(command)
    commands.sort(key=lambda c: c["name"])
    refused.sort(key=lambda r: (r["name"], r["utility_id"]))
    return {"commands": commands, "refused": refused}


def render_brief(result: Mapping[str, Any]) -> str:
    """One line per command (name, inputs, what it does), then each refusal with its code."""

    lines = []
    for c in result.get("commands") or []:
        inputs = f" {c['inputs']}" if c.get("inputs") else ""
        who = "" if list(c.get("who") or []) == list(DEFAULT_WHO) else f"  [{', '.join(c['who'])}]"
        lines.append(f"pb do {c['name']}{inputs}  {c.get('summary', '')}{who}")
    if not lines:
        lines.append("No commands in this project yet.")
    for r in result.get("refused") or []:
        lines.append(f"refused {r.get('name') or '-'} ({r.get('utility_id')}): {r.get('reason')} ({r.get('code')})")
    return "\n".join(lines)


__all__ = [
    "COMPONENT", "CONTRACT", "browse_input", "browse_page", "command_list", "front_matter", "read_input",
    "render_brief", "reserved_names", "structured",
]
