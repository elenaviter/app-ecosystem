# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A person says yes only to what they can see: a call with anything else is refused and never waits."""

import base64

import pytest

from hub_services import hub_service

shown = hub_service("shown_whole")
REFUSED = hub_service("project_account_use").ProjectAccountRefused


def hides(arguments):
    with pytest.raises(REFUSED, match=f"^{shown.REASON}$") as said:
        shown.shown_whole(arguments)
    return str(said.value)


@pytest.mark.parametrize("arguments", [
    {}, {"to": ["ana@example.test"], "subject": "Zwei Regale, größer", "text": "Hello,\r\n\tsee [the list](https://example.test/a?b=c).\n"},
    {"text": "日本語のテキスト " * 500}, {"text": "שלום, это тест, नमस्ते"}, {"text": "Done ✔️ and ❤️"}, {"text": "Cafe\u0301"},
    {"pages": [{"properties": {"title": "A", "number": 3, "open": True, "none": None}, "rows": [[1, 2.5]]}]},
    {"text": "word " * 15_000}, {"link": "https://example.test/" + "a" * 1_500}])
def test_ordinary_values_can_be_shown(arguments):
    assert shown.shown_whole(arguments) == []


@pytest.mark.parametrize("sign", [
    "\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad", "\u202e", "\u2066", "\u200f", "\u061c", "\u2028", "\u0000", "\u0007", "\u001b",
    "\u007f", "\u3164", "\u2800", "\u115f", "\u034f", "\ufe01", "\U000e0101", "\U000e0041", "\ue000", "\ud800"],
    ids=lambda sign: f"{ord(sign):x}")
def test_what_nobody_sees_is_refused_wherever_it_stands(sign):
    for arguments in ({"subject": f"Hello{sign}"}, {"text": f"a{sign}b"}, {"to": ["ana@example.test", f"b{sign}en@example.test"]},
                      {"page": {"rows": [{"cell": f"x{sign}"}]}}, {f"na{sign}me": "x"}):
        assert "example.test" not in hides(arguments)


def test_a_sign_for_color_counts_only_after_something_visible():
    for text in ("\ufe0f", " \ufe0f", "\n\ufe0f", "❤\ufe0f\ufe0f", "❤\ufe0f\ufe0e"):
        hides({"text": text})


def test_a_file_written_as_text_is_refused():
    content = base64.b64encode(bytes(range(256)) * 8).decode()
    hides({"attachments": [{"name": "list.txt", "content": content}]})
    hides({"text": f"see data:text/plain;base64,{content}"})
    hides({"text": base64.urlsafe_b64encode(bytes(range(256)) * 8).decode()})
    hides({"content": b"bytes"})


def test_more_than_anybody_reads_is_refused():
    hides({"text": "word " * 21_000})
    hides({"parts": ["word " * 5_000] * 5})
    hides({"rows": [1] * 2_001})
    deep = "x"
    for _ in range(30):
        deep = [deep]
    hides(deep)
