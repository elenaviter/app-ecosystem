"""W1174: a person's machine joins the board with its own Card, terminal first or from the board's line, and says what
it serves."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import stat
from types import SimpleNamespace

import pytest

from project_board.client import cli, connect, join, machine
from project_board.contract.errors import DomainError

ENDPOINT = "https://board.example.test/api/integrations/bundles/t1/p1/problem-board@1-0/public/mcp/problem_board"
BASE = "https://board.example.test/api/integrations/bundles/t1/p1/problem-board@1-0/public"
JOIN = "Abcdefghijklmnopqrstuvwxyz012345"


def run(coro):
    return asyncio.run(coro)


class Board:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, url, body):
        self.calls.append((url, dict(body)))
        return self.answers[url.rsplit("/", 1)[-1]]


# --- the join kind ------------------------------------------------------------------------------------------------

def test_a_machine_line_names_no_project_and_other_kinds_still_need_one():
    info = join.join_info({"ok": True, "state": "open", "kind": "machine", "project_ref": ""})
    assert (info.kind, info.project_ref) == ("machine", "")
    with pytest.raises(DomainError) as refused:
        join.join_info({"ok": True, "state": "open", "kind": "worker", "project_ref": ""})
    assert refused.value.code == "work_join_info_invalid"


def test_a_machine_join_runs_the_machine_card_flow_and_completes_with_the_join_id():
    seen, completed = {}, []

    async def authorize(config_path, **kw):
        seen.update(config=config_path, **kw)
        kw["device_presenter"](SimpleNamespace(user_code="ABCD", verification_uri="https://hub.example.test/device",
                                               expires_in=600))
        return {"profile": "problem-board-machine-x"}

    async def report(payload):
        seen["report"] = dict(payload)
        return {"state": "prompted"}

    async def complete(payload):
        completed.append(dict(payload))

    result = run(join.authorize_with_join("/cfg/relay.json", join_id=JOIN, machine_label="Mint Box", report=report,
                                          complete=complete, authorize=authorize, kind="machine", os_user="ana"))
    assert "project_ref" not in seen and "profile_name" not in seen and seen["device"] is True
    assert seen["report"]["machine_label"] == "Mint Box" and seen["report"]["user_code"] == "ABCD"
    assert completed == [{"join_id": JOIN}]
    assert result["joined"] is True and result["kind"] == "machine"


# --- pb connect -----------------------------------------------------------------------------------------------------

class FakeMachine:
    def __init__(self, *, targets=(), projects=(), holds_card=False, removed=False):
        self.ran, self.registered, self.authorized, self.replaced = [], [], [], []
        self._targets, self._projects = list(targets), list(projects)
        # holds_card: the machine Card is already in this machine's keyring; removed: the board removed the machine,
        # so only a new Card registers it again.
        self.holds_card, self.removed, self._new_card = holds_card, removed, False

    def pb(self, *args):
        self.ran.append(args)
        if args[0] == "setup":
            return {"config": "/cfg/new/relay.json"}
        if args[:2] == ("relay-service", "status"):
            return {"installed": True, "running": True}
        return {}

    async def register(self, config, join_id):
        self.registered.append((config, join_id))
        if self.removed and not self._new_card:
            raise DomainError("work_machine_removed", "This machine was removed from the board. Add it again from "
                              "the board.", status=409)
        return {"machine": {"host_id": "mint-box", "label": "Mint Box"}, "projects": self._projects}

    async def authorize_machine(self, config, *, announce=None, replace_card=False):
        self.authorized.append(config)
        self.replaced.append(replace_card)
        if self.holds_card and not replace_card:
            return {"action": "already_authorized", "profile": "problem-board-machine-x"}
        if announce is not None:
            announce()
        self.holds_card = self._new_card = True
        return {"action": "authorized", "profile": "problem-board-machine-x"}

    async def authorize(self, config, **kw):
        self.join_authorized = (config, kw)
        await kw["report"]({"join_id": kw["join_id"], "machine_label": kw["machine_label"], "os_user": "ana",
                            "user_code": "ABCD", "verification_uri": "https://hub.example.test/device",
                            "expires_at": "2026-12-06T18:00:00Z"})
        await kw["complete"]({"join_id": kw["join_id"]})
        return {"joined": True}

    def machine(self, workspaces):
        return connect.Machine(pb=self.pb, targets=lambda: self._targets, channel_profile=lambda _c: "",
                               authorize=self.authorize, complete=None, session=lambda: None,
                               hostname=lambda: "Mint Box", workspaces=str(workspaces),
                               register=self.register, authorize_machine=self.authorize_machine,
                               which=lambda name: f"/usr/bin/{name}")   # W1177: tmux is there; its own tests vary it


def test_connect_with_only_the_board_address_joins_this_machine_terminal_first(tmp_path):
    fake = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}])
    out = []
    code = connect.connect_command(ENDPOINT, "", machine=fake.machine(tmp_path),
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))
    assert code == 0
    assert fake.authorized == ["/cfg/old/relay.json"]
    assert fake.registered == [("/cfg/old/relay.json", "")]
    text = "".join(out)
    assert "open the link below and enter the code" in text and "choose its projects in the Resources pool" in text


def test_terminal_first_on_a_new_machine_sets_it_up_and_names_what_it_serves(tmp_path):
    fake = FakeMachine(projects=["work:project:a", "work:project:b"])
    out = []
    code = connect.connect_command(ENDPOINT, "", machine=fake.machine(tmp_path / "ws"),
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))
    assert code == 0 and fake.ran[0][0] == "setup"
    assert stat.S_IMODE(os.stat(tmp_path / "ws").st_mode) == 0o700
    assert "serves 2 projects" in "".join(out)


def test_terminal_first_refuses_a_malformed_board_address_before_anything_runs(tmp_path):
    fake = FakeMachine()
    out = []
    code = connect.connect_command("board.example.test", "", machine=fake.machine(tmp_path),
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))
    assert code == 1 and fake.ran == [] and fake.authorized == []
    assert "Copy the whole line" in "".join(out)


def test_a_machine_line_from_the_board_is_approved_there_and_registers_with_the_join_id(tmp_path, caplog):
    fake = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}])
    board = Board({"project_join_info": {"ok": True, "state": "open", "kind": "machine", "project_ref": ""},
                   "project_join_report": {"ok": True, "state": "prompted"}})
    out = []
    caplog.set_level(logging.INFO)
    code = connect.connect_command(ENDPOINT, JOIN, machine=fake.machine(tmp_path), post=board,
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))
    assert code == 0
    assert fake.registered == [("/cfg/old/relay.json", JOIN)]
    assert fake.join_authorized[1]["kind"] == "machine"
    assert [url.rsplit("/", 1)[-1] for url, _ in board.calls] == ["project_join_info", "project_join_report"]
    assert JOIN not in "".join(out) and JOIN not in caplog.text


@pytest.mark.parametrize("join_id", ["", JOIN], ids=["address", "machine-line"])
def test_foreground_machine_join_enrolls_without_contacting_service_manager(tmp_path, monkeypatch, join_id):
    config = str(tmp_path / "space in path" / "relay.json")
    fake = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": config}])
    board = Board({"project_join_info": {"ok": True, "state": "open", "kind": "machine", "project_ref": ""},
                   "project_join_report": {"ok": True, "state": "prompted"}})
    monkeypatch.setattr(connect, "_pb_command", lambda: ["/opt/pb field/bin/pb"])
    out = []

    code = connect.connect_command(ENDPOINT, join_id, no_service=True, machine=fake.machine(tmp_path), post=board,
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))

    assert code == 0
    assert fake.ran == []
    assert fake.registered == [(config, join_id)]
    if join_id:
        assert fake.join_authorized[1]["kind"] == "machine"
    else:
        assert fake.authorized == [config]
    assert out[-1] == f"Start the relay in the foreground: '/opt/pb field/bin/pb' relay --config '{config}'\n"
    assert JOIN not in "".join(out)


@pytest.mark.parametrize("kind", ["worker", "resident"])
def test_foreground_option_refuses_non_machine_lines_before_setup(tmp_path, kind):
    fake = FakeMachine()
    board = Board({"project_join_info": {"ok": True, "state": "open", "kind": kind, "project_ref": "work:project:one"}})
    out = []

    code = connect.connect_command(ENDPOINT, JOIN, no_service=True, machine=fake.machine(tmp_path), post=board,
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))

    assert code == 1
    assert fake.ran == fake.authorized == fake.registered == []
    assert "Add a machine line" in "".join(out)


# --- the machine Card's calls ------------------------------------------------------------------------------------

@pytest.fixture
def host(tmp_path, monkeypatch):
    config = SimpleNamespace(host_id="mint-box", host_label="Mint Box", endpoint=ENDPOINT, bundle_id="problem-board@1-0",
                             target_id="board", relay_id="r1", profile_scope="s")
    monkeypatch.setattr("project_board.client.host_config.HostRelayConfig.load", staticmethod(lambda _p: config))
    path = tmp_path / "relay.json"
    path.write_text("{}")
    return path


class Coordinate:
    def __init__(self, answers=None, error=None):
        self.calls, self.answers, self.error = [], answers or {}, error

    async def __call__(self, config, profile, action, object_ref, payload):
        self.calls.append((profile, action, object_ref, dict(payload)))
        if self.error:
            raise self.error
        return {"result": self.answers.get(action, {})}


def test_a_call_without_the_machine_card_is_refused_with_its_code(host, caplog):
    caplog.set_level(logging.INFO)
    with pytest.raises(DomainError) as refused:
        run(machine.attachments(host, coordinate=Coordinate()))
    assert refused.value.code == "work_machine_not_connected"
    assert "code=work_machine_not_connected" in caplog.text


def test_register_names_this_machine_on_work_machine_self_and_keeps_the_record_owner_only(host):
    machine.write_record(host, profile="problem-board-machine-x", host_id="mint-box")
    coordinate = Coordinate({"machine.register": {"machine": {"host_id": "mint-box", "registered_at": "t1"},
                                                  "projects": []}})
    answer = run(machine.register(host, join_id=JOIN, coordinate=coordinate))
    assert coordinate.calls == [("problem-board-machine-x", "machine.register", "work:machine:self",
                                 {"host_id": "mint-box", "host_label": "Mint Box", "join_id": JOIN})]
    assert answer["machine"]["host_id"] == "mint-box"
    record = json.loads(machine.record_path(host).read_text())
    assert record["registered_at"] == "t1" and record["profile"] == "problem-board-machine-x"
    assert stat.S_IMODE(os.stat(machine.record_path(host)).st_mode) == 0o600


def test_the_boards_refusal_comes_back_with_its_code_and_is_logged(host, caplog):
    machine.write_record(host, profile="problem-board-machine-x", host_id="mint-box")
    caplog.set_level(logging.INFO)
    error = DomainError("work_machine_host_taken", "Another machine already has this name.", status=409)
    with pytest.raises(DomainError) as refused:
        run(machine.register(host, coordinate=Coordinate(error=error)))
    assert refused.value.code == "work_machine_host_taken"
    assert "code=work_machine_host_taken" in caplog.text


def test_an_attach_request_returns_the_board_link_the_owner_opens(host):
    machine.write_record(host, profile="problem-board-machine-x", host_id="mint-box")
    coordinate = Coordinate({"machine.attach.request": {"request": {"project_ref": "work:project:a"},
                                                        "confirm_path": "/confirm/machine-attach?r=1"}})
    answer = run(machine.attach_request(host, "work:project:a", coordinate=coordinate))
    assert answer["confirm_link"] == "https://board.example.test/confirm/machine-attach?r=1"
    assert coordinate.calls[0][1:] == ("machine.attach.request", "work:machine:self", {"project_ref": "work:project:a"})
    with pytest.raises(DomainError) as refused:
        run(machine.attach_request(host, "project-a", coordinate=coordinate))
    assert refused.value.code == "work_machine_project_invalid"


def test_pb_machines_says_what_this_machine_serves(host):
    machine.write_record(host, profile="problem-board-machine-x", host_id="mint-box")
    out = []
    stream = SimpleNamespace(write=out.append, flush=lambda: None)
    coordinate = Coordinate({"machine.attachments.list": {"host_id": "mint-box", "projects": [
        {"project_ref": "work:project:a", "attached_at": "t"}]}})
    assert machine.machines_command(str(host), out=stream, coordinate=coordinate) == 0
    assert "Mint Box serves 1 project:" in "".join(out) and "work:project:a" in "".join(out)
    out.clear()
    assert machine.machines_command(str(host), out=stream, coordinate=Coordinate({"machine.attachments.list": {}})) == 0
    assert "serves no project yet" in "".join(out)


def test_config_for_picks_the_only_board_and_asks_when_there_are_several():
    one = [{"readable": True, "config": "/a.json"}]
    assert machine.config_for(targets=lambda: one) == "/a.json"
    with pytest.raises(DomainError) as refused:
        machine.config_for(targets=lambda: one + [{"readable": True, "config": "/b.json"}])
    assert refused.value.code == "work_machine_config_ambiguous"
    with pytest.raises(DomainError) as refused:
        machine.config_for(targets=lambda: [])
    assert refused.value.code == "work_machine_not_connected"


def test_the_machine_card_names_the_machine_for_the_approval_page():
    config = SimpleNamespace(host_id="mint-box", host_label="Mint Box", bundle_id="problem-board@1-0",
                             target_id="board", relay_id="r1")
    metadata = machine.machine_client_metadata(config)
    assert metadata["kdcube_machine_label"] == "Mint Box"
    assert metadata["kdcube_authorization_profile"] == "machine"
    assert "kdcube_project_ref" not in metadata
    assert machine.MACHINE_SCOPE == "work:profile:machine"
    assert machine.machine_profile_name("mint-box", "s") == machine.machine_profile_name("mint-box", "s")


def test_the_cli_has_the_machine_commands():
    parser = cli.build_parser()
    args = parser.parse_args(["machine", "projects", "--attach", "work:project:a"])
    assert (args.command, args.machine_command, args.attach) == ("machine", "projects", "work:project:a")
    assert parser.parse_args(["machines"]).command == "machines"
    assert parser.parse_args(["connect", ENDPOINT]).join_id == ""
    assert not parser.parse_args(["connect", ENDPOINT]).no_service
    assert parser.parse_args(["connect", "--no-service", ENDPOINT]).no_service


def test_the_confirm_link_prefers_the_boards_own_url_and_joins_a_query_to_the_origin():
    assert machine.confirm_link({"confirm_path": "?machine_request=tok"}, ENDPOINT) == \
        "https://board.example.test/?machine_request=tok"
    assert machine.confirm_link({"confirm_url": "https://board.example.test/b/?machine_request=tok",
                                 "confirm_path": "?machine_request=tok"}, ENDPOINT) == \
        "https://board.example.test/b/?machine_request=tok"
    assert machine.confirm_link({"confirm_url": "http://evil.example.test/x"}, ENDPOINT) == ""
    assert machine.confirm_link({"confirm_url": "https://other.example.test/b/?machine_request=tok"}, ENDPOINT) == ""
    assert machine.confirm_link({"confirm_url": "https://board.example.test:8443/b/"}, ENDPOINT) == ""
    assert machine.confirm_link({}, ENDPOINT) == ""


# --- presence ------------------------------------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_presence_reads_the_attachments_about_once_a_minute_and_only_with_a_machine_card(host, caplog):
    clock, calls = Clock(), []

    async def call(config, channel, action, object_ref, payload):
        calls.append((channel.profile, action, object_ref))
        return {"result": {"host_id": "mint-box", "projects": [{"project_ref": "work:project:a"}]}}

    presence = machine.Presence(clock=clock)

    async def ticks():
        assert presence.tick(None, host, call) is None, "no machine Card yet: nothing is read"
        machine.write_record(host, profile="problem-board-machine-x", host_id="mint-box")
        task = presence.tick(None, host, call)
        await task
        assert presence.tick(None, host, call) is None, "not due again yet"
        clock.now += machine.PRESENCE_SECONDS
        await presence.tick(None, host, call)

    run(ticks())
    assert calls == [("problem-board-machine-x", "machine.attachments.list", "work:machine:self")] * 2
    assert presence.projects == ["work:project:a"]


def test_a_failing_presence_read_is_logged_once_and_its_recovery_too(host, caplog):
    machine.write_record(host, profile="problem-board-machine-x", host_id="mint-box")
    clock, answers = Clock(), [DomainError("work_machine_not_registered", "no"), DomainError("work_machine_not_registered", "no"),
                               {"result": {"projects": []}}]

    async def call(*_args):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    presence = machine.Presence(clock=clock)
    caplog.set_level(logging.INFO)

    async def ticks():
        for _ in range(3):
            await presence.tick(None, host, call)
            clock.now += machine.PRESENCE_SECONDS

    run(ticks())
    assert caplog.text.count("code=work_machine_not_registered step=presence") == 1
    assert "outcome=recovered" in caplog.text


# W1174 walk (6 Dec 2026): a Linux machine with no systemd user manager gets a sentence that says what to do.
def _fake_run(stderr: str = "", missing: bool = False):
    import subprocess as _subprocess

    def run(command, check=True, capture_output=True, text=True):
        if missing:
            raise FileNotFoundError(command[0])
        if check:
            raise _subprocess.CalledProcessError(1, command, output="", stderr=stderr)
        return _subprocess.CompletedProcess(command, 1, "", stderr)

    return run


def test_no_systemctl_at_all_says_wsl_and_container(monkeypatch):
    from project_board.client import relay_service
    from project_board.contract.errors import DomainError

    monkeypatch.setattr(relay_service.subprocess, "run", _fake_run(missing=True))
    with pytest.raises(DomainError) as failure:
        relay_service._run(["systemctl", "--user", "daemon-reload"])
    assert failure.value.code == "work_relay_service_manager_missing"
    assert "/etc/wsl.conf" in str(failure.value) and "container" in str(failure.value)


def test_systemd_not_booted_says_wsl_and_container(monkeypatch):
    from project_board.client import relay_service
    from project_board.contract.errors import DomainError

    stderr = "System has not been booted with systemd as init system (PID 1). Can't operate."
    monkeypatch.setattr(relay_service.subprocess, "run", _fake_run(stderr))
    with pytest.raises(DomainError) as failure:
        relay_service._run(["systemctl", "--user", "daemon-reload"])
    assert failure.value.code == "work_relay_service_manager_missing"
    assert str(failure.value) == relay_service.NO_SYSTEMD


def test_no_user_manager_says_enable_linger_with_the_user(monkeypatch):
    from project_board.client import relay_service
    from project_board.contract.errors import DomainError

    monkeypatch.setattr(relay_service, "_user_name", lambda: "pb-user")
    for stderr in ("Failed to connect to bus: No medium found",
                   "Failed to connect to user scope bus via local transport: $DBUS_SESSION_BUS_ADDRESS and "
                   "$XDG_RUNTIME_DIR not defined"):
        monkeypatch.setattr(relay_service.subprocess, "run", _fake_run(stderr))
        with pytest.raises(DomainError) as failure:
            relay_service._run(["systemctl", "--user", "enable", "--now", "x.service"])
        assert failure.value.code == "work_relay_service_user_manager_not_running"
        assert "sudo loginctl enable-linger pb-user" in str(failure.value)


def test_other_systemctl_failures_and_check_false_are_unchanged(monkeypatch):
    from project_board.client import relay_service
    from project_board.contract.errors import DomainError

    monkeypatch.setattr(relay_service.subprocess, "run", _fake_run("Unit x.service not found."))
    with pytest.raises(DomainError) as failure:
        relay_service._run(["systemctl", "--user", "start", "x.service"])
    assert failure.value.code == "work_relay_service_command_failed"
    monkeypatch.setattr(relay_service.subprocess, "run", _fake_run("Failed to connect to bus: No medium found"))
    assert relay_service._run(["systemctl", "--user", "is-active", "x"], check=False).returncode == 1


# W1174 walk: no usable password store stops pb connect before any approval link is promised or anything is installed.
def _connect_with_store(tmp_path, store, system="Linux", join=""):
    import dataclasses

    fake = FakeMachine()
    machine = dataclasses.replace(fake.machine(tmp_path), password_store=lambda: store, system=lambda: system)
    out = []
    code = connect.connect_command(ENDPOINT, join, machine=machine,
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))
    return code, "".join(out), fake


def test_a_locked_password_store_says_unlock_before_the_approval_link(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    code, text, fake = _connect_with_store(tmp_path, (False, "the Secret Service does not answer in time (a locked store)"))
    assert code == 1 and fake.ran == [] and fake.authorized == []
    assert "Approve" not in text and text.strip() == connect.STORE_LOCKED
    assert "work_connect_password_store_locked" in caplog.text


def test_no_password_store_says_install_one_and_shows_no_codes(tmp_path):
    code, text, fake = _connect_with_store(tmp_path, (False, "no usable password store (keyring.backends.fail.Keyring)"))
    assert code == 1 and fake.ran == [] and text.strip() == connect.STORE_MISSING
    assert "keyring.backends" not in text and "code=" not in text


def test_the_line_from_the_board_is_checked_the_same_way(tmp_path):
    code, text, fake = _connect_with_store(tmp_path, (False, "no default store"), join=JOIN)
    assert code == 1 and fake.ran == [] and text.strip() == connect.STORE_LOCKED


def test_a_locked_mac_keychain_and_a_usable_store(tmp_path):
    code, text, _ = _connect_with_store(tmp_path, (False, "locked"), system="Darwin")
    assert code == 1 and text.strip() == connect.STORE_MAC
    code, text, fake = _connect_with_store(tmp_path, (True, ""))
    assert code == 0 and fake.authorized


# W1174 walk: Connection Hub shows the machine by its own name, not an id with a product suffix.
def test_the_card_name_is_the_machine_name():
    from project_board.client import machine as machine_card

    assert machine_card.machine_client_name(SimpleNamespace(host_label="Ana's laptop", host_id="anas-laptop")) == \
        "Ana's laptop"
    assert machine_card.machine_client_name(SimpleNamespace(host_label="", host_id="box-1")) == "box-1"


def test_the_friendly_name_where_the_system_keeps_one():
    info = 'PRETTY_HOSTNAME="Lab box  two"\nICON_NAME=computer\n'
    assert connect.friendly_hostname(system=lambda: "Linux", read=lambda _p: info) == "Lab box two"
    assert connect.friendly_hostname(system=lambda: "Darwin", run=lambda _c: "Studio Mac\n") == "Studio Mac"
    plain = connect.friendly_hostname(system=lambda: "Linux", read=lambda _p: "")
    assert plain and not plain.endswith(".local")


# W1174 walk: the board's governed answer carries the operation's answer under "object"; the earlier tests fed it bare.
def _envelope(action, body):
    return {"ok": True, "operation": action, "object": body}


def test_pb_machines_and_register_read_the_boards_real_envelope(host):
    machine.write_record(host, profile="problem-board-machine-x", host_id="mint-box")
    out = []
    stream = SimpleNamespace(write=out.append, flush=lambda: None)
    listed = _envelope("machine.attachments.list", {"host_id": "mint-box", "projects": [
        {"project_ref": "work:project:a", "attached_at": "t"}]})
    assert machine.machines_command(str(host), out=stream,
                                    coordinate=Coordinate({"machine.attachments.list": listed})) == 0
    assert "Mint Box serves 1 project:" in "".join(out)
    registered = _envelope("machine.register", {"machine": {"host_id": "mint-box", "registered_at": "t2"},
                                                "projects": [{"project_ref": "work:project:a"}]})
    answer = run(machine.register(host, coordinate=Coordinate({"machine.register": registered})))
    assert answer["projects"] == [{"project_ref": "work:project:a"}]
    assert json.loads(machine.record_path(host).read_text())["registered_at"] == "t2"


def test_presence_reads_the_boards_real_envelope(host):
    machine.write_record(host, profile="problem-board-machine-x", host_id="mint-box")

    async def call(*_args):
        return _envelope("machine.attachments.list", {"host_id": "mint-box",
                                                      "projects": [{"project_ref": "work:project:a"}]})

    presence = machine.Presence(clock=Clock())

    async def tick():
        await presence.tick(None, host, call)

    run(tick())
    assert presence.projects == ["work:project:a"]


# W1174 walk (dev-main, source 13759b2a): a lapsed approval is said as what to do, and log lines stay off the terminal.
class _ExpiringMachine(FakeMachine):
    async def authorize_machine(self, config, *, announce=None, replace_card=False):
        if announce is not None:
            announce()
        # What the Hub's device poll logs while it waits, then the lapse the person sees.
        logging.getLogger("connection_hub.caller.authorization").warning(
            "Connection Hub OAuth request status=400 outcome=oauth_token_request_failed")
        logging.getLogger("project_board.machine").warning(
            "Problem Board machine outcome=failed code=oauth_device_expired step=card")
        raise DomainError("oauth_device_expired", "The device authorization request expired before approval.")


def test_a_lapsed_approval_says_run_the_line_again_and_the_log_lines_go_to_a_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("KDCUBE_CLIENT_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake = _ExpiringMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}])
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    code = connect.connect_command(ENDPOINT, "", machine=fake.machine(tmp_path / "ws"))
    terminal = capsys.readouterr().err
    assert code == 1
    assert connect.DEVICE_STEP["oauth_device_expired"] in terminal
    assert "oauth_device_expired" not in terminal and "Problem Board machine" not in terminal
    assert "Connection Hub OAuth request" not in terminal
    log = tmp_path / "runtime" / "problem-board" / "logs" / connect.CONNECT_LOG
    text = log.read_text()
    assert "code=oauth_device_expired" in text and "outcome=oauth_token_request_failed" in text
    assert stat.S_IMODE(os.stat(log).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(log.parent).st_mode) == 0o700
    assert root.handlers == handlers and root.level == level, "the run leaves logging as it found it"


def test_a_caller_with_its_own_stream_keeps_its_logging_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv("KDCUBE_CLIENT_RUNTIME_HOME", str(tmp_path / "runtime"))
    fake = _ExpiringMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}])
    out = []
    code = connect.connect_command(ENDPOINT, "", machine=fake.machine(tmp_path / "ws"),
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))
    assert code == 1 and "".join(out).strip().splitlines()[-1] == connect.DEVICE_STEP["oauth_device_expired"]
    assert not (tmp_path / "runtime").exists()


def test_the_connect_log_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setenv("KDCUBE_CLIENT_RUNTIME_HOME", str(tmp_path / "runtime"))
    monkeypatch.setattr(connect, "CONNECT_LOG_BYTES", 300)
    for _ in range(4):
        connect.connect_command(ENDPOINT, "", machine=_ExpiringMachine(targets=[
            {"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}]).machine(tmp_path / "ws"))
    logs = sorted(p.name for p in (tmp_path / "runtime" / "problem-board" / "logs").iterdir())
    assert logs == ["connect.log", "connect.log.1"]


def test_an_existing_logs_folder_is_tightened_to_the_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("KDCUBE_CLIENT_RUNTIME_HOME", str(tmp_path / "runtime"))
    logs = tmp_path / "runtime" / "problem-board" / "logs"
    logs.mkdir(parents=True, mode=0o755)
    os.chmod(logs, 0o755)
    connect.connect_command(ENDPOINT, "", machine=_ExpiringMachine(targets=[
        {"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}]).machine(tmp_path / "ws"))
    assert stat.S_IMODE(os.stat(logs).st_mode) == 0o700


# W1174 walk on dev-main: the person reads the project's name, and the machine has one name on the approval and the board.
def test_pb_machines_names_the_projects_and_keeps_references_for_json(host):
    machine.write_record(host, profile="problem-board-machine-x", host_id="mint-box")
    listed = _envelope("machine.attachments.list", {"host_id": "mint-box", "projects": [
        {"project_ref": "work:project:project-2d3fead0", "title": "test", "attached_at": "t"},
        {"project_ref": "work:project:untitled"}]})
    out = []
    stream = SimpleNamespace(write=out.append, flush=lambda: None)
    assert machine.machines_command(str(host), out=stream,
                                    coordinate=Coordinate({"machine.attachments.list": listed})) == 0
    text = "".join(out)
    assert "  test\n" in text and "work:project:project-2d3fead0" not in text
    assert "work:project:untitled" in text, "no name from the board: the reference, never an empty line"
    out.clear()
    assert machine.machines_command(str(host), out=stream, as_json=True,
                                    coordinate=Coordinate({"machine.attachments.list": listed})) == 0
    answer = json.loads("".join(out))
    assert [p["project_ref"] for p in answer["projects"]] == ["work:project:project-2d3fead0", "work:project:untitled"]


def test_a_reused_relay_asks_for_approval_under_the_name_the_board_lists(tmp_path):
    fake = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json",
                                 "host_label": "Primary development Mac", "host_id": "dev-main"}])
    board = Board({"project_join_info": {"ok": True, "state": "open", "kind": "machine", "project_ref": ""},
                   "project_join_report": {"ok": True, "state": "prompted"}})
    code = connect.connect_command(ENDPOINT, JOIN, machine=fake.machine(tmp_path), post=board,
                                   out=SimpleNamespace(write=lambda _t: None, flush=lambda: None))
    assert code == 0
    assert fake.join_authorized[1]["machine_label"] == "Primary development Mac"


def test_a_new_relay_asks_for_approval_under_the_machine_name_it_sets_up_with(tmp_path):
    fake = FakeMachine()
    board = Board({"project_join_info": {"ok": True, "state": "open", "kind": "machine", "project_ref": ""},
                   "project_join_report": {"ok": True, "state": "prompted"}})
    code = connect.connect_command(ENDPOINT, JOIN, machine=fake.machine(tmp_path / "ws"), post=board,
                                   out=SimpleNamespace(write=lambda _t: None, flush=lambda: None))
    assert code == 0 and fake.ran[0][0] == "setup"
    setup = fake.ran[0]
    assert setup[setup.index("--host-label") + 1] == fake.join_authorized[1]["machine_label"] == "Mint Box"


# W1174 / KDCube W180: pb connect with the address a person opens the board with.
BOARD = "https://board.example.test"
DISCOVERED = BOARD + "/api/integrations/bundles/t/p/problem-board@1-0/public/mcp/problem_board"


class Site:
    """The platform's discovery route and the board's endpoint, as the client sees them."""

    def __init__(self, answer=None, *, status=200, challenge=True, raw=None):
        self.calls, self._answer, self._status, self._challenge, self._raw = [], answer, status, challenge, raw

    def __call__(self, method, url):
        self.calls.append((method, url))
        if method == "GET":
            body = self._raw if self._raw is not None else json.dumps(self._answer or {}).encode()
            return self._status, {}, body
        return (401, {"WWW-Authenticate": 'Bearer resource_metadata="x"'}, b"") if self._challenge else (200, {}, b"{}")


def _answer(**fields):
    return {"schema_version": 1, "tenant": "t", "project": "p", "application_id": "problem-board@1-0",
            "site_alias": "project-board", **fields}


@pytest.mark.parametrize("address, alias", [
    (BOARD, "project-board"), (BOARD + "/", "project-board"),
    (BOARD + "/sites/project-board/", "project-board"), (BOARD + "/sites/my-board/some-project?x=1", "my-board")])
def test_the_boards_own_address_finds_its_endpoint_on_the_same_origin(address, alias):
    site = Site(_answer(mcp_endpoint_path="/api/integrations/bundles/t/p/problem-board@1-0/public/mcp/problem_board"))
    assert connect.discover_endpoint(address, fetch=site) == DISCOVERED
    assert site.calls == [("GET", f"{BOARD}/sites/{alias}/.well-known/application"), ("POST", DISCOVERED)]


def test_the_earlier_answer_with_a_public_base_also_works():
    site = Site(_answer(public_base="/api/integrations/bundles/t/p/problem-board@1-0/public"))
    assert connect.discover_endpoint(BOARD, fetch=site) == DISCOVERED


@pytest.mark.parametrize("path, code", [
    ("//evil.example/api/integrations/bundles/t/p/problem-board@1-0/public/mcp/problem_board", "mismatch"),
    ("https://evil.example/api/integrations/bundles/t/p/problem-board@1-0/public/mcp/problem_board", "mismatch"),
    ("/api/integrations/bundles/t/p/problem-board@1-0/public/../../mcp/problem_board", "invalid"),
    ("/api/integrations/bundles/t/p/problem-board@1-0/public/%2e%2e/mcp/problem_board", "invalid"),
    ("/api//integrations/bundles/t/p/problem-board@1-0/public/mcp/problem_board", "invalid"),
    ("/api\\integrations", "invalid"),
    ("api/integrations/bundles/t/p/problem-board@1-0/public/mcp/problem_board", "invalid"),
    ("/somewhere/else", "invalid")])
def test_an_answer_that_points_anywhere_else_is_refused_before_any_call_to_it(path, code, caplog):
    caplog.set_level(logging.INFO)
    site = Site(_answer(mcp_endpoint_path=path))
    with pytest.raises(DomainError) as refused:
        connect.discover_endpoint(BOARD, fetch=site)
    assert refused.value.code == f"work_connect_board_address_{code}"
    assert str(refused.value) == connect.ADDRESS_NOT_FOUND
    assert [method for method, _url in site.calls] == ["GET"], "nothing is sent to where the answer points"


def test_a_board_address_on_a_platform_without_the_route_says_paste_the_line(caplog):
    caplog.set_level(logging.INFO)
    for site in (Site(status=404), Site(status=302), Site(raw=b"<html>sign in</html>")):
        with pytest.raises(DomainError) as refused:
            connect.discover_endpoint(BOARD + "/sites/project-board/", fetch=site)
        assert str(refused.value) == connect.ADDRESS_NOT_FOUND
    assert "code=work_connect_board_address_unsupported" in caplog.text


def test_an_endpoint_without_its_sign_in_challenge_is_not_trusted():
    site = Site(_answer(mcp_endpoint_path="/api/integrations/bundles/t/p/problem-board@1-0/public/mcp/problem_board"),
                challenge=False)
    with pytest.raises(DomainError) as refused:
        connect.discover_endpoint(BOARD, fetch=site)
    assert refused.value.code == "work_connect_board_address_invalid"


@pytest.mark.parametrize("address", ["http://board.example.test", "https://user@board.example.test",
                                     "board.example.test", "https://board.example.test/somewhere"])
def test_an_address_that_is_not_a_board_address_is_refused_before_any_request(address):
    site = Site(_answer())
    with pytest.raises(DomainError) as refused:
        connect.discover_endpoint(address, fetch=site)
    assert refused.value.code == "work_connect_endpoint_invalid" and site.calls == []


def test_pb_connect_with_the_boards_address_joins_this_machine(tmp_path):
    site = Site(_answer(mcp_endpoint_path="/api/integrations/bundles/t/p/problem-board@1-0/public/mcp/problem_board"))
    fake = FakeMachine(targets=[{"readable": True, "endpoint": DISCOVERED, "config": "/cfg/old/relay.json"}])
    machine_ = dataclasses.replace(fake.machine(tmp_path), fetch=site)
    code = connect.connect_command(BOARD, "", machine=machine_,
                                   out=SimpleNamespace(write=lambda _t: None, flush=lambda: None))
    assert code == 0 and fake.authorized == ["/cfg/old/relay.json"]


# W1174 walk on 1956: a removed machine comes back through pb connect, as the board's Remove dialog promises.
def test_a_removed_machine_withdraws_its_old_card_and_asks_for_a_new_approval(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    fake = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}],
                       holds_card=True, removed=True)
    out = []
    code = connect.connect_command(ENDPOINT, "", machine=fake.machine(tmp_path),
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))
    lines = [line for line in "".join(out).splitlines() if line]
    assert code == 0
    assert fake.replaced == [False, True], "the old Card is tried once, then replaced"
    assert fake.registered == [("/cfg/old/relay.json", ""), ("/cfg/old/relay.json", "")]
    assert lines[0] == "This machine was removed from the board, so it needs a new approval."
    assert lines[1].startswith("Approve this machine on your own device")
    assert lines[-1].startswith("Approved.")


def test_a_machine_that_keeps_its_card_is_never_promised_a_link(tmp_path):
    fake = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}],
                       holds_card=True)
    out = []
    code = connect.connect_command(ENDPOINT, "", machine=fake.machine(tmp_path),
                                   out=SimpleNamespace(write=out.append, flush=lambda: None))
    assert code == 0 and fake.replaced == [False]
    assert "open the link" not in "".join(out) and "Approved." in "".join(out)


def test_a_removed_refusal_with_a_new_card_is_not_retried(tmp_path):
    fake = FakeMachine(targets=[{"readable": True, "endpoint": ENDPOINT, "config": "/cfg/old/relay.json"}])

    async def refused(config, join_id):
        fake.registered.append((config, join_id))
        raise DomainError("work_machine_removed", "This machine was removed from the board.", status=409)

    machine_ = dataclasses.replace(fake.machine(tmp_path), register=refused)
    code = connect.connect_command(ENDPOINT, "", machine=machine_,
                                   out=SimpleNamespace(write=lambda _t: None, flush=lambda: None))
    assert code == 1 and fake.replaced == [False] and len(fake.registered) == 1


class _Services:
    """Connection Hub's caller services as the machine Card step uses them."""

    def __init__(self, *, held=True, disconnect_error=None):
        self.calls = []
        held_profile = SimpleNamespace(endpoint=ENDPOINT, access_id="aut-old")
        self.profiles = SimpleNamespace(get=lambda _name: held_profile if held else None)

        async def disconnect(name):
            self.calls.append(("disconnect", name))
            if disconnect_error:
                raise disconnect_error

        async def probe_profile(name):
            self.calls.append(("probe", name))

        async def authorize(**kw):
            self.calls.append(("authorize", kw["name"]))
            return SimpleNamespace(profile=SimpleNamespace(access_id="aut-new"))

        self.profile_service = SimpleNamespace(disconnect=disconnect, probe_profile=probe_profile)
        self.oauth_profile_sessions = SimpleNamespace(authorize=authorize)


