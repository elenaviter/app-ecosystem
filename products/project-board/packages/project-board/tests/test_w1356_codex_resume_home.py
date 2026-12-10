"""W1356: the board's play on a Codex agent ran `codex resume <id>` with no CODEX_HOME, so Codex looked in
~/.codex, printed "No saved session found" and exited within a second, and the row stayed on Starting. A Codex resume
now carries the account home pb listen bound for the agent's conversation (W1348); a start that ends at once is
reported as failed with its reason; and each start is judged by its own session, never refused by another agent's."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

from project_board.client import machine_agents

from test_w1177_machine_agents import FakeTmux, _host, _runner

SESSION = "11111111-1111-4111-8111-111111111111"


def _codex(tmp_path, *, launch=None):
    host, channel, program = _host(tmp_path, launch={} if launch is None else launch)
    home = tmp_path / "codex-accounts" / "ana"
    (home / "sessions" / "2026" / "12" / "10").mkdir(parents=True)
    return host, channel, program, home


def _binding(home, session=SESSION):
    return lambda worker_name: {"session_id": session, "pid": 1, "start": "x", "codex_home": str(home)}


def _env_words(tmux):
    """The account folder a start names (PATH, which every resume carries, is checked on its own)."""
    return [w for w in _all_env_words(tmux) if not w.startswith("PATH=")]


def _all_env_words(tmux):
    [call] = [c for c in tmux.calls if c[1] == "new-session"]
    words = call[:call.index("--")]
    return [words[i + 1] for i, w in enumerate(words) if w == "-e"]


def _resume(runner, channel, rid="r1"):
    return runner.handle({"request_id": rid, "action": "resume", "worker_name": channel.worker_name})


def test_a_codex_resume_runs_in_the_account_home_its_conversation_is_bound_to(tmp_path):
    host, channel, program, home = _codex(tmp_path)
    assert channel.runtime_session_id == SESSION
    tmux = FakeTmux()
    report = _resume(_runner(host, tmux, program, binding=_binding(home)), channel)
    assert report["state"] == "running"
    assert _env_words(tmux) == [f"CODEX_HOME={home}"]
    row = machine_agents.Record(host.field_root / "machine-agents.json").read()[channel.worker_name]
    assert (row["account_env"], row["account_dir"]) == ("CODEX_HOME", str(home))   # the next resume reads it again


def test_a_binding_for_another_conversation_or_a_home_that_is_gone_adds_nothing(tmp_path):
    host, channel, program, home = _codex(tmp_path)
    for binding in (_binding(home, session="22222222-2222-4222-8222-222222222222"),
                    _binding(tmp_path / "missing"), lambda worker_name: {}):
        tmux = FakeTmux()
        assert _resume(_runner(host, tmux, program, binding=binding), channel)["state"] == "running"
        assert _env_words(tmux) == []
        machine_agents.Record(host.field_root / "machine-agents.json").put(channel.worker_name, {})


def test_a_home_that_is_a_link_is_never_used(tmp_path):
    host, channel, program, home = _codex(tmp_path)
    link = tmp_path / "link-home"
    link.symlink_to(home)
    tmux = FakeTmux()
    _resume(_runner(host, tmux, program, binding=_binding(link)), channel)
    assert _env_words(tmux) == []


def test_the_binding_is_read_from_this_machines_field_store(tmp_path):
    from project_board.client.store import SharedFieldStore

    host, channel, program, home = _codex(tmp_path)
    runner = _runner(host, FakeTmux(), program)
    assert runner._field_binding(channel.worker_name) == {}   # no worker row yet: nothing, never a failure
    field = SharedFieldStore(host.field_root)
    path = field._worker_path(channel.worker_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"worker_name": "%s", "model_session_binding": {"session_id": "%s", "codex_home": "%s"}}'
                    % (channel.worker_name, SESSION, home))
    assert runner._field_binding(channel.worker_name)["codex_home"] == str(home)


class ExitingTmux(FakeTmux):
    """A program that ends as soon as tmux starts it, as Codex does when it can't find the conversation."""

    def __call__(self, argv):
        result = super().__call__(argv)
        if list(argv)[1] == "new-session":
            self.sessions.pop(result.stdout.strip(), None)
        return result


