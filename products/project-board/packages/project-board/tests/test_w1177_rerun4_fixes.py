"""W1177: the client fixes from the end-to-end rerun 4 on dev-main (7 Dec 2026).

(1) The terminal paused its screen whenever tmux's front program wasn't "claude": after Run that is the wrapper shell,
after Resume Claude Code shows as its version (2.1.337). (2) Resume named its tmux session after a recorded name, not
the agent's alias as Run does. (3) Resume sent the start's first prompt (Run's join task) again. (4) Retire left the
agent in relay.json.
"""

from __future__ import annotations

import json

import pytest

from project_board.client import host_config, machine_agents
from project_board.client.resume_command import build_session_resume_command
from relay_helpers import make_host
from test_w1183_machine_terminal import World, push, run, settle


# --- (1) the screen pauses only for a program that isn't the agent ------------------------------------------------

@pytest.mark.parametrize("front", ["zsh", "2.1.337"])
def test_the_screen_flows_when_the_agent_runs_under_the_wrapper_shell_or_as_its_version(tmp_path, front):
    world = World(tmp_path)
    world.tmux.runs = lambda session_id, program: program == "claude"   # the agent is in the pane's process tree

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183"))
        await settle()
        world.tmux.command = front
        world.tmux.screen = "the agent at work"
        await settle()
        assert not [p for p in world.published if p["state"] == "paused"]
        assert world.frames()[-1]["text"] == "the agent at work"
        await world.host.aclose()

    run(go())


def test_another_program_in_front_still_pauses_the_screen(tmp_path):
    world = World(tmp_path)
    world.tmux.runs = lambda session_id, program: world.tmux.command == program   # in the tree only while in front

    async def go():
        world.send(push("open", 1, worker_name="claude-w1183"))
        await settle()
        world.tmux.command = "sudo"
        await settle()
        paused = [p for p in world.published if p["state"] == "paused"]
        assert len(paused) == 1 and "text" not in paused[0]
        await world.host.aclose()

    run(go())


# --- (2) Resume's tmux session is named after the agent's alias ---------------------------------------------------

def test_resumes_session_is_named_after_the_alias_as_runs():
    assert machine_agents._session_name("old-tmux-name", "claude-e2e2@e-home", "claude-code-1") == "claude-e2e2@e-home"


def test_a_recorded_name_only_when_the_alias_cannot_be_a_session_name():
    assert machine_agents._session_name("old-tmux-name", "ana.claude", "claude-code-1") == "old-tmux-name"


# --- (3) Resume never sends the first prompt again -----------------------------------------------------------------

def _resume(argv, runtime="claude-code"):
    return build_session_resume_command(
        runtime_kind=runtime, runtime_session_id="0f0c1a2b-3c4d-4e5f-8a9b-0c1d2e3f4a5b", working_directory="/w",
        launch={"argv": argv, "cwd": "/w"}, kdcube_profile="",
        profile={"config_dir": "/home/ana/.claude-accounts/ana@example.com", "executable": "/home/ana/.local/bin/claude"}
        if runtime == "claude-code" else None)


def test_the_words_after_double_dash_are_not_resumed():
    built = _resume(["claude", "--add-dir", "/w", "--dangerously-skip-permissions",
                     "--disallowedTools", "AskUserQuestion", "--", machine_agents.RUN_PROMPT])
    assert machine_agents.RUN_PROMPT not in built["argv"] and "--" not in built["argv"]
    assert "--dangerously-skip-permissions" in built["argv"] and "--resume" in built["argv"]


def test_a_launch_recorded_before_the_double_dash_drops_runs_prompt_too():
    built = _resume(["claude", "--dangerously-skip-permissions", "--disallowedTools", "AskUserQuestion",
                     machine_agents.RUN_PROMPT])
    assert machine_agents.RUN_PROMPT not in built["argv"]
    assert "AskUserQuestion" in built["argv"]


def test_codex_drops_runs_prompt_from_its_resume():
    built = _resume(["codex", "-C", ".", "--sandbox", "danger-full-access", "--search", machine_agents.RUN_PROMPT],
                    runtime="codex")
    assert machine_agents.RUN_PROMPT not in built["argv"]


# --- (4) Retire takes the agent out of relay.json -------------------------------------------------------------------

def test_a_retired_agent_leaves_relay_json(tmp_path):
    host, identity, channel = make_host(tmp_path)
    host_config.set_worker_channel_state(host.path, identity=identity, state="disabled")
    assert host_config.remove_worker_channel(host.path, identity=identity) is True
    rows = json.loads(host.path.read_text(encoding="utf-8")).get("workers") or []
    assert not [r for r in rows if r.get("worker_name") == channel.worker_name]


def test_an_active_agent_is_never_removed(tmp_path):
    host, identity, channel = make_host(tmp_path)
    assert host_config.remove_worker_channel(host.path, identity=identity) is False
    rows = json.loads(host.path.read_text(encoding="utf-8")).get("workers") or []
    assert [r for r in rows if r.get("worker_name") == channel.worker_name]
