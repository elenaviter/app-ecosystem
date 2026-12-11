"""W1147: `pb connect` reads the copy line, asks the board what it is for and runs the step for its kind."""

from __future__ import annotations

import asyncio
import logging
import os
import stat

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
    ENDPOINT.replace("https://", "http://"),   # the join id would travel in clear
])
def test_a_malformed_endpoint_is_refused_before_any_call(endpoint):
    with pytest.raises(DomainError) as refused:
        connect.read_line(endpoint, JOIN)
    assert refused.value.code == "work_connect_endpoint_invalid"
    assert "Copy the whole line" in str(refused.value)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "localhost:5173"])
def test_plain_http_is_accepted_only_for_this_machine(host):
    line = connect.read_line(ENDPOINT.replace("https://board.example.test", f"http://{host}"), JOIN)
    assert line.public_base.startswith(f"http://{host}/")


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


@pytest.mark.parametrize("info, code", [
    ({"ok": True, "kind": "printer", "project_ref": PROJECT}, "work_join_info_invalid"),
    ({"ok": True, "kind": "worker", "project_ref": ""}, "work_join_info_invalid"),
    ({"ok": True, "kind": "resident", "project_ref": PROJECT}, "work_connect_kind_unsupported"),  # no resident step
])
def test_an_unknown_or_unserved_kind_is_refused(info, code):
    board = Board({"project_join_info": info})

    async def worker(line, info, say):
        raise AssertionError("not reached")

    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={"worker": worker}, say=lambda _t: None,
                            post=board))
    assert refused.value.code == code


@pytest.mark.parametrize("failure", [OSError("down"), ValueError("not json")])
def test_an_unreachable_board_is_one_plain_sentence(failure, caplog):
    board = Board({"project_join_info": failure})
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None, post=board))
    assert refused.value.code == "work_connect_board_unreachable"
    assert "down" not in str(refused.value) and "work_" not in str(refused.value)


def test_the_platform_envelope_is_unwrapped_for_both_operations():
    """The live board answers inside the platform's envelope, keyed by the operation (seen on 5 Dec 2026: every
    `pb connect` stopped at `work_join_answer_invalid` because the client read `ok` from the envelope)."""

    def wrapped(operation, answer):
        return {"status": "ok", "tenant": "t1", "project": "p1", "bundle_id": "problem-board@1-0",
                "conversation_id": None, operation: answer}

    board = Board({"project_join_info": wrapped("project_join_info",
                                                {"ok": True, "state": "open", "kind": "worker", "project_ref": PROJECT})})

    async def worker(line, info, say):
        return {"joined": True}

    result = run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={"worker": worker}, say=lambda _t: None,
                                 post=board))
    assert result["kind"] == "worker" and result["project_ref"] == PROJECT

    refusing = Board({"project_join_info": wrapped("project_join_info", {
        "ok": False, "code": "work_join_not_found", "message": "This join request isn't known here.", "status": 404})})
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None, post=refusing))
    assert refused.value.code == "work_join_not_found"

    line = connect.read_line(ENDPOINT, JOIN)
    reporting = Board({"project_join_report": wrapped("project_join_report", {"ok": True, "state": "prompted"})})
    assert run(connect.report_call(line, post=reporting)({"join_id": JOIN})) == {"state": "prompted"}


def test_a_non_object_answer_is_refused():
    board = Board({"project_join_info": ["not", "an", "object"]})
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None, post=board))
    assert refused.value.code == "work_join_answer_invalid"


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

    def __init__(self, *, targets=(), session=True, relay_installed=True, relay_running=True, attach_after=0,
                 complete_error=None, workspaces=None, active_release="r-active", release_version=""):
        self._active_release, self._release_version = active_release, release_version
        self.ran, self.slept, self.completes = [], [], []
        self._targets, self._session, self._installed = list(targets), session, relay_installed
        self._running, self.workspaces, self.root_at_setup = relay_running, workspaces, None
        self._attach_after, self._complete_error = attach_after, complete_error

    def pb(self, *args):
        self.ran.append(args)
        if args[0] == "setup":
            # the real `pb setup` refuses an approved root that does not exist (work_allowed_root_missing)
            root = dict(zip(args[1::2], args[2::2]))["--allow-root"]
            self.root_at_setup = (root, os.path.isdir(root))
            return {"config": "/cfg/new/relay.json"}
        if args[:2] == ("relay-service", "status"):
            return {"installed": self._installed, "running": self._installed and self._running}
        if args[:2] == ("source", "status"):
            return {"active_release": {"release_id": self._active_release, "path": ""}}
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
                               hostname=lambda: "Mint Box", sleep=self.sleep,
                               workspaces=str(self.workspaces or connect.WORKSPACES),
                               release_version=lambda: self._release_version)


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