def test_a_start_that_ends_at_once_is_reported_failed_with_its_reason_never_left_on_starting(tmp_path):
    host, channel, program, home = _codex(tmp_path)
    runner = _runner(host, ExitingTmux(), program, binding=_binding(home))
    report = runner.confirm_start(_resume(runner, channel))
    # no conversation file under the home: the reason is that, in a code the board turns into a sentence
    assert report == {"request_id": "r1", "state": "refused", "code": "work_agent_resume_conversation_missing"}
    row = machine_agents.Record(host.field_root / "machine-agents.json").read()[channel.worker_name]
    assert "session_id" not in row and row["stopped_at"]   # it reads as stopped, so play can be pressed again

    (home / "sessions" / "2026" / "12" / "10" / f"rollout-2026-12-10T12-00-00-{SESSION}.jsonl").write_text("{}\n")
    runner = _runner(host, ExitingTmux(), program, binding=_binding(home))
    report = runner.confirm_start(_resume(runner, channel, "r2"))
    assert report == {"request_id": "r2", "state": "refused", "code": "work_agent_start_exited"}


def test_a_start_still_running_after_its_first_seconds_stays_running(tmp_path):
    host, channel, program, home = _codex(tmp_path)
    tmux = FakeTmux()
    runner = _runner(host, tmux, program, binding=_binding(home))
    first = _resume(runner, channel)
    assert runner.confirm_start(first) == first
    assert len(tmux.sessions) == 1   # left alone
    # a refusal, and a stop, are passed through untouched
    refused = {"request_id": "r9", "state": "refused", "code": "x"}
    assert runner.confirm_start(refused) == refused


def test_another_agents_new_session_with_a_reused_id_never_refuses_this_one(tmp_path):
    """tmux numbers sessions from $0 again after its server restarts: this agent's recorded "$1" now
    names another agent's new session, which must not read as this agent already running."""
    host, channel, program, home = _codex(tmp_path)
    tmux = FakeTmux()
    tmux.sessions["$1"] = {"name": "other-agent", "cwd": "/", "argv": ["codex"], "commands": ["codex"]}
    tmux._next = 2
    machine_agents.Record(host.field_root / "machine-agents.json").put(
        channel.worker_name, {"session_id": "$1", "name": "codex-one", "program": "codex"})
    report = _resume(_runner(host, tmux, program, binding=_binding(home)), channel)
    assert report["state"] == "running"
    # while its own session still runs under its name, it is refused as before
    again = _resume(_runner(host, tmux, program, binding=_binding(home)), channel, "r2")
    assert again == {"request_id": "r2", "state": "refused", "code": "work_agent_already_running"}


def test_the_dispatcher_reports_the_early_exit_and_watches_outside_its_lock(tmp_path):
    host, channel, program, home = _codex(tmp_path)
    reports, held = [], []
    dispatcher = machine_agents.Dispatcher(tmp_path / "requests.json")

    async def report(payload):
        reports.append(dict(payload))

    remembered = []

    def runner(h):
        agent = _runner(h, ExitingTmux(), program, binding=_binding(home))
        confirm = agent.confirm_start

        def watched(payload):
            held.append(dispatcher._lock.locked())
            # already in the done file before the watch: a relay restart inside it never runs the start again
            remembered.append(machine_agents.Record(tmp_path / "requests.json").read().get("r1", {}).get("state"))
            return confirm(payload)

        agent.confirm_start = watched
        return agent

    raw = {"request_id": "r1", "action": "resume", "worker_name": channel.worker_name}

    async def scenario():
        await asyncio.gather(*dispatcher.take(host, [raw], report, runner=runner))

    asyncio.run(scenario())
    assert reports == [{"request_id": "r1", "state": "refused", "code": "work_agent_resume_conversation_missing"}]
    assert held == [False]
    assert remembered == ["running"]
    stored = machine_agents.Record(tmp_path / "requests.json").read()["r1"]
    assert stored["state"] == "refused"   # a lost report is resent as the failure, never as running


