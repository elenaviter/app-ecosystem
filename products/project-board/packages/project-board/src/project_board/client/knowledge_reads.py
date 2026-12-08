"""W1218: an agent searches and reads PM Center through the project's serving machine.

The operator, 7 Dec 2026 about 23:00Z: "this DOES need deciding tonight and implementing tonight". The coordinator chose
"one serving machine, read through the board": the same path the PM Center console takes.

- **Asking.** ``pb worker knowledge <action>`` sends ``project.core.view.request`` through this agent's relay channel
  (its Card), naming one of the serving machine's reading tools and its input. The board passes it to the project's
  serving machine and answers ``{request_id, state: requested}``.
- **The answer.** The serving machine answers the board. The board sends the answer, or a coded failure, back to the
  asking Card on its live push (``project.core.view.answer.v1``), which is pub/sub and never stored. The relay that
  holds the Card writes it, owner-only, to a one-off file under its state (:func:`hold_answer`). The command takes the
  file once and removes it (:func:`take_answer`). A file nobody took is removed after :data:`ANSWER_KEEP_SECONDS`.
- **Refusals** are plain sentences with their code (:func:`refusal`). Logs carry codes and ids, never an answer.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from ..contract.errors import DomainError

LOGGER = logging.getLogger("project_board.relay.knowledge_reads")

ANSWER_KIND = "project.core.view.answer.v1"
ANSWER_HOOK_PREFIX = "problem-board.core-view-answer:"
ANSWER_FOLDER = Path(".problem-board") / "core-view-answers"
ANSWER_KEEP_SECONDS = 120.0
ANSWER_MAX_BYTES = 1_200_000          # the board's 1 MiB answer cap plus its envelope
DEFAULT_TIMEOUT_SECONDS = 30.0
POLL_SECONDS = 0.1
SEARCH_LIMIT = 20

_REQUEST_ID = re.compile(r"^cv_[0-9a-f]{8,64}$")

# action -> the serving machine's reading tool
ACTIONS = {
    "search": "knowledge_search",
    "read": "knowledge_read",
    "browse": "knowledge_browse",
    "journal": "journal_search",
    "journal-read": "journal_read",
    "journal-write": "journal_write",
}

# What an agent reads for each code, in plain words; the code is printed with it.
REFUSALS = {
    "work_core_view_no_machine": "No machine is serving PM Center for this project right now.",
    "work_core_view_relay_not_listening": "The machine that serves PM Center isn't listening right now; try again soon.",
    "work_core_view_machine_renewing": "PM Center is picking up new settings; try again in half a minute.",
    "work_core_view_switching_machine": "PM Center is switching to its stand-in machine; try again in a moment.",
    "work_core_view_agent_tool_invalid": "The board doesn't pass this read to an agent.",
    "work_core_view_session_required": "The board doesn't take agents' PM Center reads yet; it needs an update.",
    "work_user_identity_required": "The board doesn't take agents' PM Center reads yet; it needs an update.",
    "core_view_not_set_up": "PM Center isn't set up for this project yet.",
    "core_view_package_missing": "The serving machine needs a pb update to serve PM Center.",
    "knowledge_answer_timeout": ("No answer came in time: the serving machine may be slow, or this machine's relay "
                                 "may have restarted and missed it. Try again."),
    "knowledge_answer_unreadable": "The answer arrived damaged; try again.",
}


def _native(op: str, **fields: Any) -> dict[str, Any]:
    """A knowledge tool's input as PM Center's reader takes it (knowledge/backend/api.schema.json, ``request``): the
    console's own form. The serving machine adds the index pin it serves (the live check, 8 Dec: the reader refused
    a bare input with "Knowledge operation differs from the selected tool")."""

    import uuid

    return {"schema_version": "1.0", "record_type": "knowledge_request", "request_id": f"k{uuid.uuid4().hex[:24]}",
            "op": op, **fields}


def tool_input(action: str, terms: list[str], *, node: str = "", limit: int = SEARCH_LIMIT,
               entity: str = "item") -> tuple[str, dict]:
    """(tool, input) for one command; raises DomainError for a missing or unknown argument."""

    tool = ACTIONS.get(action)
    if tool is None:
        raise DomainError("work_knowledge_action_invalid", f"Use one of: {', '.join(ACTIONS)}.", status=400)
    text = " ".join(str(t) for t in terms).strip()
    limit = max(1, min(int(limit or SEARCH_LIMIT), SEARCH_LIMIT))
    if action == "search" and not text:
        raise DomainError("work_knowledge_query_missing", "Name the words to search for.", status=400)
    if action in {"read", "journal-read"} and not text:
        raise DomainError("work_knowledge_id_missing",
                          "Name what to read: an id from search, or a journal path from journal.", status=400)
    if action == "search":
        payload: dict[str, Any] = _native("search", query=text, mode="lexical", limit=limit)
        if node:
            payload["filters"] = {"product_tree": [node]}
        return tool, payload
    if action == "read":
        if entity not in {"item", "test"}:
            raise DomainError("work_knowledge_entity_invalid", "--entity is item or test.", status=400)
        return tool, _native("read", entity=entity, id=text)
    if action == "browse":
        return tool, _native("browse", folder=text, limit=limit)
    if action == "journal":
        payload = {"limit": limit}
        if text:
            payload["query"] = text
        if node:
            payload["node"] = node
        return tool, payload
    return tool, {"path": text}


# --- the relay's half: hold a pushed answer for the waiting command ----------------------------------------------

def answer_folder(field_root: str | Path) -> Path:
    return Path(field_root).expanduser() / ANSWER_FOLDER


def is_answer_event(event: Any) -> bool:
    """Whether ``event`` is a pushed PM Center answer for an agent; never raises."""

    try:
        data = event.get("data") if isinstance(event.get("data"), Mapping) else event
        return str(data.get("kind") or "") == ANSWER_KIND
    except Exception:  # noqa: BLE001 - not a mapping: not an answer
        return False


def answer_event(event: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]] | None:
    """(project_ref, request_id, payload) of a pushed answer, or None when it is not one or names no valid request."""

    data = event.get("data") if isinstance(event.get("data"), Mapping) else event
    if str(data.get("kind") or "") != ANSWER_KIND:
        return None
    refs = data.get("refs") if isinstance(data.get("refs"), Mapping) else {}
    request_id, project_ref = str(refs.get("request_id") or ""), str(refs.get("project_ref") or "")
    payload = data.get("payload")
    if not _REQUEST_ID.fullmatch(request_id) or not project_ref.startswith("work:project:") \
            or not isinstance(payload, Mapping):
        return None
    return project_ref, request_id, dict(payload)


def hold_answer(field_root: str | Path, request_id: str, payload: Mapping[str, Any], *,
                now: Callable[[], float] = time.time) -> bool:
    """Write one pushed answer, owner-only, for the command waiting on ``request_id``; False when it can't be held."""

    if not _REQUEST_ID.fullmatch(str(request_id or "")):
        return False
    folder = answer_folder(field_root)
    try:
        body = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        if len(body) > ANSWER_MAX_BYTES:
            LOGGER.warning("Problem Board knowledge read outcome=refused code=knowledge_answer_too_large request=%s "
                           "bytes=%s", request_id, len(body))
            return False
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        sweep_answers(field_root, now=now)
        target = folder / f"{request_id}.json"
        partial = folder / f".{request_id}.{os.getpid()}.part"
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
        os.replace(partial, target)
    except OSError as exc:
        LOGGER.warning("Problem Board knowledge read outcome=failed code=knowledge_answer_unheld request=%s error=%s",
                       request_id, type(exc).__name__)
        return False
    LOGGER.info("Problem Board knowledge read outcome=held code=- request=%s bytes=%s", request_id, len(body))
    return True