def test_worker_on_a_new_machine_makes_the_workspaces_folder_sets_up_and_installs_the_relay(tmp_path):
    root = tmp_path / "home" / ".kdcube" / "pb" / "workspaces"
    fake = FakeMachine(relay_installed=False, workspaces=root)
    run_worker(fake)
    setup = fake.ran[0]
    assert setup[:3] == ("setup", "--endpoint", ENDPOINT)
    assert dict(zip(setup[3::2], setup[4::2])) == {"--target-id": "board-example-test", "--host-id": "mint-box",
                                                   "--host-label": "Mint Box", "--allow-root": str(root)}
    assert fake.root_at_setup == (str(root), True)          # made before setup, which refuses a missing root
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert ("relay-service", "install", "--config", "/cfg/new/relay.json") in fake.ran


VERSION = "2026.12.6.1503"


def test_a_brand_new_computer_activates_this_pbs_release_before_installing_the_relay(tmp_path, caplog):
    # W1174: the board's line installs pb into a plain environment, so no managed release is active and the relay
    # install would refuse (work_client_release_environment_missing) before the approval is ever asked for.
    fake = FakeMachine(relay_installed=False, workspaces=tmp_path / "w", active_release="", release_version=VERSION)
    with caplog.at_level(logging.INFO, logger=connect.logger.name):
        result, said, _board = run_worker(fake)
    steps = [args for args in fake.ran if args[0] in {"source", "relay-service"}]
    assert steps == [
        ("relay-service", "status", "--config", "/cfg/new/relay.json"),
        ("source", "status", "--config", "/cfg/new/relay.json"),
        ("source", "use-release", "--expect-version", VERSION, "--config", "/cfg/new/relay.json"),
        ("relay-service", "install", "--config", "/cfg/new/relay.json"),
    ]
    assert "Installing Project Board on this machine…" in said
    assert said.index("Installing Project Board on this machine…") < said.index("Asking the board to approve this machine…")
    assert f"outcome=release_activated code=- join={connect.join_fingerprint(JOIN)} step=release version={VERSION}" \
        in caplog.text
    assert result["joined"] is True


def test_a_computer_with_an_active_release_keeps_it_and_only_installs_the_relay(tmp_path, caplog):
    fake = FakeMachine(relay_installed=False, workspaces=tmp_path / "w", release_version=VERSION)
    with caplog.at_level(logging.INFO, logger=connect.logger.name):
        run_worker(fake)
    assert not any(args[:2] == ("source", "use-release") for args in fake.ran)
    assert ("relay-service", "install", "--config", "/cfg/new/relay.json") in fake.ran
    assert "outcome=release_active code=-" in caplog.text


def test_a_pb_running_from_source_activates_nothing_and_logs_why(tmp_path, caplog):
    # Not a release: the relay install refuses with its own sentence, as before; the reason is logged with its code.
    fake = FakeMachine(relay_installed=False, workspaces=tmp_path / "w", active_release="", release_version="")
    with caplog.at_level(logging.INFO, logger=connect.logger.name):
        run_worker(fake)
    assert not any(args[:2] == ("source", "use-release") for args in fake.ran)
    assert ("relay-service", "install", "--config", "/cfg/new/relay.json") in fake.ran
    assert "outcome=skipped code=work_connect_release_version_unknown" in caplog.text


def test_a_failed_release_activation_stops_before_the_relay_and_keeps_its_code(tmp_path):
    fake = FakeMachine(relay_installed=False, workspaces=tmp_path / "w", active_release="", release_version=VERSION)
    plain = fake.pb

    def pb(*args):
        if args[:2] == ("source", "use-release"):
            fake.ran.append(args)
            raise DomainError("work_client_release_install_failed", "The release could not be installed.")
        return plain(*args)

    fake.pb = pb
    with pytest.raises(DomainError) as refused:
        run_worker(fake)
    assert refused.value.code == "work_client_release_install_failed"
    assert not any(args[:2] == ("relay-service", "install") for args in fake.ran)
    assert fake.completes == []


