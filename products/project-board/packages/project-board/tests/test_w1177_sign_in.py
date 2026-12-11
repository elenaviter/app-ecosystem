"""W1177 sign-in: Run with an account not yet signed in on this machine signs it in first, in the agent's own session.

The operator, 7 Dec 2026 about 01:54Z: "we must have the smooth and intuitive story for any kind of user in UI.
including the case when on machine no yet p;rofile for claude code and for codex and one should be creted for user
account". claude-e-main's security GO (7 Dec 02:01Z): the folder from the checked address only, a direct child made
with plain mkdir and link-checked; the login fixed in the client; the account checked between login and start; the
session's history cleared before the agent; the login lapses after 15 minutes; never on another person's machine.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from project_board.client import machine_agents
from test_w1177_machine_agents import (  # noqa: F401 - the autouse fixture is used by name
    EMAIL, JOIN, FakeTmux, _home_and_stub_tmux, _host, _run, _runner)

UNKNOWN = {"accounts": lambda kind, email: None}   # this machine has no sign-in for the account yet


def _options(tmux: FakeTmux):
    def call(argv):
        argv = list(argv)
        if argv[:2] == ["tmux", "show-options"]:
            tmux.calls.append(argv)
            sid = argv[argv.index("-t") + 1]
            import subprocess
            if sid not in tmux.sessions:
                return subprocess.CompletedProcess(argv, 1, "", "no")
            return subprocess.CompletedProcess(argv, 0, tmux.sessions[sid].get("options", {}).get(argv[-1], ""), "")
        return tmux(argv)
    return call


def _runner_with(host, tmux, program, **kw):
    runner = _runner(host, tmux, program, **{**UNKNOWN, **kw})
    runner.tmux = machine_agents.Tmux(_options(tmux))
    return runner


def test_sign_in_makes_the_claude_folder_and_runs_login_check_and_clear_before_the_agent(tmp_path,
                                                                                       _home_and_stub_tmux):
    home = _home_and_stub_tmux
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    report = _run(_runner_with(host, tmux, program), "claude-code", "ana@mint", sign_in=True)
    assert report == {"request_id": "r1", "state": "running"}
    folder = home / ".claude-accounts" / EMAIL
    assert folder.is_dir() and not folder.is_symlink()
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((home / ".claude-accounts").stat().st_mode) == 0o700
    [session] = tmux.sessions.values()
    profile = f"{home}/.claude-accounts/{EMAIL}"
    window = session["tmux"][-1]
    steps = (f"cd ~/.kdcube/pb/workspaces/ana@mint && tmux set-option @pb_signing_in 1 "
             f"&& env CLAUDE_CONFIG_DIR='{profile}' claude auth login --claudeai --email '{EMAIL}' "
             f"&& pb machine account-check claude-code '{EMAIL}' && tmux set-option @pb_signing_in 0 "
             f"&& tmux clear-history && clear && env CLAUDE_CONFIG_DIR='{profile}' "
             "CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1 claude --add-dir ~/.kdcube/pb/workspaces ")
    assert steps in window
    [row] = machine_agents.Record(Path(host.field_root) / "machine-agents.json").read().values()
    assert row["sign_in_until"] > 0


def test_sign_in_makes_the_codex_home_and_runs_the_device_login_first(tmp_path, _home_and_stub_tmux):
    home = _home_and_stub_tmux
    host, _channel, program = _host(tmp_path)
    tmux = FakeTmux()
    assert _run(_runner_with(host, tmux, program), "codex", "cx@mint", sign_in=True)["state"] == "running"
    codex_home = (home / ".codex-accounts" / EMAIL).resolve()
    assert codex_home.is_dir() and not (home / ".codex").exists()   # never the default home
    [session] = tmux.sessions.values()
    assert session["tmux"][-1].startswith(
        f"tmux set-option @pb_signing_in 1 && env CODEX_HOME={codex_home} codex login --device-auth "
        f"&& pb machine account-check codex {EMAIL} && tmux set-option @pb_signing_in 0 && tmux clear-history "
        f"&& clear && env CODEX_HOME={codex_home} codex -C . --sandbox danger-full-access")


def test_without_sign_in_an_unknown_account_is_still_refused_and_nothing_is_made(tmp_path, _home_and_stub_tmux):
    home = _home_and_stub_tmux
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    report = _run(_runner_with(host, tmux, program), "claude-code", "ana@mint")
    assert report["code"] == "work_agent_account_not_on_machine"
    assert not (home / ".claude-accounts").exists() and not tmux.sessions


def test_sign_in_for_an_account_already_signed_in_just_runs(tmp_path, _home_and_stub_tmux):
    host, _channel, program = _host(tmp_path)
    tmux = FakeTmux()
    runner = _runner(host, tmux, program)   # this machine has the account and it is signed in
    report = runner.handle({"request_id": "r1", "action": "run", "alias": "cx@mint", "kind": "codex",
                            "account": "Ana@Example.com", "join_id": JOIN, "sign_in": True})
    assert report == {"request_id": "r1", "state": "running"}
    [session] = tmux.sessions.values()
    assert "login" not in session["tmux"][-1] and "account-check" not in session["tmux"][-1]


def test_no_sign_in_on_another_persons_machine(tmp_path, _home_and_stub_tmux):
    # claude-e-main's point 3: the relay runs as the owner's OS user, so the login would land in the owner's home.
    home = _home_and_stub_tmux
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    report = _run(_runner_with(host, tmux, program, extra_person=True), "claude-code", "ana@mint", sign_in=True)
    assert report["code"] == "work_agent_sign_in_not_your_machine"
    assert not (home / ".claude-accounts").exists() and not tmux.sessions


@pytest.mark.parametrize("email", [".ana@example.com", "a/b@example.com", "a\\b@example.com", "a\x00@example.com",
                                   "ana@example.com/../x", "a..b@example.com", "ana@@example.com", "ana b@example.com",
                                   "'ana'@example.com"])
def test_a_bad_address_is_refused_before_any_path_is_built(tmp_path, _home_and_stub_tmux, email):
    home = _home_and_stub_tmux
    with pytest.raises(machine_agents.DomainError) as raised:
        machine_agents.make_account_folder("claude-code", email, home=home)
    assert raised.value.code == "work_agent_account_not_on_machine"
    assert not (home / ".claude-accounts").exists()


def test_a_link_at_the_folder_name_or_the_root_is_refused_never_followed(tmp_path, _home_and_stub_tmux):
    home = _home_and_stub_tmux
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    root = home / ".claude-accounts"
    root.mkdir(mode=0o700)
    (root / EMAIL).symlink_to(elsewhere)
    with pytest.raises(machine_agents.DomainError) as raised:
        machine_agents.make_account_folder("claude-code", EMAIL, home=home)
    assert raised.value.code == "work_agent_sign_in_folder_refused"
    codex_root = home / ".codex-accounts"
    codex_root.symlink_to(elsewhere)
    with pytest.raises(machine_agents.DomainError):
        machine_agents.make_account_folder("codex", EMAIL, home=home)
    assert list(elsewhere.iterdir()) == []


def test_an_existing_root_keeps_its_modes(tmp_path, _home_and_stub_tmux):
    home = _home_and_stub_tmux
    root = home / ".claude-accounts"
    root.mkdir()
    os.chmod(root, 0o755)
    machine_agents.make_account_folder("claude-code", EMAIL, home=home)
    assert stat.S_IMODE(root.stat().st_mode) == 0o755


def test_the_login_is_fixed_in_the_client_and_takes_nothing_from_the_board_but_the_checked_address(
        tmp_path, _home_and_stub_tmux):
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    _run(_runner_with(host, tmux, program), "claude-code", "ana@mint", sign_in=True,
         login="rm -rf ~", argv=["sh"], sso=True)
    [session] = tmux.sessions.values()
    window = session["tmux"][-1]
    assert "rm -rf" not in window and "--sso" not in window and "--console" not in window
    assert window.count("claude auth login --claudeai --email ") == 1
    with pytest.raises(ValueError):
        machine_agents.run_script("claude-code", sign_in_email="a'b@example.com")


def test_the_account_check_after_login_stops_on_another_account(tmp_path, _home_and_stub_tmux, monkeypatch):
    home = _home_and_stub_tmux
    (home / ".claude-accounts" / EMAIL).mkdir(parents=True)
    monkeypatch.setattr(machine_agents.AgentRunner, "_signed_in", staticmethod(lambda kind, p, folder, email: False))
    ok, sentence = machine_agents.account_check("claude-code", "Ana@Example.com")
    assert not ok and sentence == f"You signed in as a different account. Sign in again with {EMAIL}."
    monkeypatch.setattr(machine_agents.AgentRunner, "_signed_in", staticmethod(lambda kind, p, folder, email: True))
    assert machine_agents.account_check("claude-code", EMAIL) == (True, "")
    assert machine_agents.account_check("claude-code", "nobody@example.com")[0] is False   # no folder at all


def test_a_login_still_open_after_its_time_is_killed_by_its_id_and_only_then(tmp_path, _home_and_stub_tmux):
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    now = [1000.0]
    runner = _runner_with(host, tmux, program, wall=lambda: now[0])
    _run(runner, "claude-code", "ana@mint", sign_in=True)
    [(sid, session)] = tmux.sessions.items()
    session["options"] = {machine_agents.SIGNING_OPTION: "1"}
    assert runner.lapse_sign_ins() == 0 and sid in tmux.sessions          # not yet: 15 minutes
    now[0] += machine_agents.SIGN_IN_SECONDS + 1
    assert runner.lapse_sign_ins() == 1 and sid not in tmux.sessions
    assert ["tmux", "kill-session", "-t", sid] in tmux.calls
    assert machine_agents.Record(Path(host.field_root) / "machine-agents.json").read() == {}


def test_a_finished_sign_in_or_another_session_under_that_id_is_left_running(tmp_path, _home_and_stub_tmux):
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    now = [1000.0]
    runner = _runner_with(host, tmux, program, wall=lambda: now[0])
    _run(runner, "claude-code", "ana@mint", sign_in=True)
    [(sid, session)] = tmux.sessions.items()
    session["options"] = {machine_agents.SIGNING_OPTION: "0"}            # the account check passed
    now[0] += machine_agents.SIGN_IN_SECONDS + 1
    assert runner.lapse_sign_ins() == 0 and sid in tmux.sessions
    [row] = machine_agents.Record(Path(host.field_root) / "machine-agents.json").read().values()
    assert "sign_in_until" not in row                                    # the agent runs on
    record = machine_agents.Record(Path(host.field_root) / "machine-agents.json")
    record.put("run:other", {"session_id": sid, "name": "someone-else", "sign_in_until": 1.0})
    session["options"] = {machine_agents.SIGNING_OPTION: "1"}
    assert runner.lapse_sign_ins() == 0 and sid in tmux.sessions        # the id names another session now


def test_a_login_as_another_account_is_marked_in_the_session_and_ended_at_the_lapse(tmp_path, _home_and_stub_tmux,
                                                                                    monkeypatch, caplog):
    home = _home_and_stub_tmux
    (home / ".claude-accounts" / EMAIL).mkdir(parents=True)
    marks = []
    with monkeypatch.context() as patch:
        patch.setenv("TMUX", "/tmp/tmux-501/default,1,0")
        patch.setattr(machine_agents.subprocess, "run", lambda argv, **kw: marks.append(argv))
        patch.setattr(machine_agents.AgentRunner, "_signed_in", staticmethod(lambda kind, p, folder, email: False))
        assert machine_agents.account_check("claude-code", EMAIL)[0] is False
    assert marks == [["tmux", "set-option", machine_agents.SIGNING_OPTION, machine_agents.OTHER_ACCOUNT]]
    (home / ".claude-accounts" / EMAIL).rmdir()
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    now = [1000.0]
    runner = _runner_with(host, tmux, program, wall=lambda: now[0])
    _run(runner, "claude-code", "ana@mint", sign_in=True)
    [(sid, session)] = tmux.sessions.items()
    session["options"] = {machine_agents.SIGNING_OPTION: machine_agents.OTHER_ACCOUNT}
    now[0] += machine_agents.SIGN_IN_SECONDS + 1
    caplog.set_level("INFO", logger=machine_agents.logger.name)
    assert runner.lapse_sign_ins() == 1 and sid not in tmux.sessions
    assert "work_agent_sign_in_other_account" in caplog.text and EMAIL not in caplog.text


def test_the_dispatcher_runs_another_persons_requests_as_an_extra_person(tmp_path):
    seen = []

    class Runner:
        def __init__(self, host, **kw):
            seen.append(kw)

        def handle(self, raw):
            return {"request_id": raw["request_id"], "state": "refused", "code": "x"}

    import asyncio

    async def go():
        dispatcher = machine_agents.Dispatcher(tmp_path / "requests.json")
        async def report(payload):
            return {"ok": True}
        tasks = dispatcher.take(object(), [{"request_id": "r1"}], report, runner=Runner, extra_person=True)
        await asyncio.gather(*tasks)
        tasks = dispatcher.take(object(), [{"request_id": "r2"}], report, runner=Runner)
        await asyncio.gather(*tasks)

    asyncio.run(go())
    assert seen == [{"extra_person": True}, {}]


def test_a_held_sign_in_is_listed_by_its_request_only_while_its_login_is_open(tmp_path, _home_and_stub_tmux):
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    now = [1000.0]
    runner = _runner_with(host, tmux, program, wall=lambda: now[0])
    _run(runner, "claude-code", "ana@mint", sign_in=True, project_ref="work:project:p1")
    [(sid, session)] = tmux.sessions.items()
    [(key, row)] = machine_agents.Record(Path(host.field_root) / "machine-agents.json").read().items()
    session["options"] = {machine_agents.SIGNING_OPTION: "1"}
    held = runner.held_sign_ins()
    assert list(held) == [row["request_id"]]
    assert held[row["request_id"]]["key"] == key and held[row["request_id"]]["session_id"] == sid
    assert held[row["request_id"]]["project_ref"] == row["project_ref"] != ""
    session["options"] = {machine_agents.SIGNING_OPTION: "0"}            # the account check passed
    assert runner.held_sign_ins() == {}
    session["options"] = {machine_agents.SIGNING_OPTION: machine_agents.OTHER_ACCOUNT}
    assert runner.held_sign_ins() == {}
    session["options"] = {machine_agents.SIGNING_OPTION: "1"}
    now[0] += machine_agents.SIGN_IN_SECONDS + 1                         # the 15 minutes are over
    assert runner.held_sign_ins() == {}


def test_a_run_without_sign_in_is_never_held(tmp_path, _home_and_stub_tmux):
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    runner = _runner_with(host, tmux, program, wall=lambda: 1000.0, accounts=lambda kind, email: "/acct")
    _run(runner, "claude-code", "ana@mint")
    for session in tmux.sessions.values():
        session["options"] = {machine_agents.SIGNING_OPTION: "1"}
    assert runner.held_sign_ins() == {}


def test_the_machines_connection_carries_a_sign_in_only_while_one_is_held_and_stays_open(tmp_path, monkeypatch):
    """W1177 pushed control: the machine Card's live connection is kept for as long as the relay runs (it carries the
    board's wake); a held sign-in's input rides it only while the sign-in is held, and ends with it."""
    import asyncio
    import contextlib
    from types import SimpleNamespace

    from project_board.client import machine_terminal, relay

    held = [{"ar_signin12345": {}}]
    monkeypatch.setattr(machine_agents.AgentRunner, "__init__", lambda self, host: None)
    monkeypatch.setattr(machine_agents.AgentRunner, "held_sign_ins", lambda self: held[0])
    monkeypatch.setattr(machine_terminal, "HELD_CHECK_SECONDS", 0.01)
    opened: list[str] = []
    hooks: dict = {}
    ended: list[bool] = []

    sent: list[tuple] = []

    class Client:
        connected = True

        def set_event_hook(self, key, hook):
            hooks[key] = hook

        async def action(self, *, object_ref, action, payload):
            sent.append((object_ref, action, payload))

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        opened.append(channel.profile)
        yield Client()

    terminals = SimpleNamespace(on_sign_in_input=lambda event: True, end_sign_ins=None)

    async def end():
        ended.append(True)

    terminals.end_sign_ins = end
    calls: list[tuple] = []

    async def direct(host, channel, action, object_ref, payload):
        calls.append((channel.profile, action, object_ref))

    owner = SimpleNamespace(connector=connector, _terminal_routes={}, _terminal_streams={},
                            _terminal_host=lambda host: terminals,
                            _machine_direct_call=direct, _machine_stream_retry={}, _sign_in_poke=None,
                            _on_machine_wake=lambda event: False, _on_builtins=lambda event: False,
                            MACHINE_STREAM_HEALTH_SECONDS=0.01,
                            _machine_stream_lost=lambda client: False)
    host = SimpleNamespace(host_id="studio")

    async def go():
        task = asyncio.get_running_loop().create_task(
            relay.ProblemBoardRelaySupervisor._run_machine_stream(owner, host, "machine-profile", first=True))
        await asyncio.sleep(0.05)
        assert opened == ["machine-profile"]
        assert hooks[machine_terminal.SIGN_IN_KEY] is terminals.on_sign_in_input
        assert [key for key in hooks if key.startswith("machine:wake:")]          # the wake rides it always
        await owner._terminal_routes[machine_terminal.SIGN_IN_KEY]("work:project:p1", machine_terminal.SCREEN_ACTION,
                                                                     {})
        assert calls == [("machine-profile", machine_terminal.SCREEN_ACTION, "work:project:p1")]
        # the sign-in's terminal opens in stream mode like every terminal: its output rides this same connection
        await owner._terminal_streams[machine_terminal.SIGN_IN_KEY](
            "work:project:p1", machine_terminal.SCREEN_ACTION, {"terminal_id": "t1", "stream": "s1"})
        assert sent == [("work:project:p1", machine_terminal.SCREEN_ACTION, {"terminal_id": "t1", "stream": "s1"})]
        held[0] = {}                                       # the login is done
        await asyncio.sleep(0.05)
        assert not task.done(), "the connection stays open for the wake"
        assert hooks[machine_terminal.SIGN_IN_KEY] is None
        assert machine_terminal.SIGN_IN_KEY not in owner._terminal_routes and ended == [True]
        assert machine_terminal.SIGN_IN_KEY not in owner._terminal_streams
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert all(hooks[key] is None for key in hooks if key.startswith("machine:wake:"))

    asyncio.run(go())


def test_a_held_sign_ins_routes_go_when_the_machines_connection_ends(tmp_path, monkeypatch):
    """The end-of-connection path (lost, refused, revoked or the relay stopping): with a sign-in still held, both the
    screen route and the stream route of the sign-in are gone once the machine stream ends, and the sign-ins end."""
    import asyncio
    import contextlib
    from types import SimpleNamespace

    from project_board.client import machine_terminal, relay

    monkeypatch.setattr(machine_agents.AgentRunner, "__init__", lambda self, host: None)
    monkeypatch.setattr(machine_agents.AgentRunner, "held_sign_ins", lambda self: {"ar_signin12345": {}})
    monkeypatch.setattr(machine_terminal, "HELD_CHECK_SECONDS", 0.01)
    ended: list[bool] = []

    class Client:
        connected = True

        def set_event_hook(self, key, hook):
            pass

        async def action(self, *, object_ref, action, payload):
            return None

    @contextlib.asynccontextmanager
    async def connector(host, channel, *, replacement_epoch):
        yield Client()

    async def end():
        ended.append(True)

    async def direct(host, channel, action, object_ref, payload):
        return None

    terminals = SimpleNamespace(on_sign_in_input=lambda event: True, end_sign_ins=end)
    owner = SimpleNamespace(connector=connector, _terminal_routes={}, _terminal_streams={},
                            _terminal_host=lambda host: terminals, _machine_direct_call=direct,
                            _machine_stream_retry={}, _sign_in_poke=None, _on_machine_wake=lambda event: False,
                            _on_builtins=lambda event: False, MACHINE_STREAM_HEALTH_SECONDS=0.01,
                            _machine_stream_lost=lambda client: False)

    async def go():
        task = asyncio.get_running_loop().create_task(relay.ProblemBoardRelaySupervisor._run_machine_stream(
            owner, SimpleNamespace(host_id="studio"), "machine-profile", first=True))
        await asyncio.sleep(0.05)
        assert machine_terminal.SIGN_IN_KEY in owner._terminal_routes
        assert machine_terminal.SIGN_IN_KEY in owner._terminal_streams
        task.cancel()                                      # the connection ends while the sign-in is still held
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert machine_terminal.SIGN_IN_KEY not in owner._terminal_routes
        assert machine_terminal.SIGN_IN_KEY not in owner._terminal_streams
        assert ended, "the held sign-ins end with the connection"

    asyncio.run(go())


# A Run still signing in is ended from the board by that Run's request id (the operator, 10 Dec 2026 07:56Z: "this row
# is frozen. i cannot change nothing in it and i cannot stop it."), under the lapse's own checks.
def _cancel(runner, run_request_id="r1"):
    return runner.handle({"request_id": "c1", "action": "cancel", "run_request_id": run_request_id})


def _signing(tmp_path, mark="1"):
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    runner = _runner_with(host, tmux, program)
    _run(runner, "claude-code", "ana@mint", sign_in=True)
    [(sid, session)] = tmux.sessions.items()
    session["options"] = {machine_agents.SIGNING_OPTION: mark}
    return host, tmux, runner, sid


@pytest.mark.parametrize("mark", ["1", machine_agents.OTHER_ACCOUNT])
def test_cancel_kills_a_run_still_signing_in_by_its_id_at_once(tmp_path, _home_and_stub_tmux, mark):
    host, tmux, runner, sid = _signing(tmp_path, mark)
    assert _cancel(runner) == {"request_id": "c1", "state": "stopped"}
    assert sid not in tmux.sessions and ["tmux", "kill-session", "-t", sid] in tmux.calls
    assert machine_agents.Record(Path(host.field_root) / "machine-agents.json").read() == {}


def test_cancel_leaves_a_run_past_its_sign_in_to_stop(tmp_path, _home_and_stub_tmux):
    _host_, tmux, runner, sid = _signing(tmp_path, "0")                  # the account check passed: the agent runs
    assert _cancel(runner) == {"request_id": "c1", "state": "refused", "code": "work_agent_cancel_not_signing"}
    assert sid in tmux.sessions and not any(call[:2] == ["tmux", "kill-session"] for call in tmux.calls)


def test_cancel_touches_nothing_for_another_run_or_a_reused_id(tmp_path, _home_and_stub_tmux):
    host, tmux, runner, sid = _signing(tmp_path)
    assert _cancel(runner, "r2")["code"] == "work_agent_cancel_not_signing"
    record = machine_agents.Record(Path(host.field_root) / "machine-agents.json")
    [(key, row)] = record.read().items()
    record.put(key, {**row, "name": "someone-else"})                       # the id names another session now
    assert _cancel(runner)["code"] == "work_agent_cancel_not_signing"
    assert sid in tmux.sessions and not any(call[:2] == ["tmux", "kill-session"] for call in tmux.calls)


@pytest.mark.parametrize("raw", [{"request_id": "c1", "action": "cancel"},
                                 {"request_id": "c1", "action": "cancel", "run_request_id": "bad id; rm"}])
def test_a_cancel_names_a_valid_run(raw):
    with pytest.raises(machine_agents.DomainError) as caught:
        machine_agents.request_from(raw)
    assert caught.value.code == "work_agent_request_invalid"
    assert machine_agents.request_from({"request_id": "s1", "action": "stop", "run_request_id": "r1"}).run_request_id == ""


# The operator's Run at 08:14Z on 10 Dec 2026 was refused with work_agent_run_folder_taken: the 07:42Z Run's sign-in had
# lapsed and left the folder Run made for it. A Run that ends in its sign-in removes that folder when it holds only its
# own join file, and the same name runs again.
def _folder(alias="ana@mint"):
    return Path.home() / ".kdcube" / "pb" / "workspaces" / alias


def test_a_lapsed_sign_in_removes_its_own_folder_and_the_name_runs_again(tmp_path, _home_and_stub_tmux):
    host, _channel, program = _host(tmp_path, runtime="claude-code")
    tmux = FakeTmux()
    now = [1000.0]
    runner = _runner_with(host, tmux, program, wall=lambda: now[0])
    _run(runner, "claude-code", "ana@mint", sign_in=True)
    [(sid, session)] = tmux.sessions.items()
    session["options"] = {machine_agents.SIGNING_OPTION: "1"}
    assert sorted(p.name for p in _folder().iterdir()) == [machine_agents.JOIN_FILE]
    now[0] += machine_agents.SIGN_IN_SECONDS + 1
    assert runner.lapse_sign_ins() == 1 and not _folder().exists()
    again = runner.handle({"request_id": "r2", "action": "run", "alias": "ana@mint", "kind": "claude-code",
                           "account": EMAIL, "join_id": JOIN, "sign_in": True})
    assert again == {"request_id": "r2", "state": "running"}


def test_a_cancelled_sign_in_removes_its_own_folder(tmp_path, _home_and_stub_tmux):
    _host_, _tmux, runner, _sid = _signing(tmp_path)
    assert _cancel(runner)["state"] == "stopped" and not _folder().exists()


def test_a_folder_with_anything_else_in_it_is_kept(tmp_path, _home_and_stub_tmux):
    _host_, _tmux, runner, _sid = _signing(tmp_path)
    (_folder() / "notes.md").write_text("mine", encoding="utf-8")
    assert _cancel(runner)["state"] == "stopped"
    assert sorted(p.name for p in _folder().iterdir()) == [machine_agents.JOIN_FILE, "notes.md"]


def test_only_a_direct_child_of_the_agent_folder_is_ever_removed(tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / machine_agents.JOIN_FILE).write_text("x", encoding="utf-8")
    machine_agents.AgentRunner._drop_unused_folder({"folder": str(outside)})
    assert (outside / machine_agents.JOIN_FILE).exists()
