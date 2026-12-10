"""Check the command inventory in the published reference's source Markdown."""

import argparse
import os
import re
from pathlib import Path

import pytest

from project_board.client.cli import build_parser


def parser_commands(parser, prefix="pb"):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                command = f"{prefix} {name}"
                yield command
                yield from parser_commands(child, command)


def reference_drift(markdown, commands):
    entries = set(re.findall(r"^\|\s*`(pb [^`]+)`\s*\|", markdown, re.MULTILINE))
    return sorted(commands - entries), sorted(entries - commands)


def test_reference_drift_reports_missing_and_retired_commands():
    markdown = "| `pb worker` | Worker commands |\n| `pb worker retired` | Retired |\n"
    assert reference_drift(markdown, {"pb worker", "pb worker receive"}) == (
        ["pb worker receive"],
        ["pb worker retired"],
    )


def test_command_reference_covers_current_parser():
    reference = os.environ.get("PB_COMMAND_REFERENCE")
    if not reference:
        pytest.skip("set PB_COMMAND_REFERENCE to the wiki command reference Markdown")
    missing, retired = reference_drift(Path(reference).read_text(encoding="utf-8"), set(parser_commands(build_parser())))
    assert not (missing or retired), f"Missing reference entries: {missing}; obsolete reference entries: {retired}"
