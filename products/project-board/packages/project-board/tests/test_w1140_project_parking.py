"""W1140: one project's Card refusal never parks the agent's channel, even when that project rides the own Card.

The field state of 4 Dec 2026: an agent in two projects lost its second project's mapping on its machine, so the
second project's calls went out on the agent's own Card, and the board refused them (work_worker_card_not_bound,
naming that project). The refusal escaped the per-project guard, which contained only a further Card's failure: the
whole turn failed, the first project was never polled, and the parked channel never resumed.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging

import pytest

from project_board.client import relay
from test_project_files import FILES, PROJECT_REF, _host, _seeded_remote
from test_w875_push_claim import RecordingBoard


class _RefusingBoard(RecordingBoard):
    """The own Card's board, which refuses this Card for one project the way the board's guard does."""

    def __init__(self, *args, refused_project=PROJECT_REF, named_project=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.refused_project = refused_project
        self.named_project = PROJECT_REF if named_project is None else named_project
        self.refusals = 0

    async def action(self, *, object_ref, action, payload=None):
        if str((payload or {}).get("project_ref") or "") == self.refused_project and action != "worker.list_attendances":
            self.refusals += 1
            self.actions.append((action, dict(payload or {})))
            raise relay.DomainError("work_worker_card_not_bound",
                                    "The agent works in this project with the project's own Card; use it.",
                                    status=403, details={"project_ref": self.named_project, "worker_name": "w"})
        return await super().action(object_ref=object_ref, action=action, payload=payload)


def _world(tmp_path, monkeypatch, **board):
    identity, field, config, _workspace = _host(tmp_path, monkeypatch)
    remote = _seeded_remote(tmp_path / "remotes", "applications", {"docs/release-notes.md": "# Notes\n"})
    own = _RefusingBoard(identity.worker_name, remote, files=FILES, **board)
    # No further Card and no mapping: the lost-mapping state.
    adapter = relay.ProblemBoardHostRelayAdapter(
        config=dataclasses.replace(config, project_id="attendance"), field=field, client=own)
    return adapter, own


def test_a_project_refused_on_the_own_card_is_that_projects_and_the_turn_succeeds(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=relay.logger.name)
    adapter, own = _world(tmp_path, monkeypatch)
    asyncio.run(adapter.poll_attendances_once())  # discovery on the own Card
    asyncio.run(adapter.poll_attendances_once())  # the project is refused; nothing escapes
    assert own.refusals >= 1, "the project was tried"
    assert len(own.actions) > own.refusals, "the own Card still serves the rest of the turn"
    assert any("code=work_worker_card_not_bound" in r.getMessage() and PROJECT_REF in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records)


def test_a_refusal_naming_another_project_still_ends_the_turn(tmp_path, monkeypatch):
    """Only a refusal of exactly the polled project is contained; anything else is not this project's to absorb."""

    adapter, own = _world(tmp_path, monkeypatch, named_project="work:project:somewhere-else-0000aaaa")
    with pytest.raises(relay.DomainError) as raised:
        asyncio.run(adapter.poll_attendances_once())  # discovery already polls the project
    assert raised.value.code == "work_worker_card_not_bound"


def test_the_helper_matches_only_the_named_project():
    error = relay.DomainError("work_worker_card_not_bound", "x", status=403, details={"project_ref": PROJECT_REF})
    assert relay._refuses_only_this_project(error, PROJECT_REF)  # noqa: SLF001
    assert not relay._refuses_only_this_project(error, "work:project:other-0000aaaa")  # noqa: SLF001
    unnamed = relay.DomainError("work_worker_card_not_bound", "x", status=403)
    assert not relay._refuses_only_this_project(unnamed, PROJECT_REF)  # noqa: SLF001
    other = relay.DomainError("work_worker_retired", "x", status=403, details={"project_ref": PROJECT_REF})
    assert not relay._refuses_only_this_project(other, PROJECT_REF)  # noqa: SLF001
