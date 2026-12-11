"""W1355: `pb agents resume|stop <agent>` and `pb agents resume --all-stopped-since <UTC time>` on the machine.

pb writes one request file into the field and wakes the running relay on its local socket; the relay runs it through
its one Dispatcher (the board's lock), answers in a file, and turns every channel at once after a start so the board
shows Stop and Terminal. pb never writes the relay's record."""

from __future__ import annotations

import asyncio
import io
import json
import os
import threading
import time
from pathlib import Path

import pytest

from project_board.client import agents_local, machine_agents
from project_board.client.local_wake import MachineAgentsWakeListener, notify_machine_agents
from project_board.contract.errors import DomainError

from test_w1177_machine_agents import FakeTmux, _host, _runner


def _host_for(tmp_path):
    host, channel, program = _host(tmp_path)
    return host, channel, program


# --- pb's side ---------------------------------------------------------------------------------------------------------
def test_no_relay_listening_refuses_at_once_and_leaves_nothing(tmp_path):
    with pytest.raises(DomainError) as refused:
        agents_local.ask(tmp_path, "resume", "codex-one", notify=lambda root: False)
    assert refused.value.code == "work_agent_local_relay_unreachable"
    assert not list(agents_local.folder(tmp_path).glob("*.json"))


def test_a_relay_that_does_not_answer_times_out_and_the_request_is_withdrawn(tmp_path):
    now = [0.0]
    with pytest.raises(DomainError) as refused:
        agents_local.ask(tmp_path, "stop", "codex-one", notify=lambda root: True, wait=1.0,
                         clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    assert refused.value.code == "work_agent_local_timed_out"
    assert not list(agents_local.folder(tmp_path).glob("*.request.json"))   # never run late


def test_a_request_taken_as_pb_gives_up_is_waited_for_and_one_taken_without_answer_says_so(tmp_path):
    now = [0.0]
    clock, step = (lambda: now[0]), (lambda s: now.__setitem__(0, now[0] + s))

    def notify(root):
        [path] = agents_local.folder(root).glob("*.request.json")
        assert agents_local.take(root, path.name[: -len(".request.json")])
        return True

    with pytest.raises(DomainError) as refused:
        agents_local.ask(tmp_path, "stop", "codex-one", notify=notify, wait=1.0, taken_wait=5.0, clock=clock, sleep=step)
    assert refused.value.code == "work_agent_local_no_answer"   # never "timed out, nothing ran": it was taken
    assert now[0] >= 5.0


def test_a_withdrawn_request_never_runs_even_queued_behind_another(tmp_path):
    """claude-app@e-home's probe on fb155188: A runs, B waits behind it, B's pb withdraws it. B must not run."""

    host, channel, program = _host_for(tmp_path)
    dispatcher = machine_agents.Dispatcher(Path(host.field_root) / "machine-agent-requests.json")
    ran = []
    base = agents_local.folder(host.field_root)
    base.mkdir(parents=True)
    for rid, name in (("al_aaaaaaaaaaaaaaaaaaaaaa", "one"), ("al_bbbbbbbbbbbbbbbbbbbbbb", "two")):
        (base / f"{rid}.request.json").write_text(json.dumps({"request_id": rid, "action": "stop", "worker_name": name}))
        os.utime(base / f"{rid}.request.json", (time.time() - (10 if name == "one" else 5),) * 2)

    class Slow:
        def __init__(self, _host, **_kw):
            pass

        def handle(self, raw):
            ran.append(raw["worker_name"])
            if raw["worker_name"] == "one":   # while A runs, B's pb gives up and withdraws it
                (base / "al_bbbbbbbbbbbbbbbbbbbbbb.request.json").unlink()
            return {"request_id": raw["request_id"], "state": "stopped"}

    async def runner_dispatch(h, raw, *, take=None, runner=None):
        return await machine_agents.Dispatcher.run_here(dispatcher, h, raw, take=take, runner=Slow)

    dispatcher.run_here = runner_dispatch
    server = agents_local.LocalAgentServer(lambda: host, lambda h: dispatcher, lambda: None)
    assert asyncio.run(server.serve_once(host)) == 1
    assert ran == ["one"]
    assert sorted(p.name for p in base.iterdir()) == ["al_aaaaaaaaaaaaaaaaaaaaaa.outcome.json"]


@pytest.mark.parametrize(("action", "name"), [("run", "codex-one"), ("cancel", "codex-one"), ("resume", ""),
                                              ("resume", "-rf"), ("resume", "a b")])
def test_only_resume_or_stop_of_a_plain_name_is_written(tmp_path, action, name):
    with pytest.raises(DomainError) as refused:
        agents_local.ask(tmp_path, action, name, notify=lambda root: True)
    assert refused.value.code == "work_agent_local_request_invalid"
    assert not agents_local.folder(tmp_path).exists()


def test_the_request_file_holds_only_the_action_the_name_and_ids(tmp_path):
    seen = {}

    def notify(root):
        [path] = agents_local.folder(root).glob("*.request.json")
        seen.update(json.loads(path.read_text()))
        seen["mode"] = oct(path.stat().st_mode & 0o777)
        assert agents_local.take(root, seen["request_id"])
        agents_local.answer(root, seen["request_id"], {"state": "stopped"})
        return True

    assert agents_local.ask(tmp_path, "stop", "codex-one", notify=notify)["state"] == "stopped"
    assert set(seen) == {"request_id", "action", "worker_name", "requested_at", "mode"}
    assert seen["mode"] == "0o600"
    assert not list(agents_local.folder(tmp_path).glob("*.json"))   # pb removes both files


# --- the relay's side ---------------------------------------------------------------------------------------------------
def test_malformed_and_stale_requests_are_dropped_unrun(tmp_path):
    base = agents_local.folder(tmp_path)
    base.mkdir()
    (base / "al_aaaaaaaaaaaaaaaaaaaaaa.request.json").write_text("{not json")
    (base / "al_bbbbbbbbbbbbbbbbbbbbbb.request.json").write_text(json.dumps(
        {"request_id": "al_bbbbbbbbbbbbbbbbbbbbbb", "action": "run", "worker_name": "x"}))
    stale = base / "al_cccccccccccccccccccccc.request.json"
    stale.write_text(json.dumps({"request_id": "al_cccccccccccccccccccccc", "action": "stop", "worker_name": "x"}))
    os.utime(stale, (time.time() - 600, time.time() - 600))
    good = {"request_id": "al_dddddddddddddddddddddd", "action": "resume", "worker_name": "codex-one"}
    (base / "al_dddddddddddddddddddddd.request.json").write_text(json.dumps(good))
    assert agents_local.pending(tmp_path) == [good]
    assert [p.name for p in base.iterdir()] == ["al_dddddddddddddddddddddd.request.json"]


def test_the_relay_runs_it_under_the_boards_own_lock(tmp_path):
    """A local request and a board request on the same Dispatcher never run at once."""

    host, channel, program = _host_for(tmp_path)
    dispatcher = machine_agents.Dispatcher(Path(host.field_root) / "machine-agent-requests.json")
    inside, overlap = [0], [0]

    class Slow:
        def __init__(self, _host, **_kw):
            pass

        def handle(self, raw):
            inside[0] += 1
            overlap[0] = max(overlap[0], inside[0])
            time.sleep(0.2)
            inside[0] -= 1
            return {"request_id": raw["request_id"], "state": "stopped"}

    async def both():
        reports = []

        async def report(payload):
            reports.append(payload)

        board = dispatcher.take(host, [{"request_id": "ar_board", "action": "stop", "worker_name": "x"}], report,
                                runner=Slow)
        local = asyncio.create_task(dispatcher.run_here(host, {"request_id": "al_x", "action": "stop",
                                                              "worker_name": "x"}, runner=Slow))
        await asyncio.gather(*board, local)
        return reports, local.result()

    reports, local = asyncio.run(both())
    assert overlap[0] == 1
    assert local["state"] == "stopped" and [r["request_id"] for r in reports] == ["ar_board"]
    assert "al_x" not in json.loads(dispatcher.path.read_text())   # the board never hears a local request


def test_end_to_end_resume_through_the_socket_records_the_session_for_the_board(tmp_path):
    """pb's request reaches a running server over the real socket, the runner starts the agent's own resume line, and
    the relay's record (the board's Stop and Terminal) has the session; the server turns the channels at once."""

    host, channel, program = _host_for(tmp_path)
    tmux = FakeTmux()
    dispatcher = machine_agents.Dispatcher(Path(host.field_root) / "machine-agent-requests.json")
    started = threading.Event()
    server = agents_local.LocalAgentServer(lambda: host, lambda h: dispatcher, started.set)

    async def runner_dispatch(h, raw, *, take=None, runner=None):
        return await machine_agents.Dispatcher.run_here(dispatcher, h, raw, take=take,
                                                        runner=lambda hh: _runner(hh, tmux, program))

    dispatcher.run_here = runner_dispatch
    result = {}

    async def main():
        server.ensure_started()
        for _ in range(50):   # the listener is bound
            if agents_local.folder(host.field_root).parent.exists() and notify_machine_agents(host.field_root):
                break
            await asyncio.sleep(0.02)
        result.update(await asyncio.to_thread(agents_local.ask, host.field_root, "resume", channel.worker_name,
                                              wait=10))
        await server.stop(host.field_root)

    asyncio.run(main())
    assert result["state"] == "running" and result["worker_name"] == channel.worker_name
    assert started.is_set()
    row = machine_agents.Record(Path(host.field_root) / "machine-agents.json").read()[channel.worker_name]
    assert row["session_id"] in tmux.sessions


# --- --all-stopped-since -----------------------------------------------------------------------------------------------
def test_gone_marks_keep_the_first_time_and_clear_when_it_runs(tmp_path):
    agents_local.mark_gone(tmp_path, "a", True, wall=lambda: 1_000_000.0)
    agents_local.mark_gone(tmp_path, "a", True, wall=lambda: 2_000_000.0)    # still gone: the first time stays
    assert json.loads((tmp_path / agents_local.GONE_FILE).read_text()) == {"a": "1970-01-12T13:46:40Z"}
    agents_local.mark_gone(tmp_path, "a", False)
    assert json.loads((tmp_path / agents_local.GONE_FILE).read_text()) == {}


def test_stopped_since_takes_the_relays_stops_and_gone_marks_at_or_after_the_time(tmp_path):
    (tmp_path / "machine-agents.json").write_text(json.dumps({
        "board-stopped": {"stopped_at": "2026-12-10T12:00:00Z"},
        "stopped-earlier": {"stopped_at": "2026-12-10T09:00:00Z"},
        "running": {"session_id": "$1", "name": "running", "started_at": "2026-12-10T08:00:00Z"}}))
    (tmp_path / agents_local.GONE_FILE).write_text(json.dumps({"quit": "2026-12-10T11:00:00Z",
                                                               "gone-earlier": "2026-12-09T23:00:00Z"}))
    since = agents_local.parse_since("2026-12-10T10:00Z")
    names = ["board-stopped", "stopped-earlier", "running", "quit", "gone-earlier", "unknown"]
    assert agents_local.stopped_since(tmp_path, names, since) == ["board-stopped", "quit"]


@pytest.mark.parametrize("text", ["yesterday", "2026-12-10", "10:00", ""])
def test_a_time_that_is_not_utc_is_refused(text):
    with pytest.raises(DomainError) as refused:
        agents_local.parse_since(text)
    assert refused.value.code == "work_agent_local_request_invalid"


# --- the command -------------------------------------------------------------------------------------------------------
def _main(tmp_path, argv, asker=None):
    host, channel, program = _host_for(tmp_path)
    out = io.StringIO()
    asked = []

    def default(root, action, name):
        asked.append((action, name))
        return {"state": "running" if action == "resume" else "stopped", "worker_name": name}

    status = agents_local.main(argv, out=out, load_host=lambda config: host, asker=asker or default)
    return status, out.getvalue(), asked, channel


def test_pb_agents_resume_takes_the_alias_or_the_stable_name(tmp_path):
    status, text, asked, channel = _main(tmp_path, ["agents", "resume", "codex-one"])
    assert (status, asked) == (1, []) and text.startswith("ERROR work_agent_local_unknown_agent")
    host, channel, _ = _host(tmp_path / "again")
    out = io.StringIO()
    asked = []
    status = agents_local.main(["agents", "resume", channel.worker_name, "--format", "brief"], out=out,
                               load_host=lambda c: host,
                               asker=lambda root, action, name: asked.append(name) or {"state": "running"})
    assert status == 0 and asked == [channel.worker_name]
    assert out.getvalue() == f"OK\n{channel.worker_name}: started; Stop and Terminal follow on the board\n"


@pytest.mark.parametrize("argv", [["agents", "resume"], ["agents", "stop", "x", "--all-stopped-since", "2026-12-10T10:00Z"],
                                  ["agents", "resume", "x", "--all-stopped-since", "2026-12-10T10:00Z"]])
def test_one_agent_or_all_stopped_since_never_both_or_neither(tmp_path, argv):
    status, text, asked, _ = _main(tmp_path, argv)
    assert status == 1 and asked == [] and text.startswith("ERROR work_agent_local_request_invalid")


def test_a_refusal_is_printed_with_its_code_and_sentence(tmp_path):
    host, channel, _ = _host(tmp_path)
    out = io.StringIO()
    status = agents_local.main(["agents", "resume", channel.worker_name], out=out, load_host=lambda c: host,
                               asker=lambda *a: {"state": "refused", "code": "work_agent_already_running"})
    assert status == 1
    assert out.getvalue() == (f"ERROR work_agent_already_running\n{channel.worker_name}: work_agent_already_running: "
                              "That agent is already running on this machine.\n")


def test_all_stopped_since_resumes_each_one_by_one(tmp_path):
    host, channel, _ = _host(tmp_path)
    agents_local.mark_gone(host.field_root, channel.worker_name, True)
    out, asked = io.StringIO(), []
    status = agents_local.main(["agents", "resume", "--all-stopped-since", "2026-01-01T00:00:00Z", "--format", "json"],
                               out=out, load_host=lambda c: host,
                               asker=lambda root, action, name: asked.append(name) or {"state": "running"})
    assert status == 0 and asked == [channel.worker_name]
    assert json.loads(out.getvalue()) == {"ok": True, "result": {"agents": [
        {"state": "running", "worker_name": channel.worker_name}]}}


def test_pb_hands_plain_agents_to_the_client_program_and_keeps_resume_and_stop():
    assert agents_local.handles(["agents", "resume", "x"]) and agents_local.handles(["--format", "json", "agents", "stop", "x"])
    assert not agents_local.handles(["agents"]) and not agents_local.handles(["agents", "--all"])
