"""W1199: each machine reports its pb to the board: version, build, the newest release and, when behind, the line.

The board (kdcube/applications #1944) keeps it per machine and never fetches releases itself, so the relay reads the
newest published release, at most every few hours and off its loop, and sends what it knows on every machine read.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import machine as machine_card, pb_report as pr
from project_board.client.relay import ProblemBoardRelaySupervisor


@pytest.fixture(autouse=True)
def _no_unlock_line(monkeypatch):
    # W1236 adds the unlock line on a headless Linux machine that has ~/.local/bin/pb, read from the machine running
    # the tests (a release gate on such a machine). These tests check the version fields, so they never read the
    # host; the unlock line has its own tests in test_w1236_keyring_unlock.py.
    monkeypatch.setattr(pr, "_reportable_unlock", lambda: "")


def _cache(path: Path, latest: str, checked_epoch: float = 1e12) -> None:
    path.write_text(json.dumps({"latest": latest, "checked_at": "2026-12-08T03:00:00Z",
                                "checked_epoch": checked_epoch}))


def _report(tmp_path, selection, running="2026.12.08.1031", latest="2026.12.08.0344"):
    cache = tmp_path / "pb-latest.json"
    if latest:
        _cache(cache, latest)
    return pr.report(selection, running_version=running, cache_path=cache, refresh=lambda path: False)


def test_versions_are_zero_padded_as_the_board_compares_them():
    assert pr.padded("2026.12.7.1612") == "2026.12.07.1612"
    assert pr.padded("2026.12.08.0344") == "2026.12.08.0344"
    assert pr.padded("2026.12.8.344") == "2026.12.08.0344"
    assert pr.padded("1.2.3") == "" and pr.padded("") == ""


def test_a_release_behind_the_newest_reports_the_line_pb_prints_for_an_update(tmp_path):
    out = _report(tmp_path, {"mode": "released", "version": "2026.12.7.1728"}, running="2026.12.07.1728")
    assert out == {"pb_build": "release", "pb_version": "2026.12.07.1728", "pb_latest": "2026.12.08.0344",
                   "pb_latest_checked_at": "2026-12-08T03:00:00Z",
                   "update_command": "pb source use-release --expect-version 2026.12.08.0344"}


def test_a_current_release_or_a_field_build_gets_no_update_line(tmp_path):
    current = _report(tmp_path, {"mode": "released", "version": "2026.12.8.344"}, running="2026.12.08.0344")
    assert current["pb_version"] == "2026.12.08.0344" and "update_command" not in current
    field = _report(tmp_path, {"mode": "snapshot", "commit": "a" * 40})
    assert field["pb_build"] == "field" and field["pb_version"] == "2026.12.08.1031"
    assert "update_command" not in field
    source = _report(tmp_path, {})
    assert source["pb_build"] == "source" and "update_command" not in source


def test_without_a_newest_release_read_yet_only_what_runs_is_reported(tmp_path):
    out = _report(tmp_path, {"mode": "released", "version": "2026.12.7.1728"}, latest="", running="")
    assert out == {"pb_build": "release", "pb_version": "2026.12.07.1728"}   # the selection, when the code names none


def test_a_relay_not_restarted_after_a_switch_shows_the_version_it_still_runs(tmp_path):
    out = _report(tmp_path, {"mode": "released", "version": "2026.12.8.344"}, running="2026.12.07.1728")
    assert out["pb_version"] == "2026.12.07.1728"
    assert out["update_command"] == "pb source use-release --expect-version 2026.12.08.0344"


def test_the_newest_release_is_read_at_most_every_few_hours_and_a_failure_keeps_the_last(tmp_path, caplog):
    cache = tmp_path / "pb-latest.json"
    started = []

    def fetch():
        return "https://pypi.org/simple", ["2026.12.8.344", "2026.12.7.1953"], []

    first = pr.CHECK_SECONDS + 1000.0
    assert pr.refresh_soon(cache, clock=lambda: first, fetch=fetch, start=lambda job: (started.append(1), job()))
    assert json.loads(cache.read_text())["latest"] == "2026.12.08.0344"
    assert not pr.refresh_soon(cache, clock=lambda: first + 60, fetch=fetch, start=lambda job: job())
    assert started == [1]

    def broken():
        raise TimeoutError("index away")

    failed_at = first + pr.CHECK_SECONDS + 1
    pr.refresh_latest(cache, fetch=broken, clock=lambda: failed_at)
    assert json.loads(cache.read_text())["latest"] == "2026.12.08.0344"
    assert "code=pb_latest_unread" in caplog.text
    # a failed read is asked again after RETRY_SECONDS, not the full interval
    assert not pr.refresh_soon(cache, clock=lambda: failed_at + pr.RETRY_SECONDS - 5, fetch=fetch, start=lambda j: j())
    assert pr.refresh_soon(cache, clock=lambda: failed_at + pr.RETRY_SECONDS + 5, fetch=fetch, start=lambda j: j())


def test_a_yanked_newest_is_skipped(tmp_path):
    cache = tmp_path / "pb-latest.json"
    pr.refresh_latest(cache, fetch=lambda: ("i", ["2026.12.8.400", "2026.12.8.344"], ["2026.12.8.400"]),
                      clock=lambda: 1.0)
    assert json.loads(cache.read_text())["latest"] == "2026.12.08.0344"


def test_the_machine_read_carries_the_report_and_goes_on_without_it(caplog):
    presence = machine_card.Presence()
    assert "pb_build" not in presence._access_payload("p")
    presence.pb_report = lambda: {"pb_build": "release", "pb_version": "2026.12.07.1728"}
    assert presence._access_payload("p")["pb_version"] == "2026.12.07.1728"

    def broken():
        raise OSError("gone")

    presence.pb_report = broken
    assert "pb_version" not in presence._access_payload("p")
    assert "code=pb_report_unreadable" in caplog.text


def test_the_relay_reports_from_its_own_selection(tmp_path, monkeypatch):
    supervisor = ProblemBoardRelaySupervisor.__new__(ProblemBoardRelaySupervisor)
    supervisor.config_path = tmp_path / "hosts" / "dev-main" / "relay.json"
    supervisor.config_path.parent.mkdir(parents=True)
    from project_board.client import relay_source

    monkeypatch.setattr(relay_source, "read_selection", lambda root: {"mode": "released", "version": "2026.12.7.1728"})
    import project_board

    monkeypatch.setattr(project_board, "__version__", "2026.12.07.1728")
    monkeypatch.setattr(pr, "refresh_soon", lambda path, **kw: False)
    _cache(supervisor.config_path.parent / "pb-latest.json", "2026.12.08.0344")
    out = supervisor._pb_report()
    assert out["pb_build"] == "release" and out["update_command"].endswith("2026.12.08.0344")
