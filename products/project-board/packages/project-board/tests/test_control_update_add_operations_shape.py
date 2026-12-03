"""project.control.update: the add-only selector's public shape (a complete example; target, catalog and key required)."""

from __future__ import annotations

import json

import pytest

from project_board.contract.operation_shapes import operation_call_problems, operation_example

PROJECT = "work:project:p"


def _example() -> dict:
    command = operation_example("project.control.update")
    return json.loads(command.split("--payload-json '", 1)[1].rstrip("'"))


def _fields(payload: dict) -> set[tuple[str, str]]:
    return {(row["field"], row["problem"]) for row in operation_call_problems("project.control.update", PROJECT, payload)}


def test_the_generated_example_is_a_complete_valid_add_request():
    example = _example()
    assert set(example) == {"control_id", "expected_revision", "catalog_version", "add_operations", "idempotency_key"}
    assert _fields(example) == set()


@pytest.mark.parametrize("changes", [{}, {"composition_mode": "or"}], ids=["empty", "filled"])
def test_changes_beside_add_operations_is_refused_by_presence(changes):
    assert ("add_operations | changes", "one_of") in _fields({**_example(), "changes": changes})


@pytest.mark.parametrize("field", ["control_id", "catalog_version", "idempotency_key"])
def test_add_operations_requires_its_target_catalog_and_key(field):
    payload = {key: value for key, value in _example().items() if key != field}
    assert (field, "missing") in _fields(payload)


@pytest.mark.parametrize("revision", [None, 0, "3"])
def test_add_operations_requires_an_integer_revision(revision):
    payload = {**_example(), "expected_revision": revision}
    assert ("expected_revision", "type") in _fields(payload)


@pytest.mark.parametrize("operations", [[""], ["a", 3], "project.knowledge.set"])
def test_add_operations_must_be_a_list_of_names(operations):
    assert ("add_operations", "type") in _fields({**_example(), "add_operations": operations})


def test_the_changes_selector_is_unchanged():
    assert _fields({"expected_revision": 3, "changes": {"composition_mode": "or"}}) == set()