def test_two_writers_of_the_record_never_lose_each_others_rows(tmp_path):
    """The review's repro: a start's watch marks agent A stopped (outside the Dispatcher's lock) while the next request
    records agent B's new session. Every write holds one lock and its own temporary file."""
    import threading

    lost = errors = 0
    for trial in range(200):
        record = machine_agents.Record(tmp_path / f"t{trial}" / "machine-agents.json")
        record.put("agent-a", {"session_id": "$1", "name": "a"})
        go = threading.Barrier(2)
        failures = []

        def write(name, row):
            go.wait()
            try:
                record.put(name, row)
            except Exception as exc:  # noqa: BLE001 - counted
                failures.append(exc)

        threads = [threading.Thread(target=write, args=("agent-a", {"stopped_at": "now"})),
                   threading.Thread(target=write, args=("agent-b", {"session_id": "$2", "name": "b"}))]
        [t.start() for t in threads]
        [t.join() for t in threads]
        rows = record.read()
        lost += "agent-b" not in rows or rows.get("agent-a") != {"stopped_at": "now"}
        errors += len(failures)
        assert not [p for p in record.path.parent.iterdir() if p.name.endswith(".tmp")]   # nothing left behind
    assert (lost, errors) == (0, 0)


def test_a_line_captured_in_another_agents_folder_is_never_used(tmp_path):
    """An agent's captured line named another agent's folder and tmux session, and its alias was empty, so its play
    started a session under the other agent's name in the other agent's folder. It now starts in its own folder, under
    its own folder's name, with its line rebuilt."""
    other = tmp_path / "agents" / "other-agent@machine"
    other.mkdir(parents=True)
    host, channel, program, home = _codex(tmp_path, launch={"argv": ["codex", "-C", str(other), "--search"],
                                                            "cwd": str(other), "tmux_session": "other-agent@machine"})
    tmux = FakeTmux()
    report = _resume(_runner(host, tmux, program, binding=_binding(home)), channel)
    assert report["state"] == "running"
    [session] = tmux.sessions.values()
    assert session["cwd"] == channel.working_directory
    assert session["name"] == Path(channel.working_directory).name != "other-agent@machine"
    assert str(other) not in session["argv"] and "-C" in session["argv"]
    assert session["argv"][session["argv"].index("-C") + 1] == channel.working_directory


def test_with_no_alias_the_session_is_named_after_the_agents_own_folder():
    assert machine_agents._session_name("other@machine", "", "codex-x", folder="/w/own@machine") == "own@machine"
    assert machine_agents._session_name("rec", "alias-one", "codex-x", folder="/w/f") == "alias-one"
    assert machine_agents._session_name("rec", "", "codex-x") == "rec"


def test_a_resume_carries_the_persons_path_so_codex_finds_node(tmp_path, monkeypatch):
    monkeypatch.setattr(machine_agents, "person_path", lambda refresh=False: "/opt/node/bin:/usr/bin")
    host, channel, program, home = _codex(tmp_path)
    tmux = FakeTmux()
    _resume(_runner(host, tmux, program, binding=_binding(home)), channel)
    [path] = [w for w in _all_env_words(tmux) if w.startswith("PATH=")]
    assert path.split("=", 1)[1].split(os.pathsep)[:3] == [str(program.parent), "/opt/node/bin", "/usr/bin"]


class DeadPaneTmux(FakeTmux):
    """A program that ends at once while its pane is kept (remain-on-exit): the session stays, its pane is dead."""

    def __call__(self, argv):
        argv = list(argv)
        if argv[1] == "set-option":
            self.calls.append(argv)
            sid = argv[3]
            if sid in self.sessions:
                self.sessions[sid]["kept"] = argv[-1] == "on"
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1] == "display-message" and "#{pane_dead}" in argv[-1]:
            self.calls.append(argv)
            sid = argv[argv.index("-t") + 1]
            gone = sid not in self.sessions
            return subprocess.CompletedProcess(argv, 1 if gone else 0, "" if gone else "1\t1\n", "")
        if argv[1] == "capture-pane":
            self.calls.append(argv)
            return subprocess.CompletedProcess(
                argv, 0, "\nError: No saved session found with ID x\x1b[0m\nPane is dead (status 1, now)\n\n", "")
        return super().__call__(argv)


