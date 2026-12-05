"""W1147: `pb connect` reads the copy line, asks the board what it is for and runs the step for its kind."""

from __future__ import annotations

import asyncio
import logging

import pytest

from project_board.client import connect
from project_board.contract.errors import DomainError

ENDPOINT = "https://board.example.test/api/integrations/bundles/t1/p1/problem-board@1-0/public/mcp/problem_board"
BASE = "https://board.example.test/api/integrations/bundles/t1/p1/problem-board@1-0/public"
JOIN = "Abcdefghijklmnopqrstuvwxyz012345"  # secrets.token_urlsafe(24) is 32 characters
PROJECT = "work:project:p-1"


class Board:
    """Stands in for the board's public operations: records each call, answers from a table."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, url, body):
        self.calls.append((url, dict(body)))
        answer = self.answers[url.rsplit("/", 1)[-1]]
        if isinstance(answer, Exception):
            raise answer
        return answer


def run(coro):
    return asyncio.run(coro)


def test_read_line_derives_the_public_base_from_the_board_endpoint():
    line = connect.read_line(ENDPOINT + "/", f"  {JOIN} ")
    assert (line.endpoint, line.public_base, line.join_id) == (ENDPOINT, BASE, JOIN)
    assert line.join == connect.join_fingerprint(JOIN) and JOIN not in line.join


@pytest.mark.parametrize("endpoint", [
    "", "board.example.test", "ftp://board.example.test/api/integrations/bundles/t/p/b/public/mcp/problem_board",
    BASE, BASE + "/mcp/other_widget", ENDPOINT + "?x=1", ENDPOINT.replace("/public/", "/private/"),
])
def test_a_malformed_endpoint_is_refused_before_any_call(endpoint):
    with pytest.raises(DomainError) as refused:
        connect.read_line(endpoint, JOIN)
    assert refused.value.code == "work_connect_endpoint_invalid"
    assert "Copy the whole line" in str(refused.value)


def test_a_malformed_join_id_is_refused():
    with pytest.raises(DomainError) as refused:
        connect.read_line(ENDPOINT, "short")
    assert refused.value.code == "work_join_id_invalid"


def test_connect_reads_the_kind_then_runs_its_step_and_never_returns_the_id(caplog):
    board = Board({"project_join_info": {"ok": True, "state": "open", "kind": "worker", "project_ref": PROJECT}})
    said, seen = [], {}

    async def worker(line, info, say):
        seen.update(line=line, info=dict(info))
        say("Waiting for approval on the board…")
        return {"joined": True, "join_id": line.join_id}

    caplog.set_level(logging.INFO)
    result = run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={"worker": worker}, say=said.append,
                                 post=board))
    assert board.calls == [(f"{BASE}/project_join_info", {"join_id": JOIN})]
    assert seen["info"]["kind"] == "worker" and seen["line"].join_id == JOIN
    assert result == {"joined": True, "kind": "worker", "project_ref": PROJECT, "join": connect.join_fingerprint(JOIN)}
    assert said == ["Checking the line from the board…", "Waiting for approval on the board…"]
    assert JOIN not in caplog.text and JOIN not in "".join(said)


def test_a_refused_line_raises_the_boards_code_and_sentence_and_runs_no_step():
    board = Board({"project_join_info": {"ok": False, "code": "work_join_expired",
                                         "message": "This line was used or has lapsed. Copy a new one.",
                                         "status": 410}})
    ran = []

    async def worker(line, info, say):
        ran.append(True)
        return {}

    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={"worker": worker}, say=lambda _t: None,
                            post=board))
    assert (refused.value.code, refused.value.status) == ("work_join_expired", 410)
    assert str(refused.value) == "This line was used or has lapsed. Copy a new one."
    assert ran == []


@pytest.mark.parametrize("info", [
    {"ok": True, "kind": "printer", "project_ref": PROJECT},
    {"ok": True, "kind": "resident", "project_ref": PROJECT},   # no resident step given
    {"ok": True, "kind": "worker", "project_ref": ""},
])
def test_an_unknown_or_unserved_kind_asks_for_a_newer_pb(info):
    board = Board({"project_join_info": info})

    async def worker(line, info, say):
        raise AssertionError("not reached")

    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={"worker": worker}, say=lambda _t: None,
                            post=board))
    assert refused.value.code == "work_connect_kind_unsupported"


@pytest.mark.parametrize("failure", [OSError("down"), ValueError("not json")])
def test_an_unreachable_board_is_one_plain_sentence(failure, caplog):
    board = Board({"project_join_info": failure})
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None, post=board))
    assert refused.value.code == "work_connect_board_unreachable"
    assert "down" not in str(refused.value) and "work_" not in str(refused.value)


def test_a_non_object_answer_is_refused():
    board = Board({"project_join_info": ["not", "an", "object"]})
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None, post=board))
    assert refused.value.code == "work_connect_answer_invalid"


def test_the_report_goes_to_the_public_operation_and_a_refusal_keeps_its_code():
    line = connect.read_line(ENDPOINT, JOIN)
    board = Board({"project_join_report": {"ok": True, "state": "prompted"}})
    payload = {"join_id": JOIN, "machine_label": "mint", "os_user": "ana", "user_code": "ABCD-EFGH",
               "verification_uri": "https://hub.example.test/device", "expires_at": "2026-12-05T11:00:00Z"}
    assert run(connect.report_call(line, post=board)(payload)) == {"state": "prompted"}
    assert board.calls == [(f"{BASE}/project_join_report", payload)]

    refusing = Board({"project_join_report": {"ok": False, "code": "work_join_already_prompted",
                                              "message": "Another machine already asked with this line.",
                                              "status": 409}})
    with pytest.raises(DomainError) as refused:
        run(connect.report_call(line, post=refusing)(payload))
    assert refused.value.code == "work_join_already_prompted"


# --- the worker step ---------------------------------------------------------------------------------------------

class FakeMachine:
    """Records what the worker step runs; the board refuses complete until the relay 'attaches'."""

    def __init__(self, *, targets=(), session=True, relay_installed=True, attach_after=0, complete_error=None):
        self.ran, self.slept, self.completes = [], [], []
        self._targets, self._session, self._installed = list(targets), session, relay_installed
        self._attach_after, self._complete_error = attach_after, complete_error

    def pb(self, *args):
        self.ran.append(args)
        if args[0] == "setup":
            return {"config": "/cfg/new/relay.json"}
        if args[:2] == ("relay-service", "status"):
            return {"installed": self._installed}
        return {}

    def session(self):
        if not self._session:
            raise DomainError("field_agent_session_identity_required", "no session")
        return object()

    async def complete(self, config, profile, project_ref, payload):
        self.completes.append((config, profile, project_ref, dict(payload)))
        if self._complete_error:
            raise self._complete_error
        if len(self.completes) <= self._attach_after:
            raise DomainError("work_join_mismatch", "not yet")
        return {"state": "confirmed"}

    async def authorize(self, config, **kw):
        self.authorized = (config, kw)
        await kw["report"]({"join_id": kw["join_id"], "machine_label": kw["machine_label"], "os_user": "ana",
                            "user_code": "ABCD", "verification_uri": "https://hub.example.test/device",
                            "expires_at": "2026-12-05T11:00:00Z"})
        await kw["before_complete"]()
        await kw["complete"]({"join_id": kw["join_id"]})
        return {"joined": True, "join": "h"}

    async def sleep(self, seconds):
        self.slept.append(seconds)

    def machine(self):
        return connect.Machine(pb=self.pb, targets=lambda: self._targets, channel_profile=lambda _c: "prof-1",
                               authorize=self.authorize, complete=self.complete, session=self.session,
                               hostname=lambda: "Mint Box", sleep=self.sleep)


WORKER_INFO = {"ok": True, "state": "open", "kind": "worker", "project_ref": PROJECT}


def run_worker(fake, board=None):
    board = board or Board({"project_join_info": WORKER_INFO, "project_join_report": {"ok": True, "state": "prompted"}})
    said = []
    result = run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={"worker": connect.worker_step(
        fake.machine(), post=board)}, say=said.append, post=board))
    return result, said, board


def test_worker_reuses_the_machines_setup_and_joins_after_the_relay_attaches():
    fake = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}],
                       attach_after=2)
    result, said, board = run_worker(fake)
    assert ("setup",) not in [args[:1] for args in fake.ran]
    assert fake.ran[0] == ("worker", "listen", "--config", "/cfg/old/relay.json")
    assert ("relay-service", "install", "--config", "/cfg/old/relay.json") not in fake.ran
    config, kw = fake.authorized
    assert (config, kw["profile_name"], kw["kind"], kw["project_ref"], kw["machine_label"]) == \
        ("/cfg/old/relay.json", "prof-1", "worker", PROJECT, "Mint Box")
    assert [c[3] for c in fake.completes] == [{"join_id": JOIN}] * 4   # two refused, the attach, the flow's own
    assert fake.slept == [connect.ATTACH_RETRY_SECONDS] * 2
    assert [call[0].rsplit("/", 1)[-1] for call in board.calls] == ["project_join_info", "project_join_report"]
    assert result["joined"] is True and JOIN not in str(result)
    assert said[-1] == "Approved. This agent joins the project now."
    assert all(JOIN not in line and "work_" not in line for line in said)


def test_worker_on_a_new_machine_sets_up_and_installs_the_relay():
    fake = FakeMachine(relay_installed=False)
    run_worker(fake)
    setup = fake.ran[0]
    assert setup[:3] == ("setup", "--endpoint", ENDPOINT)
    assert dict(zip(setup[3::2], setup[4::2])) == {"--target-id": "board-example-test", "--host-id": "mint-box",
                                                   "--host-label": "Mint Box", "--allow-root": connect.WORKSPACES}
    assert ("relay-service", "install", "--config", "/cfg/new/relay.json") in fake.ran


def test_worker_without_an_agent_session_stops_before_anything_runs():
    fake = FakeMachine(session=False)
    with pytest.raises(DomainError) as refused:
        run_worker(fake)
    assert refused.value.code == "work_connect_agent_session_required"
    assert "agent" in str(refused.value) and fake.ran == [] and not hasattr(fake, "authorized")


def test_worker_whose_relay_never_attaches_stops_within_the_grace(caplog):
    fake = FakeMachine(attach_after=10_000)
    with pytest.raises(DomainError) as refused:
        run_worker(fake)
    assert refused.value.code == "work_join_attach_timeout"
    assert sum(fake.slept) <= connect.ATTACH_WAIT_SECONDS


def test_worker_complete_refused_for_another_reason_is_not_retried():
    fake = FakeMachine(complete_error=DomainError("work_join_expired", "This join request was used or has lapsed."))
    with pytest.raises(DomainError) as refused:
        run_worker(fake)
    assert refused.value.code == "work_join_expired" and len(fake.completes) == 1 and fake.slept == []
