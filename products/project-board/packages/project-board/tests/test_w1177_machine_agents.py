"""W1177: the relay runs, resumes and stops a person's agent on this machine, built only from its own record.

claude-e-main's conditions (6 Dec 16:48Z), tested first with a fake tmux: argv only from this machine's captured
start line (1); stop only a session this relay started, by its recorded id, after checking it still runs the program
(3); every request checked against this machine's own state, nothing runs on a refusal (4).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from project_board.client import host_config, machine_agents
from project_board.contract.worker_identity import WorkerSessionIdentity


class FakeTmux:
    """tmux as the runner sees it: sessions by id, each with a name and the commands its panes run."""

    def __init__(self, *, installed: bool = True, exits_on: str = "/quit") -> None:
        self.installed, self.exits_on = installed, exits_on
        self.sessions: dict[str, dict] = {}
        self.calls: list[list[str]] = []
        self._next = 1

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")   # noqa: E731
        bad = subprocess.CompletedProcess(argv, 1, "", "no")
        verb = argv[1]
        if not self.installed:
            raise FileNotFoundError("tmux")
        if verb == "-V":
            return ok("tmux 3.4")
        if verb == "has-session":
            target = argv[3]
            if target.startswith("="):
                return ok() if any(s["name"] == target[1:] for s in self.sessions.values()) else bad
            return ok() if target in self.sessions else bad
        if verb == "new-session":
            name, cwd = argv[argv.index("-s") + 1], argv[argv.index("-c") + 1]
            command = argv[argv.index("--") + 1:]
            sid = f"${self._next}"
            self._next += 1
            index, program = machine_agents.program_of(command)
            self.sessions[sid] = {"name": name, "cwd": cwd, "argv": command, "commands": [program]}
            return ok(sid + "\n")
        if verb == "display-message":
            sid = argv[argv.index("-t") + 1]
            return ok(self.sessions[sid]["name"] + "\n") if sid in self.sessions else bad
        if verb == "list-panes":
            sid = argv[argv.index("-t") + 1]
            return ok("\n".join(self.sessions[sid]["commands"])) if sid in self.sessions else bad
        if verb == "send-keys":
            sid = argv[3]
            if argv[4:] == ["-l", self.exits_on]:
                self.sessions.pop(sid, None)
            return ok()
        if verb == "kill-session":
            self.sessions.pop(argv[3], None)
            return ok()
        return bad


def _host(tmp_path: Path, *, launch=None, cwd=None, runtime="codex", profile=None):
    root = tmp_path / "agents"
    workspace = root / "codex-one"
    workspace.mkdir(parents=True)
    host = host_config.initialize_host_config(
        target_id="target", endpoint="https://runtime.example/mcp", tenant="tenant", platform_project="project",
        host_id="host-one", allowed_roots=[str(root)], source_repositories={}, config_path=tmp_path / "relay.json",
        state_root=tmp_path / "state")
    identity = WorkerSessionIdentity.create(runtime, "11111111-1111-4111-8111-111111111111")
    program = tmp_path / "bin" / machine_agents.PROGRAMS[runtime]
    program.parent.mkdir()
    program.write_text("#!/bin/sh\n")
    os.chmod(program, 0o755)
    default_launch = {"argv": [str(program), "--dangerously-bypass-approvals-and-sandbox"] if runtime == "codex"
                      else ["claude", "--dangerously-skip-permissions"],
                      "cwd": str(cwd or workspace), "tmux_session": "codex-one"}
    channel = host_config.enroll_worker_channel(
        host.path, identity=identity, profile="problem-board-codex-one", authorized=True,
        working_directory=str(workspace), runtime_launch=default_launch if launch is None else launch,
        claude_profile=profile)
    return host_config.HostRelayConfig.load(host.path), channel, program


def _runner(host, tmux, program=None, **kw):
    which = (lambda name: str(program) if program and Path(program).name == name else None)
    return machine_agents.AgentRunner(host, tmux=machine_agents.Tmux(tmux), which=which, sleep=lambda s: None, **kw)


def test_resume_runs_the_captured_line_in_a_detached_tmux_session_and_records_its_id(tmp_path):
    host, channel, program = _host(tmp_path)
    tmux = FakeTmux()
    report = _runner(host, tmux, program).handle(
        {"request_id": "r1", "action": "resume", "worker_name": channel.worker_name})
    assert report == {"request_id": "r1", "state": "running", "worker_name": channel.worker_name}
    [(sid, session)] = tmux.sessions.items()
    assert session["name"] == "codex-one"
    assert session["argv"] == [str(program), "resume", channel.runtime_session_id,
                               "--dangerously-bypass-approvals-and-sandbox"]   # the recorded flags, nothing added
    record = machine_agents.Record(host.field_root / "machine-agents.json").read()
    assert record[channel.worker_name]["session_id"] == sid


def test_a_claude_resume_names_its_account_folder_and_the_program_found_here(tmp_path):
    host, channel, program = _host(tmp_path, runtime="claude-code",
                                   profile={"config_dir": str(tmp_path / "acct"),
                                            "executable": str(tmp_path / "bin" / "claude")})
    tmux = FakeTmux()
    report = _runner(host, tmux, program).handle(
        {"request_id": "r1", "action": "resume", "worker_name": channel.worker_name})
    assert report["state"] == "running"
    [session] = tmux.sessions.values()
    assert session["argv"][:3] == ["env", f"CLAUDE_CONFIG_DIR={tmp_path / 'acct'}", str(program)]
    assert "--resume" in session["argv"] and "--dangerously-skip-permissions" in session["argv"]


@pytest.mark.parametrize(("setup", "raw", "code"), [
    ({"launch": {}}, {"action": "resume"}, "work_agent_run_line_not_recorded"),                 # condition 1
    ({}, {"action": "resume", "worker_name": "claude-code-not-here"}, "work_agent_not_recorded_here"),  # 4
    ({"cwd": "/etc"}, {"action": "resume"}, "work_agent_run_root_refused"),                     # 4
    ({}, {"action": "explode"}, "work_agent_request_invalid"),
])
def test_a_request_is_refused_by_code_and_nothing_runs(tmp_path, setup, raw, code):
    host, channel, program = _host(tmp_path, **setup)
    tmux = FakeTmux()
    report = _runner(host, tmux, program).handle({"request_id": "r1", "worker_name": channel.worker_name, **raw})
    assert report == {"request_id": "r1", "state": "refused", "code": code}
    assert not any(call[1] == "new-session" for call in tmux.calls)


def test_no_runtime_or_no_tmux_on_this_machine_is_refused(tmp_path):
    host, channel, program = _host(tmp_path)
    raw = {"request_id": "r1", "action": "resume", "worker_name": channel.worker_name}
    program.unlink()
    assert _runner(host, FakeTmux())._resolve_program is not None
    assert _runner(host, FakeTmux(), None).handle(raw)["code"] == "work_agent_run_runtime_missing"
    host2, channel2, program2 = _host(tmp_path / "two")
    raw2 = {**raw, "worker_name": channel2.worker_name}
    assert _runner(host2, FakeTmux(installed=False), program2).handle(raw2)["code"] == "work_agent_run_tmux_missing"


def test_resume_never_attaches_to_a_session_of_that_name(tmp_path):
    host, channel, program = _host(tmp_path)
    tmux = FakeTmux()
    tmux.sessions["$9"] = {"name": "codex-one", "commands": ["zsh"]}   # someone's own session, same name
    report = _runner(host, tmux, program).handle(
        {"request_id": "r1", "action": "resume", "worker_name": channel.worker_name})
    assert report["code"] == "work_agent_already_running"
    assert set(tmux.sessions) == {"$9"}


def test_stop_ends_the_recorded_session_by_id_with_the_runtimes_exit(tmp_path):
    host, channel, program = _host(tmp_path)
    tmux = FakeTmux()
    runner = _runner(host, tmux, program)
    runner.handle({"request_id": "r1", "action": "resume", "worker_name": channel.worker_name})
    report = runner.handle({"request_id": "r2", "action": "stop", "worker_name": channel.worker_name})
    assert report == {"request_id": "r2", "state": "stopped", "worker_name": channel.worker_name}
    assert tmux.sessions == {}
    assert ["tmux", "send-keys", "-t", "$1", "-l", "/quit"] in tmux.calls
    assert not any(call[1] == "kill-session" for call in tmux.calls)


def test_stop_never_touches_a_session_found_by_name_or_one_running_something_else(tmp_path):
    host, channel, program = _host(tmp_path)
    tmux = FakeTmux()
    tmux.sessions["$9"] = {"name": "codex-one", "commands": ["codex"]}   # started by hand: not recorded here
    runner = _runner(host, tmux, program)
    assert runner.handle({"request_id": "r1", "action": "stop", "worker_name": channel.worker_name})["code"] == \
        "work_agent_not_running"
    assert "$9" in tmux.sessions
    machine_agents.Record(host.field_root / "machine-agents.json").put(
        channel.worker_name, {"session_id": "$9", "program": "codex", "name": "codex-one"})
    tmux.sessions["$9"]["commands"] = ["vim"]   # the id was reused by something else
    assert runner.handle({"request_id": "r2", "action": "stop", "worker_name": channel.worker_name})["code"] == \
        "work_agent_not_running"
    assert "$9" in tmux.sessions and not any(c[1] in {"send-keys", "kill-session"} for c in tmux.calls)


def test_stop_ends_the_session_by_id_after_the_wait(tmp_path):
    host, channel, program = _host(tmp_path)
    tmux = FakeTmux(exits_on="never")
    ticks = iter(range(0, 100, 5))
    runner = _runner(host, tmux, program, clock=lambda: float(next(ticks)))
    runner.handle({"request_id": "r1", "action": "resume", "worker_name": channel.worker_name})
    report = runner.handle({"request_id": "r2", "action": "stop", "worker_name": channel.worker_name})
    assert report["state"] == "stopped"
    assert ["tmux", "kill-session", "-t", "$1"] in tmux.calls


JOIN = "J" * 32


def test_run_is_refused_until_a_line_is_set_on_this_machine(tmp_path):
    host, _channel, program = _host(tmp_path)
    report = _runner(host, FakeTmux(), program).handle(
        {"request_id": "r1", "action": "run", "kind": "codex", "join_id": JOIN})
    assert report == {"request_id": "r1", "state": "refused", "code": "work_agent_run_line_not_set"}


def _with_line(host, runtime, line):
    return host_config.update_host_config(host.path, agent_line=(runtime, line))


def test_the_run_line_is_checked_against_the_allow_list_when_set(tmp_path):
    host, _channel, program = _host(tmp_path)
    for runtime, line in (("codex", "sh -c 'rm -rf /'"), ("codex", "env X=1 claude"), ("bash", "codex")):
        with pytest.raises(Exception) as caught:
            _with_line(host, runtime, line)
        assert getattr(caught.value, "code", "") == "work_agent_run_program_refused"
    updated = _with_line(host, "codex", f"env RUST_LOG=warn {program} --full-auto")
    assert updated.agent_lines["codex"] == ("env", "RUST_LOG=warn", str(program), "--full-auto")
    assert "codex" not in _with_line(host, "codex", "").agent_lines   # an empty line clears it


def test_run_starts_the_machines_line_in_a_new_folder_with_the_join_in_a_private_file(tmp_path):
    host, _channel, program = _host(tmp_path)
    host = _with_line(host, "codex", f"{program} --full-auto")
    tmux = FakeTmux()
    report = _runner(host, tmux, program).handle(
        {"request_id": "r1", "action": "run", "kind": "codex", "join_id": JOIN, "project_ref": "work:project:p"})
    assert report == {"request_id": "r1", "state": "running"}   # no name until the new agent listens
    [session] = tmux.sessions.values()
    folder = Path(session["cwd"])
    assert folder.parent == tmp_path / "agents" and folder.name == "codex-1" and session["name"] == "codex-1"
    assert session["argv"] == [str(program), "--full-auto", machine_agents.RUN_PROMPT]
    assert JOIN not in " ".join(session["argv"])   # never in the process list
    join_file = folder / machine_agents.JOIN_FILE
    assert join_file.read_text().split() == [host.endpoint, JOIN]
    assert oct(join_file.stat().st_mode & 0o777) == "0o600"
    # A second Run gets its own folder; the first is never reused.
    _runner(host, tmux, program).handle({"request_id": "r2", "action": "run", "kind": "codex", "join_id": JOIN})
    assert sorted(s["name"] for s in tmux.sessions.values()) == ["codex-1", "codex-2"]


def test_run_refuses_a_bad_join_or_a_line_whose_program_went_missing(tmp_path):
    host, _channel, program = _host(tmp_path)
    host = _with_line(host, "codex", f"{program}")
    tmux = FakeTmux()
    runner = _runner(host, tmux, program)
    assert runner.handle({"request_id": "r1", "action": "run", "kind": "codex", "join_id": "short"})["code"] == \
        "work_agent_request_invalid"
    program.unlink()
    assert runner.handle({"request_id": "r2", "action": "run", "kind": "codex", "join_id": JOIN})["code"] == \
        "work_agent_run_runtime_missing"
    assert tmux.sessions == {} and not (tmp_path / "agents" / "codex-1").exists()


def test_an_agent_run_from_the_board_is_stopped_by_its_folder_once_it_has_a_name(tmp_path):
    host, channel, program = _host(tmp_path)
    host = _with_line(host, "codex", f"{program}")
    tmux = FakeTmux()
    _runner(host, tmux, program).handle({"request_id": "r1", "action": "run", "kind": "codex", "join_id": JOIN})
    # The new agent listened in its folder: its channel now names that folder.
    new = WorkerSessionIdentity.create("codex", "22222222-2222-4222-8222-222222222222")
    folder = tmp_path / "agents" / "codex-1"
    channel2 = host_config.enroll_worker_channel(host.path, identity=new, profile="problem-board-codex-two",
                                                 authorized=True, working_directory=str(folder))
    host = host_config.HostRelayConfig.load(host.path)
    report = _runner(host, tmux, program).handle(
        {"request_id": "r2", "action": "stop", "worker_name": channel2.worker_name})
    assert report["state"] == "stopped" and tmux.sessions == {}


def test_a_recorded_program_other_than_claude_or_codex_is_refused(tmp_path):
    shell = tmp_path / "sh"
    shell.write_text("#!/bin/sh\n")
    os.chmod(shell, 0o755)
    host, channel, program = _host(tmp_path, runtime="claude-code",
                                   profile={"config_dir": str(tmp_path / "acct"), "executable": str(shell)})
    tmux = FakeTmux()
    report = _runner(host, tmux, program).handle(
        {"request_id": "r1", "action": "resume", "worker_name": channel.worker_name})
    assert report["code"] in {"work_agent_run_program_refused", "work_session_resume_executable_invalid"}
    assert not any(call[1] == "new-session" for call in tmux.calls)


@pytest.mark.parametrize("line", [["env", "A=1", "/x/codex", "-v"], ("env", "A=1", "/x/codex", "-v")])
def test_the_program_is_found_after_env_in_a_list_or_a_tuple(line):
    assert machine_agents.program_of(line) == (2, "codex")


# --- the relay side: each listed request runs once, its report is resent until the board stops listing it ---------

def test_a_listed_request_runs_once_and_a_lost_report_is_resent_never_rerun(tmp_path):
    import asyncio

    host, channel, program = _host(tmp_path)
    tmux = FakeTmux()
    reports, fail = [], [True]

    async def report(payload):
        reports.append(dict(payload))
        if fail.pop() if fail else False:
            raise OSError("board away")

    dispatcher = machine_agents.Dispatcher(tmp_path / "requests.json")
    raw = {"request_id": "r1", "action": "resume", "worker_name": channel.worker_name}

    async def scenario():
        await asyncio.gather(*dispatcher.take(host, [raw], report, runner=lambda h: _runner(h, tmux, program)))
        # The board lists it again (its report was lost): the stored report goes again; nothing runs again.
        again = machine_agents.Dispatcher(tmp_path / "requests.json")   # also after a restart
        await asyncio.gather(*again.take(host, [raw], report, runner=lambda h: _runner(h, tmux, program)))

    asyncio.run(scenario())
    assert [r["state"] for r in reports] == ["running", "running"]
    assert sum(1 for call in tmux.calls if call[1] == "new-session") == 1


def test_presence_hands_the_answer_to_the_agent_runner(tmp_path):
    import asyncio

    from project_board.client import machine

    host, _channel, _program = _host(tmp_path)
    machine.write_record(host.path, profile="problem-board-machine-x", host_id="host-one")
    seen = []
    presence = machine.Presence(on_answer=lambda h, profile, answer: seen.append((profile, answer["agent_requests"])))

    async def call(host, channel, action, object_ref, payload):
        return {"ok": True, "result": {"operation": action, "projects": [],
                                        "agent_requests": [{"request_id": "r1", "action": "stop"}]}}

    async def scenario():
        await presence.tick(host, host.path, call)

    asyncio.run(scenario())
    assert seen == [("problem-board-machine-x", [{"request_id": "r1", "action": "stop"}])]


def test_stop_leaves_a_reused_session_id_alone_when_its_name_differs(tmp_path):
    # After a reboot tmux numbers sessions from $1 again: the person's own Claude can hold the recorded id.
    host, channel, program = _host(tmp_path)
    tmux = FakeTmux()
    machine_agents.Record(host.field_root / "machine-agents.json").put(
        channel.worker_name, {"session_id": "$1", "program": "codex", "name": "codex-one"})
    tmux.sessions["$1"] = {"name": "my-own-work", "commands": ["codex"]}
    report = _runner(host, tmux, program).handle(
        {"request_id": "r1", "action": "stop", "worker_name": channel.worker_name})
    assert report["code"] == "work_agent_not_running"
    assert "$1" in tmux.sessions and not any(c[1] in {"send-keys", "kill-session"} for c in tmux.calls)