def test_an_early_exit_logs_how_it_ended_and_removes_the_kept_pane(tmp_path, caplog):
    import logging

    host, channel, program, home = _codex(tmp_path)
    tmux = DeadPaneTmux()
    runner = _runner(host, tmux, program, binding=_binding(home))
    first = _resume(runner, channel)
    [call] = [c for c in tmux.calls if c[1] == "new-session"]
    assert call[-4:] == [";", "set-option", "remain-on-exit", "on"]   # kept from its start, in the same tmux call
    with caplog.at_level(logging.INFO, logger="project_board.client.machine_agents"):
        report = runner.confirm_start(first)
    assert report["state"] == "refused"
    assert tmux.sessions == {}   # the dead pane's session is removed, by its exact id
    [line] = [r.getMessage() for r in caplog.records if "outcome=exited" in r.getMessage()]
    assert "status=1" in line and 'last="Error: No saved session found with ID x[0m"' in line


def test_a_start_still_running_after_the_watch_no_longer_keeps_its_pane(tmp_path):
    host, channel, program, home = _codex(tmp_path)
    tmux = FakeTmux()
    runner = _runner(host, tmux, program, binding=_binding(home))
    runner.confirm_start(_resume(runner, channel))
    keeps = [c[-1] for c in tmux.calls if "remain-on-exit" in c]
    assert keeps == ["on", "off"]


DAEMON = ["/home/ana/.codex-accounts/ana/packages/app-server-daemon/releases/0.175.0/bin/codex", "app-server",
          "--listen", "unix://", "--analytics-default-enabled", "--managed-daemon"]


def test_a_captured_codex_app_server_line_is_never_resumed_the_line_is_rebuilt(tmp_path):
    """The captured line was Codex's shared app-server daemon, in the agent's own folder: resuming it appended
    'app-server --listen unix:// --managed-daemon' after the conversation id and Codex exited at once."""
    host, channel, program, home = _codex(tmp_path / "x", launch={
        "argv": DAEMON, "cwd": str(Path(_host_root(tmp_path / "x")) / "codex-one"), "tmux_session": "other@machine"})
    tmux = FakeTmux()
    assert _resume(_runner(host, tmux, program, binding=_binding(home)), channel)["state"] == "running"
    [session] = tmux.sessions.values()
    words = [str(w) for w in session["argv"]]
    assert "resume" in words and SESSION in words
    assert not {"app-server", "--listen", "--managed-daemon", "unix://"} & set(words)
    assert session["name"] != "other@machine"


def _host_root(tmp_path):
    return Path(tmp_path) / "agents"


def test_a_claude_agent_with_a_line_from_another_folder_resumes_in_that_folder_under_its_own_name(tmp_path):
    """Claude Code keeps a conversation under the folder it ran in, so a Claude agent keeps its captured folder; only
    another agent's tmux name is dropped."""
    other = tmp_path / "agents" / "other-agent@machine"
    other.mkdir(parents=True)
    host, channel, program = _host(
        tmp_path, runtime="claude-code",
        profile={"config_dir": str(tmp_path / "acct"), "executable": str(tmp_path / "bin" / "claude")},
        launch={"argv": ["claude", "--dangerously-skip-permissions"], "cwd": str(other),
                "tmux_session": "other-agent@machine"})
    tmux = FakeTmux()
    assert _runner(host, tmux, program).handle(
        {"request_id": "r1", "action": "resume", "worker_name": channel.worker_name})["state"] == "running"
    [session] = tmux.sessions.values()
    assert session["cwd"] == str(other)
    assert session["name"] != "other-agent@machine"
    assert "--dangerously-skip-permissions" in [str(w) for w in session["argv"]]


def test_a_session_left_with_a_dead_pane_never_blocks_a_resume_and_is_not_shown_running(tmp_path):
    """The relay restarted within a start's watch, so the pane it kept stayed after the program ended: the board must
    not show Stop for it, and Resume removes it by its exact id and starts again."""
    host, channel, program, home = _codex(tmp_path)
    tmux = FakeTmux()
    runner = _runner(host, tmux, program, binding=_binding(home))
    first = _resume(runner, channel)   # no watch: as if the relay restarted here
    [sid] = tmux.sessions
    tmux.sessions[sid]["dead"] = True
    assert machine_agents.board_start(Path(host.field_root) / "machine-agents.json", channel.worker_name,
                                      tmux=machine_agents.Tmux(tmux)) == {}
    again = _resume(runner, channel, rid="r2")
    assert first["state"] == again["state"] == "running"
    assert sid not in tmux.sessions and len(tmux.sessions) == 1