@pytest.mark.parametrize("observed, expected", [
    ({"mode": "released", "version": VERSION}, VERSION),                       # the board line's plain install
    ({"mode": "released", "version": VERSION, "release_id": "r1"}, ""),        # already inside a managed release
    ({"mode": "snapshot", "release_id": "r2", "commit": "abc"}, ""),           # a source snapshot
    (DomainError("work_client_release_not_installed", "no package"), ""),
])
def test_the_local_machine_names_its_version_only_for_a_plain_released_install(monkeypatch, observed, expected):
    from project_board.client import source_control

    def installed_release_source():
        if isinstance(observed, Exception):
            raise observed
        return dict(observed)

    monkeypatch.setattr(source_control, "installed_release_source", installed_release_source)
    assert connect.local_machine().release_version() == expected


def test_an_installed_but_stopped_relay_is_started_and_a_running_one_left_alone():
    stopped = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/c"}], relay_running=False)
    run_worker(stopped)
    assert ("relay-service", "start", "--config", "/c") in stopped.ran
    assert not any(args[:2] == ("relay-service", "install") for args in stopped.ran)
    running = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/c"}])
    run_worker(running)
    assert [args[:2] for args in running.ran if args[0] == "relay-service"] == [("relay-service", "status")]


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


def test_resident_takes_the_machines_card_and_completes_without_an_attach_wait():
    fake = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}])
    seen = {}

    async def authorize(config, **kw):
        seen.update(config=config, **kw)
        await kw["report"]({"join_id": kw["join_id"], "machine_label": kw["machine_label"], "os_user": "",
                            "user_code": "ABCD", "verification_uri": "https://hub.example.test/device",
                            "expires_at": "2026-12-05T11:00:00Z"})
        await kw["complete"]({"join_id": kw["join_id"], "host_id": kw["host_id"]})
        return {"joined": True}

    machine = fake.machine()
    machine.authorize = authorize
    machine.resident_profile = lambda config, project: ("mint-box", f"resident-{project}")
    board = Board({"project_join_info": {"ok": True, "kind": "resident", "project_ref": PROJECT},
                   "project_join_report": {"ok": True, "state": "prompted"}})
    said = []
    result = run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={"resident": connect.resident_step(
        machine, post=board)}, say=said.append, post=board))
    assert (seen["kind"], seen["project_ref"], seen["host_id"]) == ("resident", PROJECT, "mint-box")
    assert "before_complete" not in seen and fake.slept == []
    assert fake.completes == [("/cfg/old/relay.json", f"resident-{PROJECT}", PROJECT,
                               {"join_id": JOIN, "host_id": "mint-box"})]
    # no listen (a resident is the machine itself), but its Card is served by the relay: it must run
    assert fake.ran == [("relay-service", "status", "--config", "/cfg/old/relay.json")]
    assert result["kind"] == "resident" and said[-1] == "Approved. This machine is connected."


@pytest.mark.parametrize("code, sentence", sorted(connect.NEXT_STEP.items()))
def test_a_refusal_with_no_next_step_gets_one(code, sentence):
    board = Board({"project_join_info": WORKER_INFO})

    async def worker(line, info, say):
        raise DomainError(code, "nothing to do here")

    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={"worker": worker}, say=lambda _t: None,
                            post=board))
    assert (refused.value.code, str(refused.value)) == (code, sentence)


def test_connect_command_prints_plain_lines_and_exits_by_outcome():
    import io

    out = io.StringIO()
    assert connect.connect_command("not a board", JOIN, machine=FakeMachine().machine(), out=out) == 1
    assert out.getvalue().strip() == connect.LINE_INCOMPLETE

    board = Board({"project_join_info": WORKER_INFO, "project_join_report": {"ok": True, "state": "prompted"}})
    out = io.StringIO()
    assert connect.connect_command(ENDPOINT, JOIN, machine=FakeMachine().machine(), out=out, post=board) == 0
    lines = out.getvalue().splitlines()
    assert lines[0] == "Checking the line from the board…" and lines[-1] == "Approved. This agent joins the project now."
    assert all(JOIN not in line for line in lines)


