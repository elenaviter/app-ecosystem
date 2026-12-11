"""A refusal that carries a wait says when to try again, as a clock time, on its own line."""

from __future__ import annotations

import re

from project_board.client.render import render_envelope


def _error(**error):
    return render_envelope({"ok": False, "error": error})


def test_a_rate_limited_refusal_says_when_to_try_again():
    text = _error(code="data_bus_ingress_rejected", message="data bus publish packages rate exceeded",
                  details={"status": 429, "retry_after_seconds": 42})
    assert re.search(r"^retry_at: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \(in 42 s; wait until then, then run the same "
                     r"command again\)$", text, re.M)
    assert text.index("retry_at:") < text.index("details:")   # before the details, where an agent reads first
    assert "retry_after_seconds = 42" in text                   # the seconds stay in the details


def test_a_wait_on_the_error_itself_is_read_too():
    assert "retry_at: " in _error(code="work_connect_board_busy", message="busy", retry_after_seconds=30)


def test_no_wait_means_no_retry_line():
    assert "retry_at" not in _error(code="work_item_not_found", message="no such item", details={"item_key": "W1"})
    assert "retry_at" not in _error(code="x", message="y", details={"retry_after_seconds": "soon"})
    assert "retry_at" not in _error(code="x", message="y", details={"retry_after_seconds": True})


def test_an_unrenderable_wait_is_ignored_and_the_refusal_stays_readable():
    for value in (float("nan"), float("inf"), -5, 1e30, 10**40, 8 * 24 * 3600):
        text = _error(code="data_bus_ingress_rejected", message="rate exceeded", details={"retry_after_seconds": value})
        assert "retry_at" not in text
        assert text.startswith("ERROR data_bus_ingress_rejected") and "message: rate exceeded" in text
