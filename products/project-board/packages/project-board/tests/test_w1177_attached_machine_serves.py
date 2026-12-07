"""W1177 machine-flow merge: a machine switched on for a project in the Resources pool serves its PM Center.

The relay reads the projects each person's machine Card is switched on for (machine.attachments.list) and runs a PM
Center resident for each, with that machine Card, beside the residents of residents.json. The board decides whether it
serves (nothing chosen and its owner a project admin, or chosen in PM Center); a refused machine backs off.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from types import SimpleNamespace

import pytest

from project_board.client import machine
from project_board.client import relay_resident as rr
from project_board.contract.errors import DomainError

from project_board.client import relay_core_view as cv
from test_relay_resident import Board, HOST, PROJECT_REF, _answer, _push, _server
from test_relay_core_view import package  # noqa: F401 - the stub package fixture

OTHER = "work:project:synthetic-attached-9f8e7d6c"


def _config(tmp_path):
    path = tmp_path / "relay.json"
    path.write_text("{}", encoding="utf-8")
    machine.write_record(path, profile="first", host_id="mint-box")
    return path


def _read(presence, config, answers):
    async def call(host, channel, action, object_ref, payload):
        answer = answers[channel.profile]
        if isinstance(answer, Exception):
            raise answer
        return {"ok": True, "result": answer}

    async def tick():
        presence._last = float("-inf")
        await presence.tick(object(), config, call)

    asyncio.run(tick())


def test_each_switched_on_project_gets_a_resident_with_the_machine_card_and_the_first_person_wins(tmp_path):
    config = _config(tmp_path)
    machine.add_user(config, profile="second", host_id="mint-box-2")
    presence = machine.Presence(clock=lambda: 1000.0)
    _read(presence, config, {"first": {"projects": [{"project_ref": PROJECT_REF}]},
                             "second": {"projects": [{"project_ref": PROJECT_REF}, {"project_ref": OTHER}]}})
    assert presence.residents() == (rr.ResidentConfig(PROJECT_REF, "first", machine=True),
                                    rr.ResidentConfig(OTHER, "second", machine=True, slot_host="mint-box-2"))


def test_the_owners_card_serves_a_shared_project_though_the_second_person_answered_first(tmp_path):
    # claude-e-main, review of the 0956 knowledge: the owner's read failed at relay start, the second person's
    # succeeded; once the owner answers, the shared project is served with the owner's Card, not the second's slot.
    config = _config(tmp_path)
    machine.add_user(config, profile="second", host_id="mint-box-2")
    presence = machine.Presence(clock=lambda: 1000.0)
    _read(presence, config, {"first": DomainError("work_board_unavailable", "Try again.", status=503),
                             "second": {"projects": [{"project_ref": PROJECT_REF}, {"project_ref": OTHER}]}})
    assert list(presence.attached) == ["second"]
    _read(presence, config, {"first": {"projects": [{"project_ref": PROJECT_REF}]},
                             "second": {"projects": [{"project_ref": PROJECT_REF}, {"project_ref": OTHER}]}})
    assert list(presence.attached) == ["second", "first"]          # the order the answers first came in
    assert presence.residents() == (rr.ResidentConfig(PROJECT_REF, "first", machine=True),
                                    rr.ResidentConfig(OTHER, "second", machine=True, slot_host="mint-box-2"))


def test_a_failed_read_keeps_serving_and_a_removed_machine_serves_nothing(tmp_path):
    config = _config(tmp_path)
    presence = machine.Presence(clock=lambda: 1000.0)
    _read(presence, config, {"first": {"projects": [{"project_ref": PROJECT_REF}]}})
    _read(presence, config, {"first": DomainError("work_board_unavailable", "Try again.", status=503)})
    assert presence.residents() == (rr.ResidentConfig(PROJECT_REF, "first", machine=True),)
    _read(presence, config, {"first": DomainError("work_machine_removed", "Removed.", status=403)})
    assert presence.residents() == ()
    _read(presence, config, {"first": {"projects": []}})
    assert presence.residents() == ()


def _runner(opened):
    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        opened.append((channel.profile, channel.project_ref))
        await asyncio.Event().wait()
        yield None

    return rr.ResidentRunner(connector=connector, direct=None)  # type: ignore[arg-type]


def test_the_runner_serves_switched_on_projects_and_stops_one_switched_off(tmp_path):
    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")
    rr.set_resident(config, project_ref=PROJECT_REF, profile="resident-card")
    opened: list[tuple[str, str]] = []

    async def scenario():
        runner = _runner(opened)
        host = SimpleNamespace(host_id=HOST, allowed_roots=())
        attached = (rr.ResidentConfig(PROJECT_REF, "machine-card", machine=True),
                    rr.ResidentConfig(OTHER, "machine-card", machine=True))
        runner.reconcile(host, config, tmp_path / "state", attached=attached)
        for _ in range(20):
            await asyncio.sleep(0)
        # residents.json keeps its own Card for its project; the machine Card serves only the other one
        assert sorted(runner._tasks) == [(OTHER, "machine-card"), (PROJECT_REF, "resident-card")]
        runner.reconcile(host, config, tmp_path / "state", attached=())
        await asyncio.sleep(0)
        assert sorted(runner._tasks) == [(PROJECT_REF, "resident-card")]
        await runner.aclose()

    asyncio.run(scenario())
    assert sorted(set(opened)) == [("machine-card", OTHER), ("resident-card", PROJECT_REF)]


def test_a_machine_residents_ended_card_never_forgets_a_residents_file_entry(tmp_path):
    forgotten = []

    async def on_card_ended(host, resident):
        forgotten.append(resident.project_ref)

    async def scenario():
        runner = rr.ResidentRunner(connector=None, direct=None, on_card_ended=on_card_ended)  # type: ignore[arg-type]
        resident = rr.ResidentConfig(OTHER, "machine-card", machine=True)
        await runner._card_ended(SimpleNamespace(host_id=HOST), resident, "delegated_card_revoked", "relay")
        assert (OTHER, "machine-card") in runner._ended

    asyncio.run(scenario())
    assert forgotten == []


def test_a_machine_nobody_chose_backs_off_to_five_minutes_logged_once(tmp_path, caplog):
    not_chosen = lambda: DomainError(rr.NOT_CHOSEN_CODE, "No machine is chosen.", status=409)  # noqa: E731
    board = Board([not_chosen(), not_chosen(), not_chosen(), not_chosen(), _answer(token="t1"), not_chosen()])
    waits: list[float] = []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) >= 6:
            raise asyncio.CancelledError

    caplog.set_level(logging.WARNING, logger="project_board.relay.resident")
    server = _server(tmp_path, board, sleep=sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server.run())
    assert [int(wait) for wait in waits] == [30, 30, 300, 300, 30, 30]
    assert caplog.text.count("outcome=backoff") == 1
    assert f"code={rr.NOT_CHOSEN_CODE}" in caplog.text and "retry_s=300" in caplog.text


# Review (claude-e-main on #1266): a second person the owner let onto the machine may switch it on for their own
# project; that project must never reach the owner's folders.

def test_a_second_persons_resident_registers_under_its_own_row_with_none_of_the_owners_folders(tmp_path, monkeypatch):
    built: dict[str, dict] = {}

    class Recorded(rr.ResidentServer):
        async def run(self):
            built[self.project_ref] = {"host_id": self.host_id, "allowed_roots": tuple(self.allowed_roots)}
            await asyncio.Event().wait()

    monkeypatch.setattr(rr, "ResidentServer", Recorded)

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        yield SimpleNamespace(set_event_hook=lambda *_: None, github_key=None)

    config = tmp_path / "relay.json"
    config.write_text("{}", encoding="utf-8")

    async def scenario():
        runner = rr.ResidentRunner(connector=connector, direct=None)  # type: ignore[arg-type]
        host = SimpleNamespace(host_id="mint-box", host_label="Mint Box", allowed_roots=(str(tmp_path / "owner"),))
        runner.reconcile(host, config, tmp_path / "state", attached=(
            rr.ResidentConfig(PROJECT_REF, "first", machine=True),
            rr.ResidentConfig(OTHER, "second", machine=True, slot_host="mint-box-2")))
        for _ in range(200):
            if len(built) == 2:
                break
            await asyncio.sleep(0.01)
        await runner.aclose()

    asyncio.run(scenario())
    assert built[PROJECT_REF] == {"host_id": "mint-box", "allowed_roots": (str(tmp_path / "owner"),)}
    assert built[OTHER] == {"host_id": "mint-box-2", "allowed_roots": ()}


def test_with_no_allowed_folders_a_resident_lists_makes_and_serves_no_folder(tmp_path, package):
    owner = (tmp_path / "owner").resolve()
    (owner / "pm" / "data").mkdir(parents=True)
    board = Board([_answer(knowledge={"kind": "host", "location": "host:pm", "host": "mint-box-2",
                                      "path": str(owner / "pm")})])
    server = _server(tmp_path, board, allowed_roots=())
    listed = asyncio.run(server.folders(rr.parse_input(
        _push(rr.MACHINE_FOLDERS_TOOL, {"op": "list", "folder": str(owner)}))))
    made = asyncio.run(server.folders(rr.parse_input(
        _push(rr.MACHINE_FOLDERS_TOOL, {"op": "create", "folder": str(owner), "name": "theirs"}))))
    assert listed == (False, "work_machine_folder_no_roots") and made == (False, "work_machine_folder_no_roots")
    assert not (owner / "theirs").exists()
    asyncio.run(server.register())
    assert asyncio.run(server.serve(rr.parse_input(_push()))) == (False, "core_view_location_outside_roots")
    assert cv.FAIL_ACTION in [action for action, _ in board.calls]


def test_a_second_persons_card_without_a_row_serves_nothing_and_says_so_once(tmp_path, caplog):
    # Review (claude-e-main on #1266): never fall back to the machine's id and the owner's folders
    config = _config(tmp_path)
    machine.add_user(config, profile="second", host_id="mint-box-2")
    presence = machine.Presence(clock=lambda: 1000.0)
    _read(presence, config, {"first": {"projects": [{"project_ref": PROJECT_REF}]},
                             "second": {"projects": [{"project_ref": OTHER}]}})
    presence.slots["second"] = ""   # its row unreadable
    caplog.set_level(logging.INFO, logger="project_board.relay.machine")
    assert presence.residents() == (rr.ResidentConfig(PROJECT_REF, "first", machine=True),)
    assert presence.residents() == (rr.ResidentConfig(PROJECT_REF, "first", machine=True),)
    assert caplog.text.count("work_machine_slot_unknown") == 1