def test_the_cli_parses_pb_connect_with_two_positional_values():
    from project_board.client.cli import build_parser

    args = build_parser().parse_args(["connect", ENDPOINT, JOIN])
    assert (args.command, args.endpoint, args.join_id) == ("connect", ENDPOINT, JOIN)


# W1165: `pb connect -` reads the line from standard input, so the join id never sits in the process list.
COPY_LINE = ("python3 -m venv ~/.local/share/project-board-bootstrap && "
             "~/.local/share/project-board-bootstrap/bin/pip install -q --upgrade project-board && "
             f"~/.local/share/project-board-bootstrap/bin/pb connect '{ENDPOINT}' '{JOIN}'\n")


@pytest.mark.parametrize("text", [COPY_LINE, f"{ENDPOINT} {JOIN}\n", f"  '{ENDPOINT}'   '{JOIN}'  "])
def test_a_pasted_line_gives_the_endpoint_and_join_id(text):
    assert connect.line_from_text(text) == (ENDPOINT, JOIN)


@pytest.mark.parametrize("text", ["", "\n", ENDPOINT, f"{ENDPOINT} {JOIN} extra", f"pb connect '{ENDPOINT}' '{JOIN}",
                                  f"pb connect {ENDPOINT}", "x" * 20000])
def test_an_incomplete_pasted_line_is_refused_without_echoing_it(text, caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.connect")
    with pytest.raises(DomainError) as refused:
        connect.line_from_text(text)
    assert (refused.value.code, str(refused.value)) == ("work_connect_line_incomplete", connect.LINE_INCOMPLETE)
    assert "code=work_connect_line_incomplete" in caplog.text and JOIN not in caplog.text


def test_connect_from_stdin_joins_and_never_shows_or_logs_the_id(caplog):
    import io

    caplog.set_level(logging.INFO, logger="project_board.relay")
    board = Board({"project_join_info": WORKER_INFO, "project_join_report": {"ok": True, "state": "prompted"}})
    out = io.StringIO()
    assert connect.connect_command(connect.STDIN, machine=FakeMachine().machine(), out=out, post=board,
                                   stdin=io.StringIO(COPY_LINE)) == 0
    assert out.getvalue().splitlines()[-1] == "Approved. This agent joins the project now."
    assert board.calls[0] == (f"{BASE}/project_join_info", {"join_id": JOIN})
    assert JOIN not in out.getvalue() and JOIN not in caplog.text


def test_connect_from_stdin_refuses_a_join_id_on_the_command_line_and_an_empty_paste():
    import io

    for join_id, text in ((JOIN, COPY_LINE), ("", "")):
        out = io.StringIO()
        assert connect.connect_command(connect.STDIN, join_id, machine=FakeMachine().machine(), out=out,
                                       post=Board({}), stdin=io.StringIO(text)) == 1
        assert out.getvalue().strip() == connect.LINE_INCOMPLETE


def test_the_cli_parses_pb_connect_dash_with_no_join_id():
    from project_board.client.cli import build_parser

    args = build_parser().parse_args(["connect", "-"])
    assert (args.command, args.endpoint, args.join_id) == ("connect", "-", "")


def test_pb_connect_dash_takes_the_line_through_a_pipe_never_argv_output_or_log(tmp_path):
    """A real process: the line goes in on stdin; argv holds only `connect -`; the id is in neither output nor log."""

    import socket
    import subprocess
    import sys

    with socket.socket() as probe:   # a loopback port nothing listens on: the board call fails at once
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}/api/integrations/bundles/t1/p1/problem-board@1-0/public/mcp/problem_board"
    # The password store is not what this test is about, and CI runners have none: the child sees one (W1174, #1218).
    child = ("import sys; from project_board.client import connect; connect._local_password_store = lambda: (True, ''); "
             "from project_board.client.cli import main; sys.exit(main(sys.argv[1:]))")
    argv = [sys.executable, "-c", child, "connect", "-"]
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONUNBUFFERED": "1"}
    done = subprocess.run(argv, input=f"pb connect '{endpoint}' '{JOIN}'\n", capture_output=True, text=True,
                          timeout=60, env=env)
    assert JOIN not in " ".join(argv)
    assert done.returncode == 1 and connect.BOARD_UNREACHABLE in done.stderr
    assert JOIN not in done.stdout and JOIN not in done.stderr
    logged = "".join(p.read_text(errors="replace") for p in tmp_path.rglob("*") if p.is_file())
    assert JOIN not in logged