@pytest.fixture
def card_step(monkeypatch):
    from connection_hub.caller import paths, services as hub_services
    from project_board.client import host_config

    config = SimpleNamespace(endpoint=ENDPOINT, host_id="mint-box", profile_scope="", connection_hub_state_root=None)
    monkeypatch.setattr(host_config.HostRelayConfig, "load", staticmethod(lambda _path: config))
    monkeypatch.setattr(paths.StatePaths, "default", staticmethod(lambda: None))
    monkeypatch.setattr(machine, "write_record", lambda *_a, **_k: None)
    monkeypatch.setattr(machine, "machine_client_name", lambda _c: "pb machine")
    monkeypatch.setattr(machine, "machine_client_metadata", lambda _c: {})

    def use(services):
        monkeypatch.setattr(hub_services, "build_caller_services", lambda **_k: services)
        return services
    return use


def test_replacing_a_removed_machines_card_withdraws_it_then_approves_a_new_one(card_step):
    hub, announced = card_step(_Services()), []
    answer = asyncio.run(machine.authorize_machine_profile("/cfg/relay.json", replace_card=True,
                                                           announce=lambda: announced.append(True)))
    assert [call[0] for call in hub.calls] == ["disconnect", "authorize"]
    assert answer["action"] == "authorized" and answer["access_id"] == "aut-new" and announced == [True]


def test_a_held_card_is_reused_without_announcing_a_link(card_step):
    hub, announced = card_step(_Services()), []
    answer = asyncio.run(machine.authorize_machine_profile("/cfg/relay.json", announce=lambda: announced.append(True)))
    assert [call[0] for call in hub.calls] == ["probe"] and answer["action"] == "already_authorized" and not announced


def test_a_card_that_cannot_be_withdrawn_says_run_the_line_again(card_step):
    hub = card_step(_Services(disconnect_error=OSError("hub down")))
    with pytest.raises(DomainError) as refused:
        asyncio.run(machine.authorize_machine_profile("/cfg/relay.json", replace_card=True))
    assert refused.value.code == "work_machine_card_replace_failed"
    assert "Run the same line again" in str(refused.value) and [c[0] for c in hub.calls] == ["disconnect"]
