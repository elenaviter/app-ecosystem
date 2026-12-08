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
