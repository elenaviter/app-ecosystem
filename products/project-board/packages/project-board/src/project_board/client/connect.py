"""W1147: `pb connect <board endpoint> <join id>`, the command behind the board's one copy line.

A person opens "Add your first agent" (or connects a machine for PM Center) on the board, and the board shows one
line: the published install followed by `pb connect` with the board's MCP endpoint and a join id. The join id is
single-use, lives 30 minutes, is bound to that person and project, and can only ask: it grants nothing.

On the machine this command:

1. checks the line (the endpoint's shape and the join id's form) before anything runs;
2. reads what the line is for, from the board's public `project_join_info`: the kind (``worker`` adds an agent,
   ``resident`` connects a machine with no agent) and the project;
3. hands the join to the step for that kind, which runs the device approval with its prompt sent to the board
   (`project_join_report`, reached without a Card) and closes the join with the Card the approval made.

The person sees plain progress lines only: never the join id, a code, a link or an internal address. Every outcome
is logged with its code and a short hash of the join id (`join.join_fingerprint`), never the id.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

from ..contract.errors import DomainError
from .join import checked_join_id, join_fingerprint

logger = logging.getLogger("project_board.relay.connect")

KINDS = ("worker", "resident")
INFO_OPERATION = "project_join_info"
REPORT_OPERATION = "project_join_report"
# KDCube serves a bundle's public operations at /bundles/{tenant}/{project}/{bundle}/public/{operation}, next to its
# public MCP at .../public/mcp/<widget>. The board's endpoint in the copy line names both.
_ENDPOINT = re.compile(
    r"^(?P<base>https?://[^/?#]+/api/integrations/bundles/[^/]+/[^/]+/[^/]+/public)/mcp/problem_board/?$"
)
LINE_INCOMPLETE = "This line is not complete. Copy the whole line from the board again."
BOARD_UNREACHABLE = "The board did not answer. Check this machine's network and run the line again."

# (url, json body) -> the decoded JSON answer; raises OSError when the board cannot be reached.
PostJson = Callable[[str, Mapping[str, Any]], Any]


@dataclass(frozen=True)
class Line:
    """The two values of a copy line, checked."""

    endpoint: str
    public_base: str
    join_id: str

    @property
    def join(self) -> str:
        return join_fingerprint(self.join_id)


def _log(outcome: str, code: str, join: str, **fields: Any) -> None:
    extra = "".join(f" {key}={value}" for key, value in fields.items())
    (logger.info if not code else logger.warning)(
        "Problem Board connect outcome=%s code=%s join=%s%s", outcome, code or "-", join, extra)


def read_line(endpoint: str, join_id: str) -> Line:
    """The board endpoint and join id from the copy line, refused before any call when either is malformed."""

    value = str(endpoint or "").strip()
    match = _ENDPOINT.fullmatch(value)
    if match is None:
        _log("refused", "work_connect_endpoint_invalid", "-", step="line")
        raise DomainError("work_connect_endpoint_invalid", LINE_INCOMPLETE, status=400)
    return Line(endpoint=value.rstrip("/"), public_base=match.group("base"), join_id=checked_join_id(join_id))


def post_json(url: str, body: Mapping[str, Any]) -> Any:
    request = urllib.request.Request(
        url,
        data=json.dumps(dict(body)).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return json.loads(reply.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        # A public operation answers its refusals inside a 200; any other status is the platform's, read if JSON.
        try:
            return json.loads(exc.read().decode("utf-8") or "{}")
        except ValueError:
            raise OSError(f"http {exc.code}") from None


def public_call(line: Line, operation: str, payload: Mapping[str, Any], *, post: PostJson = post_json) -> dict[str, Any]:
    """One call to the board's public operation, without a Card. A refusal is raised with the board's code."""

    try:
        answer = post(f"{line.public_base}/{operation}", payload)
    except (OSError, ValueError) as exc:
        _log("failed", "work_connect_board_unreachable", line.join, step=operation, error=type(exc).__name__)
        raise DomainError("work_connect_board_unreachable", BOARD_UNREACHABLE, status=503) from None
    if not isinstance(answer, Mapping):
        _log("failed", "work_connect_answer_invalid", line.join, step=operation)
        raise DomainError("work_connect_answer_invalid", BOARD_UNREACHABLE, status=502)
    if not answer.get("ok"):
        code = str(answer.get("code") or "work_connect_refused")
        _log("refused", code, line.join, step=operation)
        raise DomainError(code, str(answer.get("message") or LINE_INCOMPLETE), status=int(answer.get("status") or 409))
    return {key: value for key, value in answer.items() if key != "ok"}


# The step for one kind: (line, info, say) -> the step's result. `say` prints one progress line for the person.
Step = Callable[[Line, Mapping[str, Any], Callable[[str], None]], Awaitable[Mapping[str, Any]]]


async def connect(
    line: Line,
    *,
    steps: Mapping[str, Step],
    say: Callable[[str], None],
    post: PostJson = post_json,
) -> dict[str, Any]:
    """Read what the line is for, then run the step for its kind. The join id never leaves in the result."""

    say("Checking the line from the board…")
    info = await asyncio.to_thread(public_call, line, INFO_OPERATION, {"join_id": line.join_id}, post=post)
    kind = str(info.get("kind") or "")
    if kind not in KINDS or kind not in steps or not str(info.get("project_ref") or ""):
        _log("refused", "work_connect_kind_unsupported", line.join, step="info", kind=kind or "-")
        raise DomainError("work_connect_kind_unsupported",
                          "This version of pb can't use this line. Update pb and run the line again.", status=409)
    _log("read", "", line.join, step="info", kind=kind)
    result = dict(await steps[kind](line, info, say))
    result.pop("join_id", None)
    _log("done", "", line.join, step=kind)
    return {**result, "kind": kind, "project_ref": str(info.get("project_ref") or ""), "join": line.join}


def report_call(line: Line, *, post: PostJson = post_json) -> Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]]:
    """The `report` that `join.authorize_with_join` sends its one prompt through: public, without a Card."""

    async def report(payload: Mapping[str, Any]) -> dict[str, Any]:
        # Off the event loop: the device flow keeps polling the Hub while the board takes the report.
        return await asyncio.to_thread(public_call, line, REPORT_OPERATION, payload, post=post)

    return report


__all__ = ["Line", "connect", "post_json", "public_call", "read_line", "report_call"]
