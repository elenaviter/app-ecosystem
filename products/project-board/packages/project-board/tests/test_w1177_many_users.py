"""W1177, one machine with many users, on the client (the coordinator's TOP PRIORITY of 7 Dec 2026).

A board-first "Add a machine" line run on a machine that already holds a machine Card adds the line's person as
another user: a new Card under ``<machine>-<n>``, kept in its own file, registered with ``machine_key`` naming the
machine. The first person's Card, record and config are never reused, rewritten or overwritten; the relay reads every
person's Card and hands each answer to the runner with the Card that read it."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from project_board.client import connect, machine
from project_board.contract.errors import DomainError

from test_w1147_connect import ENDPOINT, JOIN, Board, FakeMachine, run

MACHINE_INFO = {"ok": True, "state": "open", "kind": "machine"}


def _machine_with(fake, *, cards, stands=None, registered=None, withdrawn=None, refuse=None):
    m = fake.machine()
    m.which = lambda name: f"/usr/bin/{name}"
    m.machine_cards = lambda config: cards
    m.next_slot = lambda config: "mint-box-2"

    async def card_stands(config):
        if stands is not None:
            raise stands
        return {"projects": []}

    async def register(config, join_id, slot_host=""):
        if refuse is not None:
            raise refuse
        registered.append((config, join_id, slot_host))
        return {"machine": {"waiting_for_owner": bool(slot_host)}}

    async def withdraw(config, slot):
        withdrawn.append((config, slot))

    m.card_stands, m.register, m.withdraw_slot = card_stands, register, withdraw
    return m


async def _authorize(config, **kw):
    _authorize.seen = kw
    await kw["report"]({"join_id": kw["join_id"], "machine_label": kw["machine_label"], "os_user": "ana",
                        "user_code": "ABCD", "verification_uri": "https://hub.example.test/device",
                        "expires_at": "2026-12-07T11:00:00Z"})
    await kw["complete"]({"join_id": kw["join_id"]})
    return {"joined": True}


def _join(m):
    m.authorize = _authorize
    board = Board({"project_join_info": MACHINE_INFO, "project_join_report": {"ok": True, "state": "prompted"}})
    said = []
    result = run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={"machine": connect.machine_step(
        m, post=board)}, say=said.append, post=board))
    return result, said


OLD = [{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}]


def test_a_machine_with_no_card_joins_as_before():
    registered, withdrawn = [], []
    result, said = _join(_machine_with(FakeMachine(targets=OLD), cards=[], registered=registered, withdrawn=withdrawn))
    assert "machine_slot" not in _authorize.seen and registered == [("/cfg/old/relay.json", JOIN, "")]
    assert said[-1] == "Approved. This machine is on the board; choose its projects in the Resources pool."
    assert result["joined"] is True


def test_another_persons_line_gets_their_own_card_and_row_and_never_the_first_persons():
    registered, withdrawn = [], []
    result, said = _join(_machine_with(FakeMachine(targets=OLD), cards=[{"profile": "first", "host_id": "mint-box"}],
                                       registered=registered, withdrawn=withdrawn))
    assert _authorize.seen["machine_slot"] == "mint-box-2" and _authorize.seen["kind"] == "machine"
    assert registered == [("/cfg/old/relay.json", JOIN, "mint-box-2")] and withdrawn == []
    assert said[-1].startswith("You're on this machine's board record now. Nothing runs for you here until the machine's owner")
    assert result["waiting_for_owner"] is True


def test_a_removed_first_card_is_approved_again_as_before():
    registered, withdrawn = [], []
    _join(_machine_with(FakeMachine(targets=OLD), cards=[{"profile": "first", "host_id": "mint-box"}],
                        stands=DomainError("work_machine_removed", "removed"), registered=registered,
                        withdrawn=withdrawn))
    assert "machine_slot" not in _authorize.seen and registered == [("/cfg/old/relay.json", JOIN, "")]


def test_the_same_person_again_is_refused_and_the_new_card_withdrawn():
    withdrawn = []
    with pytest.raises(DomainError) as refused:
        _join(_machine_with(FakeMachine(targets=OLD), cards=[{"profile": "first", "host_id": "mint-box"}],
                            registered=[], withdrawn=withdrawn,
                            refuse=DomainError("work_machine_already_yours", "You're already on this machine.")))
    assert refused.value.code == "work_machine_already_yours"
    assert withdrawn == [("/cfg/old/relay.json", "mint-box-2")]


# --- the files: the first person's record is never rewritten ------------------------------------------------------

def _config(tmp_path):
    path = tmp_path / "relay.json"
    path.write_text("{}", encoding="utf-8")
    machine.write_record(path, profile="first", host_id="mint-box")
    return path


def test_other_people_live_in_their_own_file_and_the_first_record_keeps_its_bytes(tmp_path):
    config = _config(tmp_path)
    before = machine.record_path(config).read_bytes()
    assert machine.next_slot(config, "mint-box") == "mint-box-2"
    machine.add_user(config, profile="second", host_id="mint-box-2")
    assert machine.next_slot(config, "mint-box") == "mint-box-3"
    machine.add_user(config, profile="third", host_id="mint-box-3")
    assert machine.record_path(config).read_bytes() == before
    assert machine.cards(config) == [{"profile": "first", "host_id": "mint-box"},
                                     {"profile": "second", "host_id": "mint-box-2"},
                                     {"profile": "third", "host_id": "mint-box-3"}]
    assert oct(machine.users_path(config).stat().st_mode & 0o777) == "0o600"
    machine.remove_user(config, host_id="mint-box-2")
    assert [c["host_id"] for c in machine.cards(config)] == ["mint-box", "mint-box-3"]
    assert machine.record_path(config).read_bytes() == before


def test_an_unreadable_users_file_never_stops_the_first_persons_card(tmp_path):
    config = _config(tmp_path)
    machine.users_path(config).write_text("not json", encoding="utf-8")
    assert machine.cards(config) == [{"profile": "first", "host_id": "mint-box"}]


def test_another_persons_register_names_the_machine_uses_their_card_and_writes_no_record(tmp_path, monkeypatch):
    config = _config(tmp_path)
    machine.add_user(config, profile="second", host_id="mint-box-2")
    before = machine.record_path(config).read_bytes()
    monkeypatch.setattr("project_board.client.host_config.HostRelayConfig.load",
                        lambda path: SimpleNamespace(host_id="mint-box", host_label="Mint Box"))
    calls = []

    async def coordinate(cfg, card, action, object_ref, payload):
        calls.append((card, action, dict(payload)))
        return {"ok": True, "result": {"machine": {"host_id": payload["host_id"], "waiting_for_owner": True}}}

    asyncio.run(machine.register(config, join_id=JOIN, coordinate=coordinate, slot_host="mint-box-2"))
    assert calls == [("second", "machine.register", {"host_id": "mint-box-2", "host_label": "Mint Box",
                                                     "join_id": JOIN, "machine_key": "mint-box"})]
    assert machine.record_path(config).read_bytes() == before


def test_the_relay_reads_every_persons_card_and_hands_each_answer_with_its_own_card(tmp_path):
    config = _config(tmp_path)
    machine.add_user(config, profile="second", host_id="mint-box-2")
    handed, read = [], []

    async def call(host, channel, action, object_ref, payload):
        read.append(channel.profile)
        if channel.profile == "second":
            return {"ok": True, "result": {"projects": [{"project_ref": "work:project:b"}],
                                           "agent_requests": [{"request_id": "r2"}]}}
        return {"ok": True, "result": {"projects": [{"project_ref": "work:project:a"}], "agent_requests": []}}

    presence = machine.Presence(clock=lambda: 1000.0, on_answer=lambda host, profile, answer: handed.append(
        (profile, [r["request_id"] for r in answer.get("agent_requests") or []])))

    async def tick():
        task = presence.tick(object(), config, call)
        await task

    asyncio.run(tick())
    assert read == ["first", "second"]
    assert handed == [("first", []), ("second", ["r2"])]
    assert presence.projects == ["work:project:a", "work:project:b"]


def test_pb_machines_lists_the_other_people_by_the_name_the_board_gives():
    assert machine.users_text({"name": "Ana", "waiting_for_owner": True}, "Mint Box") == \
        "Ana also uses Mint Box; its owner hasn't let them in yet."
    assert machine.users_text({"name": "Ana", "projects": [{"project_ref": "work:project:a"}]}, "Mint Box") == \
        "Ana also uses Mint Box and serves 1 project."
    assert machine.users_text({"name": "", "projects": []}, "Mint Box") == "Another person also uses Mint Box."


def test_a_machine_joined_from_a_projects_line_says_which_project_it_works_on():
    """W1174 walk 3: the board switched the machine on for the project the line was made in, and register says so."""
    registered, withdrawn = [], []
    m = _machine_with(FakeMachine(targets=OLD), cards=[], registered=registered, withdrawn=withdrawn)

    async def register(config, join_id, slot_host=""):
        registered.append((config, join_id, slot_host))
        return {"machine": {"waiting_for_owner": False}, "projects": ["work:project:showcase"],
                "project_titles": ["Showcase"]}

    m.register = register
    result, said = _join(m)
    assert said[-1] == "Approved. This machine works on Showcase." and result["joined"] is True


def test_the_approval_sentence_names_projects_counts_them_or_points_to_the_pool():
    say = connect.approved_sentence
    assert say({"projects": [], "project_titles": []}) == (
        "Approved. This machine is on the board; choose its projects in the Resources pool.")
    assert say(None) == "Approved. This machine is on the board; choose its projects in the Resources pool."
    assert say({"projects": ["work:project:a", "work:project:b", "work:project:c"],
                "project_titles": ["Alpha", " Beta  site ", "Gamma"]}) == (
        "Approved. This machine works on Alpha, Beta site and Gamma.")
    # a board without titles: the count, as before
    assert say({"projects": ["work:project:a"]}) == "Approved. This machine is on the board and serves 1 project."
    assert say({"projects": ["work:project:a", "work:project:b"], "project_titles": ["Alpha", ""]}) == (
        "Approved. This machine is on the board and serves 2 projects.")
