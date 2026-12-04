"""W1140: pb status names the one project the board refuses this agent's Card for; the others keep attending.

The field state of 4 Dec 2026: after the relay contained one project's refusal, the channel worked for the agent's
other project, yet pb status still read like a whole-channel failure and told the agent to authorize.
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest

from project_board.client import relay
from project_board.client.relay_channel_status import ChannelStatusBook

KD = "work:project:kdcube-maintenance-0a1b2c3d"


@pytest.mark.asyncio
async def test_the_relay_records_the_refused_project_by_name_and_clears_it():
    supervisor = relay.ProblemBoardRelaySupervisor.__new__(relay.ProblemBoardRelaySupervisor)
    supervisor._channel_status = book = ChannelStatusBook(clock=lambda: 0.0)  # noqa: SLF001
    adapter = SimpleNamespace(project_clients={}, _card_missing_causes={KD: "work_worker_card_not_bound",
                                                                         "work:project:x-0a1b2c3d": "down"})
    session = SimpleNamespace(project_clients={}, adapter=adapter, stack=AsyncExitStack(), replacement_epoch=1,
                              project_stacks={})
    channel = SimpleNamespace(worker_name="w", project_profiles={})   # the lost-mapping state: no further Card
    await supervisor._repair_project_clients(SimpleNamespace(), channel, session)  # noqa: SLF001
    assert book.take_snapshot()["channels"]["w"]["projects_refused"] == [KD]
    adapter._card_missing_causes = {}
    await supervisor._repair_project_clients(SimpleNamespace(), channel, session)  # noqa: SLF001
    assert book.take_snapshot()["channels"]["w"]["projects_refused"] == []


def test_the_adapter_keeps_the_cause_until_the_project_is_served_again():
    adapter = relay.ProblemBoardHostRelayAdapter.__new__(relay.ProblemBoardHostRelayAdapter)
    adapter.config = SimpleNamespace(worker_name="w")
    adapter._note_project_card_missing(KD, missing=True, cause="work_worker_card_not_bound")  # noqa: SLF001
    assert adapter._card_missing_causes == {KD: "work_worker_card_not_bound"}  # noqa: SLF001
    adapter._note_project_card_missing(KD, missing=False)  # noqa: SLF001
    assert adapter._card_missing_causes == {}  # noqa: SLF001


def test_the_brief_status_names_the_refused_project_and_its_one_action():
    from project_board.client import render

    result = {"state": "session_attending", "next": {"step": "none"},
              "session": {"alias": "app@home", "worker_name": "claude-code-x", "channel_state": "active",
                          "authorization": "authorized", "control_plane_state": "published",
                          "attended_project_refs": ["work:project:quickstart-0a1b2c3d", KD],
                          "projects_refused": [KD]},
              "machine": {"relay": {}, "client": {}}}
    joined = "\n".join(render._render_first_run_status(result))  # noqa: SLF001
    assert f"project: {KD} · refused (work_worker_card_not_bound)" in joined
    assert "its owner re-links this agent to it on the board; the other projects keep working" in joined
    assert "next step none" in joined


def test_an_authorized_attending_agent_on_a_parked_channel_is_not_asked_to_authorize():
    """Review of #1101: the W1140 false-expiry shape must never print `pb worker authorize`."""

    from project_board.client import first_run

    session = {"enrolled": True, "authorization": first_run.AUTHORIZED, "channel_state": "pending_authorization",
               "attended_project_refs": ["work:project:a"], "profile": "problem-board-claude-x", "refusal": {}}
    step = first_run._next_step(first_run.SESSION_NOT_ATTENDING, config="", relay={}, session=session)  # noqa: SLF001
    assert step["step"] == "wait_for_recheck" and step["approval"] == "none" and not step["command"]
    refused = {**session, "refusal": {"credential": True, "reason": "credential refused"}}
    step = first_run._next_step(first_run.SESSION_NOT_ATTENDING, config="", relay={}, session=refused)  # noqa: SLF001
    assert step["step"] == "authorize_profile", "a real credential refusal still names the operator's step"
    unattended = {**session, "attended_project_refs": []}
    step = first_run._next_step(first_run.SESSION_NOT_ATTENDING, config="", relay={}, session=unattended)  # noqa: SLF001
    assert step["step"] == "authorize_profile"
