"""Review of #1101: an unlinked project's refusal leaves pb status with the project."""

from __future__ import annotations

import asyncio
import dataclasses

from project_board.client import relay
from test_project_files import FILES, PROJECT_REF, _host, _seeded_remote
from test_w875_push_claim import RecordingBoard

GONE = "work:project:unlinked-0a1b2c3d"


def test_a_cause_for_a_project_no_longer_attended_is_dropped(tmp_path, monkeypatch):
    identity, field, config, _workspace = _host(tmp_path, monkeypatch)
    remote = _seeded_remote(tmp_path / "remotes", "applications", {"docs/release-notes.md": "# Notes\n"})
    own = RecordingBoard(identity.worker_name, remote, files=FILES)
    adapter = relay.ProblemBoardHostRelayAdapter(
        config=dataclasses.replace(config, project_id="attendance"), field=field, client=own)
    adapter._note_project_card_missing(GONE, missing=True, cause="work_worker_card_not_bound")  # noqa: SLF001
    asyncio.run(adapter.poll_attendances_once())
    asyncio.run(adapter.poll_attendances_once())
    assert GONE not in adapter._card_missing_causes  # noqa: SLF001
    assert PROJECT_REF not in adapter._card_missing_causes  # noqa: SLF001
