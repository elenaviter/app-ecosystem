# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Whether a call fits its tool's own list of fields, looked at before its account's owner is asked about it.

A person who is asked about a call that its service can only refuse is asked for nothing. So what is certain to be wrong goes back to
the agent at once, with the field's name. Whatever isn't certain goes on, and the service decides as it always did.

Many a service takes "5" for 5, 1 for true, and a list written as text. So a value is wrong only when no such reading of it fits.

An outside service writes its list itself. So nothing of it is followed or run here: no reference, no pattern, and it is
looked into only so far and so long.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from itertools import islice
from typing import Any

from connection_hub.delegated_gateway.models import FieldError, FieldErrorKind, OwnRefusal

from .project_account_use import ProjectAccountRefused

WRONG = "project_server_fields_wrong"
_SAY: dict[FieldErrorKind, str] = {
    "missing": "is missing",
    "unknown": "isn't a field of this tool",
    "kind": "has a value of the wrong kind or size",
}
MOST_NAMED, _DEEP, _MOST, _LOOKS = 8, 3, 100, 5000
_SAID = {"true": True, "t": True, "yes": True, "y": True, "on": True, "false": False, "f": False, "no": False, "n": False, "off": False}
_PLAIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_NUMBER = (int, float)
_KINDS: dict[str, Any] = {
    "string": lambda one: isinstance(one, str), "boolean": lambda one: isinstance(one, bool), "null": lambda one: one is None,
    "number": lambda one: isinstance(one, _NUMBER) and not isinstance(one, bool),
    "integer": lambda one: not isinstance(one, bool) and (isinstance(one, int) or (isinstance(one, float) and one.is_integer())),
    "array": lambda one: isinstance(one, list), "object": lambda one: isinstance(one, Mapping)}


class FieldsWrong(ProjectAccountRefused):
    """The call can't be made as it is written. ``said`` names its fields, for the agent that wrote it."""

    def __init__(self, wrong: list[tuple[str, FieldErrorKind]]) -> None:
        super().__init__(WRONG)
        # a name of an outside service's own list may be a whole sentence: only one that reads as a name is repeated
        told = [f'"{name}" {_SAY[kind]}' if _PLAIN.fullmatch(name) else f"one field {_SAY[kind]}" for name, kind in wrong]
        more = len(told) - MOST_NAMED
        self.said = ("Nothing was sent, and nobody was asked: " + "; ".join(dict.fromkeys(told[:MOST_NAMED]))
                     + (f"; and {more} more" if more > 0 else "") + ". Look at the tool's fields and call it again.")
        named = (FieldError(name, kind) for name, kind in wrong if _PLAIN.fullmatch(name))
        fields = tuple(islice(named, MOST_NAMED))
        self.details = OwnRefusal(WRONG, fields, len(wrong) - len(fields))


def check(schema: Any, arguments: Mapping[str, Any], *, strict: bool, not_looked_at: Iterable[str] = ()) -> None:
    """``FieldsWrong`` where the service would certainly refuse. ``strict``: a field the list doesn't name is wrong too, also when the
    list doesn't say so. ``not_looked_at``: what something else fills in or judges."""
    fields = schema.get("properties") if isinstance(schema, Mapping) and "$ref" not in schema else None   # see ``_fits``
    if not isinstance(fields, Mapping):
        return
    left = set(not_looked_at)
    needed = schema.get("required")
    wrong: list[tuple[str, FieldErrorKind]] = [
        (name, "missing") for name in (needed if isinstance(needed, (list, tuple)) else ())
        if isinstance(name, str) and name not in arguments and name not in left
    ]
    closed = strict or (schema.get("additionalProperties") is False and not schema.get("patternProperties"))
    looks = [_LOOKS]
    for name, value in arguments.items():
        if name in left:
            continue
        if name not in fields:
            if closed:
                wrong.append((name, "unknown"))
        elif not _may_be(fields[name], value, _DEEP, looks):
            wrong.append((name, "kind"))
    if wrong:
        raise FieldsWrong(wrong)


def _readings(value: Any) -> list[Any]:
    """The value, and what else a service may read in it."""
    if isinstance(value, bool):
        return [value, int(value)]
    if isinstance(value, _NUMBER):
        return [value, bool(value)] if value in (0, 1) else [value]
    if not isinstance(value, str):
        return [value]
    found = [value]
    word = value.strip().lower()
    if word in _SAID:
        found.append(_SAID[word])
    for read in (json.loads, float):
        try:
            one = read(value)
        except (ValueError, OverflowError, RecursionError):
            continue
        found += [] if isinstance(one, str) else [one, bool(one)] if isinstance(one, _NUMBER) and one in (0, 1) else [one]
    return found


def _may_be(schema: Any, value: Any, deep: int, looks: list[int]) -> bool:
    """False only where the list certainly doesn't allow this value, however it is read."""
    return any(_fits(schema, one, deep, looks) for one in _readings(value))


def _fits(schema: Any, value: Any, deep: int, looks: list[int]) -> bool:
    """``looks``: how often one call's values are still looked at, all together; then the rest goes on."""
    looks[0] -= 1
    if schema is False:
        return False
    if looks[0] < 0 or not isinstance(schema, Mapping) or "$ref" in schema or not deep:   # what stands beside a reference may not count
        return True
    kinds = schema.get("type")
    kinds = [kinds] if isinstance(kinds, str) else kinds
    if isinstance(kinds, (list, tuple)) and kinds and all(isinstance(one, str) and one in _KINDS for one in kinds):
        if not any(_KINDS[one](value) for one in kinds):
            return False
    allowed = schema.get("enum")
    if isinstance(allowed, (list, tuple)) and value not in allowed:
        return False
    for word in ("anyOf", "oneOf"):
        ways = schema.get(word)
        if isinstance(ways, (list, tuple)) and 0 < len(ways) <= _MOST and not any(_fits(one, value, deep - 1, looks) for one in ways):
            return False
    if isinstance(value, str):
        return _within(schema, "minLength", "maxLength", len(value))
    if isinstance(value, _NUMBER) and not isinstance(value, bool):
        return _within(schema, "minimum", "maximum", value)
    if isinstance(value, list):
        return _within(schema, "minItems", "maxItems", len(value)) and all(
            _may_be(schema.get("items"), one, deep - 1, looks) for one in value[:_MOST])
    return True


def _within(schema: Mapping[str, Any], least: str, most: str, size: float) -> bool:
    low, high = schema.get(least), schema.get(most)
    return not ((_KINDS["number"](low) and size < low) or (_KINDS["number"](high) and size > high))


__all__ = ["FieldsWrong", "WRONG", "check"]