def sweep_answers(field_root: str | Path, *, now: Callable[[], float] = time.time) -> int:
    """Remove answers no command took within :data:`ANSWER_KEEP_SECONDS`; returns how many."""

    folder = answer_folder(field_root)
    removed = 0
    try:
        entries = list(folder.iterdir())
    except OSError:
        return 0
    cutoff = now() - ANSWER_KEEP_SECONDS
    for entry in entries:
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
                removed += 1
        except OSError:
            continue
    return removed


# --- the command's half -------------------------------------------------------------------------------------------

def take_answer(field_root: str | Path, request_id: str) -> dict[str, Any] | None:
    """The held answer for ``request_id``, read once and removed; None while it hasn't arrived."""

    target = answer_folder(field_root) / f"{request_id}.json"
    try:
        body = target.read_bytes()
    except FileNotFoundError:
        return None
    try:
        target.unlink()
    except OSError:
        pass
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise refusal_error("knowledge_answer_unreadable", details={"request_id": request_id}) from None
    if not isinstance(value, dict):
        raise refusal_error("knowledge_answer_unreadable", details={"request_id": request_id})
    return value


def wait_for_answer(field_root: str | Path, request_id: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS,
                    clock: Callable[[], float] = time.monotonic,
                    sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Wait at most ``timeout`` seconds for the answer to ``request_id``; raises DomainError on a timeout or a
    failure the serving machine sent."""

    deadline = clock() + max(1.0, float(timeout))
    while True:
        answer = take_answer(field_root, request_id)
        if answer is not None:
            break
        if clock() >= deadline:
            raise refusal_error("knowledge_answer_timeout", details={"request_id": request_id})
        sleep(POLL_SECONDS)
    if str(answer.get("state") or "") == "failed":
        raise refusal_error(str(answer.get("code") or "core_view_failed"), reason=str(answer.get("reason") or ""),
                            details={"request_id": request_id})
    return answer


def refusal(code: str, reason: str = "") -> str:
    """The plain sentence for a code: the board's or machine's own reason when it sent one, else ours."""

    return REFUSALS.get(code) or reason or "The read didn't complete; try again."


def refusal_error(code: str, *, reason: str = "", details: Mapping[str, Any] | None = None) -> DomainError:
    return DomainError(code, refusal(code, reason), status=409, details=dict(details or {}))


# --- the brief output -----------------------------------------------------------------------------------------------

_LIST_KEYS = ("hits", "items", "results", "children", "entries", "articles", "nodes_list")


def _content(answer: Mapping[str, Any]) -> Any:
    """The viewer's structured result inside the MCP answer, else its first text block parsed or as text."""

    result = answer.get("answer") if isinstance(answer.get("answer"), Mapping) else answer
    if isinstance(result.get("structuredContent"), (Mapping, list)):
        return result["structuredContent"]
    for block in result.get("content") or []:
        if isinstance(block, Mapping) and block.get("type") == "text":
            text = str(block.get("text") or "")
            try:
                return json.loads(text)
            except ValueError:
                return text
    return result


def _one_line(value: Any, width: int = 160) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def render_brief(action: str, answer: Mapping[str, Any]) -> str:
    """Readable lines for the agent: one per hit (id or path, title, one-line summary, node), or the item's text."""

    content = _content(answer)
    if isinstance(content, str):
        return content
    if action == "journal-write" and isinstance(content, Mapping):
        where = content.get("pr_url") or content.get("commit") or content.get("branch") or content.get("host") or ""
        return f"{content.get('outcome') or 'written'}: {content.get('path') or '-'} {where}".rstrip()
    if action == "read" and isinstance(content, Mapping) and isinstance(content.get("results"), list):
        # A read answers {results: [the item]}: show the item itself.
        found = [row for row in content["results"] if isinstance(row, Mapping)]
        if not found:
            return "Nothing found."
        content = found[0]
        title = content.get("title") or content.get("name") or ""
        text = content.get("body") or content.get("text") or content.get("markdown") or content.get("content") or ""
        if text:
            return (f"# {title}\n\n" if title else "") + str(text)
    if isinstance(content, Mapping):
        listed = next((content[key] for key in _LIST_KEYS if isinstance(content.get(key), list)), None)
    else:
        listed = content if isinstance(content, list) else None
    lines: list[str] = []
    if listed is not None:
        for row in listed:
            if not isinstance(row, Mapping):
                lines.append(_one_line(row))
                continue
            ident = row.get("id") or row.get("path") or row.get("entry_ref") or row.get("folder") or ""
            title = row.get("title") or row.get("name") or ""
            summary = row.get("summary") or row.get("snippet") or row.get("description") or ""
            nodes = row.get("product_tree") or row.get("node") or ""
            if isinstance(nodes, list):
                nodes = ", ".join(str(n) for n in nodes[:3])
            line = f"{ident}  {_one_line(title, 100)}".rstrip()
            if summary:
                line += f"\n    {_one_line(summary)}"
            if nodes:
                line += f"\n    node: {nodes}"
            lines.append(line)
        if isinstance(content, Mapping):
            more = content.get("next_cursor")
            total = content.get("total")
            if total is not None:
                lines.append(f"({len(listed)} shown of {total})")
            elif more:
                lines.append(f"({len(listed)} shown; more exist)")
        return "\n".join(lines) if lines else "Nothing found."
    if isinstance(content, Mapping):
        title = content.get("title") or ""
        text = content.get("text") or content.get("body") or content.get("content") or content.get("markdown") or ""
        if text:
            head = f"# {title}\n\n" if title else ""
            return head + str(text)
    return json.dumps(content, ensure_ascii=False, indent=2, default=str)


__all__ = [
    "ACTIONS", "ANSWER_HOOK_PREFIX", "ANSWER_KIND", "answer_event", "hold_answer", "is_answer_event", "refusal",
    "refusal_error", "render_brief", "sweep_answers", "take_answer", "tool_input", "wait_for_answer",
]
