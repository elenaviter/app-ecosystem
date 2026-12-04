"""W1140 PR 2: each heartbeat carries the agent's further projects' Card states for the board's one diagnosis.

A state concerns that project only (the heartbeat travels on the agent's own Card), and a Card that recovers by
itself within the grace period never shows a person anything.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from project_board.client import relay
from project_board.contract.errors import DomainError

BETA = "work:project:beta-project-1a2b3c4d"
GAMMA = "work:project:gamma-project-5e6f7a8b"


def _supervisor():
    return relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)


def test_a_failure_shows_only_after_the_grace_period_and_clears_when_the_card_opens(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(relay.time, "monotonic", lambda: clock[0])
    supervisor = _supervisor()
    channel = SimpleNamespace(worker_name="w", project_profiles={BETA: "p-b", GAMMA: "p-g"})

    supervisor._note_project_card("w", BETA, "delegated_card_expired")  # noqa: SLF001
    supervisor._note_project_card("w", GAMMA, "oauth_token_refused")  # noqa: SLF001
    up = {"state": "up", "code": "", "since": ""}
    assert supervisor.project_states_for(channel) == {BETA: up, GAMMA: up}

    clock[0] += relay.PROJECT_STATE_GRACE_SECONDS
    supervisor._note_project_card("w", GAMMA, "oauth_token_refused")  # noqa: SLF001 - a retry keeps the first time
    states = supervisor.project_states_for(channel)
    assert states[BETA]["state"] == "card_expired" and states[BETA]["code"] == "delegated_card_expired"
    assert states[GAMMA]["state"] == "card_refused" and states[GAMMA]["since"].endswith("Z")

    supervisor._note_project_card("w", BETA, "")  # noqa: SLF001 - it opened
    assert supervisor.project_states_for(channel)[BETA] == up


def test_a_project_the_agent_no_longer_holds_is_not_reported(monkeypatch):
    monkeypatch.setattr(relay.time, "monotonic", lambda: 0.0)
    supervisor = _supervisor()
    supervisor._note_project_card("w", BETA, "x")  # noqa: SLF001
    assert supervisor.project_states_for(SimpleNamespace(worker_name="w", project_profiles={})) == {}


@pytest.mark.asyncio
async def test_a_failed_open_records_its_code_and_an_open_clears_it(monkeypatch):
    supervisor = _supervisor()
    supervisor._failure_code = lambda exc: getattr(exc, "code", type(exc).__name__)  # noqa: SLF001
    outcomes = iter([DomainError("delegated_card_expired", "expired", status=401), None])

    @asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        error = next(outcomes)
        if error is not None:
            raise error
        yield "client"

    supervisor.connector = connector
    monkeypatch.setattr(relay, "replace", lambda obj, **changes: SimpleNamespace(**{**vars(obj), **changes}))
    channel = SimpleNamespace(worker_name="w", profile="own", project_profiles={BETA: "p-b"})
    assert await supervisor._open_project_card(None, channel, BETA, "p-b", replacement_epoch=1) is None  # noqa: SLF001
    assert supervisor._project_card_failures["w"][BETA][0] == "delegated_card_expired"  # noqa: SLF001
    opened = await supervisor._open_project_card(None, channel, BETA, "p-b", replacement_epoch=1)  # noqa: SLF001
    assert opened is not None and BETA not in supervisor._project_card_failures["w"]  # noqa: SLF001
    await opened[1].aclose()


def _adapter(reader):
    adapter = relay.ProblemBoardHostRelayAdapter.__new__(relay.ProblemBoardHostRelayAdapter)
    adapter._project_states = reader  # noqa: SLF001
    adapter.config = SimpleNamespace(worker_name="w")
    return adapter


def test_the_heartbeat_carries_the_states_only_for_an_agent_with_further_projects(caplog):
    payload: dict = {"availability": "available"}
    _adapter(lambda: {BETA: {"state": "card_refused", "code": "c", "since": "t"}})._add_project_states(payload)  # noqa: SLF001
    assert payload["project_states"] == {BETA: {"state": "card_refused", "code": "c", "since": "t"}}

    single: dict = {}
    _adapter(lambda: {})._add_project_states(single)  # noqa: SLF001
    _adapter(None)._add_project_states(single)  # noqa: SLF001
    assert "project_states" not in single

    def broken():
        raise RuntimeError("boom")

    caplog.set_level(logging.WARNING, logger=relay.logger.name)
    failed: dict = {}
    _adapter(broken)._add_project_states(failed)  # noqa: SLF001
    assert "project_states" not in failed
    assert any("code=work_relay_project_states_unread" in r.getMessage() for r in caplog.records)
