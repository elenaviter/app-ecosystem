"""W1086: transcription is a machine's capability, on by default, with no role.

The operator, 2 Dec: "transcription capability is on by default and can be off". ``pb host configure --transcribe
on|off`` writes ``transcription.enabled`` in the host config; with no setting the machine transcribes
(``TRANSCRIBE_DEFAULT``). The relay reads the switch when it matters (connect, notice, capability publish).
"""

from __future__ import annotations

import json
from pathlib import Path

from project_board.client import host_config
from project_board.client.cli import build_parser


def _config(tmp_path: Path) -> Path:
    host = host_config.initialize_host_config(
        target_id="target", endpoint="https://runtime.example/mcp", tenant="tenant", platform_project="project",
        host_id="host-one", allowed_roots=[str(tmp_path)], source_repositories={},
        config_path=tmp_path / "relay.json", state_root=tmp_path / "state",
    )
    return host.path


def test_the_default_is_on_and_the_switch_turns_it_off_and_on(tmp_path):
    assert host_config.TRANSCRIBE_DEFAULT is True
    path = _config(tmp_path)
    assert host_config.HostRelayConfig.load(path).transcribe is True
    off = host_config.update_host_config(path, transcribe=False)
    assert off.transcribe is False
    assert json.loads(path.read_text())["transcription"] == {"enabled": False}
    assert host_config.update_host_config(path, transcribe=True).transcribe is True
    unchanged = host_config.update_host_config(path, host_label="spark-2")  # another setting leaves it as it is
    assert unchanged.transcribe is True


def test_the_command_takes_on_or_off():
    parser = build_parser()
    assert parser.parse_args(["host", "configure", "--transcribe", "off"]).transcribe == "off"
    assert parser.parse_args(["host", "configure", "--transcribe", "on"]).transcribe == "on"
    assert parser.parse_args(["host", "configure"]).transcribe is None


def test_the_relay_rereads_the_switch_when_the_host_config_changes(tmp_path):
    import os

    from project_board.client import relay as relay_module

    path = _config(tmp_path)
    supervisor = relay_module.ProblemBoardRelaySupervisor.__new__(relay_module.ProblemBoardRelaySupervisor)
    supervisor.config_path = path
    supervisor._transcribe_setting = None
    assert supervisor._transcribe_enabled() is True  # the default
    host_config.update_host_config(path, transcribe=False)
    os.utime(path, (os.path.getatime(path), os.path.getmtime(path) + 1))  # a distinct mtime, as a later write has
    assert supervisor._transcribe_enabled() is False
    path.write_text("not json")  # an unreadable config keeps the last value
    assert supervisor._transcribe_enabled() is False