# W1174 walk on spark1 (1956): during the platform's refresh the board isn't answering; that is not a bad answer.
@pytest.mark.parametrize("status, body", [
    (502, b"<html>Bad Gateway</html>"), (503, b'{"detail": "Service Unavailable"}'), (504, b""),
    (404, b'{"detail": "Not Found"}'), (404, b"<html>not found</html>")])
def test_a_restarting_board_says_run_the_line_again_in_a_minute(monkeypatch, status, body):
    import io as _io
    import urllib.error
    import urllib.request

    def refuse(_request, timeout=0):
        raise urllib.error.HTTPError("https://board.example.test", status, "x", {}, _io.BytesIO(body))

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None))
    assert refused.value.code == "work_connect_board_unreachable"
    assert str(refused.value) == "The board isn't answering right now. Run the same line again in a minute."


def test_a_real_answer_from_the_board_is_still_read_on_a_platform_status(monkeypatch):
    import io as _io
    import urllib.error
    import urllib.request

    def refuse(_request, timeout=0):
        raise urllib.error.HTTPError("https://board.example.test", 409, "x", {},
                                     _io.BytesIO(b'{"ok": false, "error": {"code": "x"}}'))

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    assert connect.post_json("https://board.example.test/op", {}) == {"ok": False, "error": {"code": "x"}}


def test_a_bad_answer_about_the_line_prints_its_sentence_and_logs_to_the_file_only(tmp_path, monkeypatch, capsys):
    # W1174 walk on spark1: "Problem Board join outcome=refused code=work_join_info_invalid … step=info" reached the
    # terminal. On a person's own run (no `out`), the log line goes to connect.log and only the sentence is printed.
    import logging

    monkeypatch.setenv("KDCUBE_CLIENT_RUNTIME_HOME", str(tmp_path / "runtime"))
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    root.handlers = []
    try:
        place = connect.Machine(pb=lambda *_a: {}, targets=lambda: [], channel_profile=lambda _c: "", authorize=None,
                                complete=None, session=lambda: None, hostname=lambda: "box")
        code = connect.connect_command(ENDPOINT, JOIN, machine=place,
                                       post=Board({"project_join_info": {"weird": True}}))
    finally:
        root.handlers, root.level = handlers, level
    err = capsys.readouterr().err
    assert code == 1 and "outcome=" not in err and "work_join" not in err
    assert "not understood" in err.splitlines()[-1]
    log = (tmp_path / "runtime" / "problem-board" / "logs" / connect.CONNECT_LOG).read_text()
    assert "code=work_join" in log and "step=info" in log



@pytest.mark.parametrize("status", [400, 401, 403])
def test_a_refusal_from_the_platform_is_not_read_as_a_restart(monkeypatch, status, caplog):
    import io as _io
    import logging
    import urllib.error
    import urllib.request

    def refuse(_request, timeout=0):
        raise urllib.error.HTTPError("https://board.example.test", status, "x", {}, _io.BytesIO(b'{"detail": "no"}'))

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    caplog.set_level(logging.INFO)
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None))
    assert refused.value.code == "work_connect_board_refused" and str(refused.value) == connect.BOARD_REFUSED
    assert f"status={status}" in caplog.text


def test_a_restart_is_logged_with_its_status(monkeypatch, caplog):
    import io as _io
    import logging
    import urllib.error
    import urllib.request

    def refuse(_request, timeout=0):
        raise urllib.error.HTTPError("https://board.example.test", 502, "x", {}, _io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    caplog.set_level(logging.INFO)
    with pytest.raises(DomainError):
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None))
    assert "code=work_connect_board_unreachable" in caplog.text and "status=502" in caplog.text


