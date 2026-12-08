"""W1233 (ii-b), the relay half: ask for the team only when the one held is old or an agent asked afresh.

The coordinator, 8 Dec 2026: "(ii-b), N = 5 min, on the condition that the relay asks fresh on every agent read of the
team (pb worker context, routing), so no agent acts on a stale team". The board side is kdcube/applications #2027.
"""

from __future__ import annotations

from types import SimpleNamespace

from project_board.client import relay as relay_module
from project_board.client import team_refresh
from project_board.client.store import SharedFieldStore


def test_a_request_is_pending_until_answered_and_a_newer_answer_answers_it(tmp_path):
    field = SharedFieldStore(tmp_path / "field")
    (field._project_dir("p1")).mkdir(parents=True, exist_ok=True)
    assert field.team_refresh_pending("p1") == ""
    first = field.request_team_refresh("p1")
    second = field.request_team_refresh("p1")
    assert first < second and field.team_refresh_pending("p1") == second
    field.answer_team_refresh("p1", second)
    assert field.team_refresh_pending("p1") == ""
    assert field.team_refresh_answered("p1", first) and field.team_refresh_answered("p1", second)
    field.answer_team_refresh("p1", first)   # an older answer never moves it back
    assert field.team_refresh_answered("p1", second)


class _Adapter:
    """The two members _team_wanted reads, without a whole relay."""

    def __init__(self, field, now):
        self.field = field
        self.config = SimpleNamespace(project_id="p1")
        self._now = now
        self._monotonic = lambda: self._now[0]


def _wanted(adapter):
    cls = next(c for c in vars(relay_module).values()
               if isinstance(c, type) and "_team_wanted" in vars(c))
    adapter._team_synced_at_map = cls._team_synced_at_map.__get__(adapter)
    return cls._team_wanted(adapter, "work:project:p1")


def test_the_relay_asks_for_the_team_when_it_has_none_or_it_is_old_or_an_agent_asked(tmp_path):
    field = SharedFieldStore(tmp_path / "field")
    field._project_dir("p1").mkdir(parents=True, exist_ok=True)
    now = [1000.0]
    adapter = _Adapter(field, now)
    assert _wanted(adapter) == ("", True)                       # holds no team
    adapter._team_synced_at_map()["work:project:p1"] = 1000.0
    assert _wanted(adapter) == ("", False)                      # a fresh one
    now[0] = 1000.0 + relay_module.TEAM_REFRESH_SECONDS
    assert _wanted(adapter) == ("", True)                       # five minutes old
    now[0] = 1001.0 + relay_module.TEAM_REFRESH_SECONDS
    adapter._team_synced_at_map()["work:project:p1"] = now[0]
    request = field.request_team_refresh("p1")
    assert _wanted(adapter) == (request, True)                  # an agent's read is waiting


def test_an_agent_read_without_a_relay_reads_the_held_team_at_once(tmp_path, monkeypatch):
    field = SharedFieldStore(tmp_path / "field")
    field._project_dir("p1").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(team_refresh, "notify_relay_outbox", lambda root: False)
    slept = []
    team, fresh = team_refresh.fresh_project_team(field, "p1", sleep=slept.append)
    assert (team, fresh, slept) == ([], False, [])


def test_an_agent_read_waits_for_the_relays_answer_then_reads_the_fresh_team(tmp_path, monkeypatch):
    field = SharedFieldStore(tmp_path / "field")
    field._project_dir("p1").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(team_refresh, "notify_relay_outbox", lambda root: True)
    calls = {"n": 0}

    def relay_answers(_seconds):
        calls["n"] += 1
        if calls["n"] == 2:   # the relay's heartbeat lands during the wait
            field.answer_team_refresh("p1", field.team_refresh_pending("p1"))

    team, fresh = team_refresh.fresh_project_team(field, "p1", sleep=relay_answers)
    assert fresh is True and calls["n"] == 2
    clock = iter([0.0, 0.0, 9.0])
    team, fresh = team_refresh.fresh_project_team(field, "p1", sleep=lambda s: None, clock=lambda: next(clock))
    assert fresh is False   # nobody answered within the wait: the held team, said as not fresh


def test_an_answer_covers_its_request_and_older_ones_while_a_newer_one_stays_pending(tmp_path):
    """req2 written while the heartbeat for req1 was out must not lose req1's answer."""
    field = SharedFieldStore(tmp_path / "field")
    field._project_dir("p1").mkdir(parents=True, exist_ok=True)
    req1 = field.request_team_refresh("p1")
    req2 = field.request_team_refresh("p1")
    field.answer_team_refresh("p1", req1)          # the team synced for the heartbeat prepared with req1
    assert field.team_refresh_answered("p1", req1)
    assert not field.team_refresh_answered("p1", req2) and field.team_refresh_pending("p1") == req2


def test_a_waiting_agent_read_makes_this_poll_a_heartbeat_though_the_interval_has_not_passed(monkeypatch):
    """Without this, the woken poll sent nothing and the read timed out."""
    import pytest
    from test_w1177_heartbeat_only_running import _adapter

    adapter = _adapter(monkeypatch, None)
    for name, value in {"_session_report_delta": (None, "s"), "_assignment_files_delta": (None, "f"),
                        "_store_reads_delta": (None, "r"), "_worker_info": ({}, False),
                        "_alias_request": ({}, False), "_workspace_report": ({}, False)}.items():
        setattr(adapter, name, lambda *args, _value=value, **kwargs: _value)
    adapter._assignment_files_signatures = {}
    adapter._project_heartbeat_wait = lambda **kwargs: 25      # not due for 25 s
    adapter._heartbeat_sent_at, adapter._monotonic = {}, lambda: 0.0
    adapter._team_wanted = lambda project_ref: ("", False)
    prepared = adapter._prepare_project_heartbeat(project_ref="work:project:p1", agent_sessions=[],
                                                  force_heartbeat=False)
    assert prepared["heartbeat_sent"] is False                 # nothing waiting: the interval holds
    adapter._team_wanted = lambda project_ref: ("team-refresh_1", True)
    adapter._heartbeat_teams = lambda: (_ for _ in ()).throw(RuntimeError("built"))
    with pytest.raises(RuntimeError, match="built"):           # a read waiting: the heartbeat is built now
        adapter._prepare_project_heartbeat(project_ref="work:project:p1", agent_sessions=[], force_heartbeat=False)



def test_a_request_its_reader_gave_up_on_stops_forcing_heartbeats(tmp_path, monkeypatch):
    from project_board.client import store as store_module

    field = SharedFieldStore(tmp_path / "field")
    field._project_dir("p1").mkdir(parents=True, exist_ok=True)
    request = field.request_team_refresh("p1")
    assert field.team_refresh_pending("p1") == request
    later = int(request.split("_")[1]) + (store_module.TEAM_REFRESH_PENDING_SECONDS + 1) * 1_000_000_000
    monkeypatch.setattr(store_module.time, "time_ns", lambda: later)
    assert field.team_refresh_pending("p1") == ""