def test_a_project_with_no_repository_is_not_told_every_repository_is_reachable():
    # W1179: nothing to clone; the agent is told so, and where the project's folder is on this machine.
    from project_board.client.project_connect import next_step

    assert next_step([]) == "This project has no repository to clone."
    assert next_step([], project_folder="/home/ana/knowledge/proj") == (
        "This project has no repository to clone. Its folder on this machine is /home/ana/knowledge/proj.")
    assert next_step([{"state": "cloned"}]).startswith("Every repository is reachable")



# The platform's limit and its backpressure say when to come back, never "isn't answering… in a minute".
@pytest.mark.parametrize("status, headers, code, seconds", [
    (429, {"Retry-After": "3600"}, "work_connect_rate_limited", 3600),  # the hourly limit: the hour, not a minute
    (503, {"Retry-After": "30"}, "work_connect_board_busy", 30),        # backpressure, with its wait
])
def test_a_limited_or_busy_board_names_the_wait_and_its_end(monkeypatch, status, headers, code, seconds):
    import io as _io
    import re as _re
    import urllib.error
    import urllib.request

    def refuse(_request, timeout=0):
        raise urllib.error.HTTPError("https://board.example.test", status, "x", headers,
                                     _io.BytesIO(b'{"detail": "Too many requests"}'))

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None))
    assert refused.value.code == code
    assert refused.value.details == {"retry_after_seconds": seconds}
    assert _re.fullmatch(r"The board is (limiting requests|busy) right now\. Run the same line again after "
                         r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC\.", str(refused.value))
    assert "in a minute" not in str(refused.value)


def test_retry_after_reads_seconds_and_http_dates_and_ignores_nonsense():
    import email.utils
    import time as _time

    assert connect.retry_after_seconds("90") == 90
    assert connect.retry_after_seconds("") is None and connect.retry_after_seconds(None) is None
    assert connect.retry_after_seconds("soon") is None
    later = email.utils.formatdate(_time.time() + 120, usegmt=True)
    assert 110 <= connect.retry_after_seconds(later) <= 121
    # the same validity in both forms: past a week, or in the past, is not a wait
    week = connect.MAX_WAIT_SECONDS
    assert connect.retry_after_seconds(str(week)) == week and connect.retry_after_seconds(str(week + 1)) is None
    assert connect.retry_after_seconds(email.utils.formatdate(_time.time() + 8 * 24 * 3600, usegmt=True)) is None
    assert connect.retry_after_seconds(email.utils.formatdate(_time.time() - 60, usegmt=True)) is None
    # conversion failures keep the refusal: non-ASCII digits, a very long digit string, a date out of range
    assert connect.retry_after_seconds("\u00b2") is None and connect.retry_after_seconds("\u0663") is None
    assert connect.retry_after_seconds("9" * 5000) is None
    assert connect.retry_after_seconds("Fri, 31 Dec 99999 23:59:59 GMT") is None



@pytest.mark.parametrize("headers", [{}, {"Retry-After": "soon"}, {"Retry-After": str(30 * 24 * 3600)}])
def test_a_limit_without_a_valid_time_is_named_without_inventing_one(monkeypatch, headers):
    import io as _io
    import urllib.error
    import urllib.request

    def refuse(_request, timeout=0):
        raise urllib.error.HTTPError("https://board.example.test", 429, "x", headers,
                                     _io.BytesIO(b'{"detail": "Too many requests"}'))

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None))
    assert refused.value.code == "work_connect_rate_limited"
    assert refused.value.details == {}
    assert str(refused.value) == connect.RATE_LIMITED_NO_TIME



def test_a_wait_across_midnight_keeps_its_date(monkeypatch):
    import io as _io
    import re as _re
    import time as _time
    import urllib.error
    import urllib.request

    def refuse(_request, timeout=0):
        raise urllib.error.HTTPError("https://board.example.test", 429, "x", {"Retry-After": str(2 * 24 * 3600)},
                                     _io.BytesIO(b'{"detail": "Too many requests"}'))

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(DomainError) as refused:
        run(connect.connect(connect.read_line(ENDPOINT, JOIN), steps={}, say=lambda _t: None))
    day = _time.strftime("%Y-%m-%d", _time.gmtime(_time.time() + 2 * 24 * 3600))
    assert _re.search(rf"after {day} \d\d:\d\d:\d\d UTC\.$", str(refused.value))
