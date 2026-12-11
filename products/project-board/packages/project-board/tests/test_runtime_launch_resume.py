"""The card's resume command is the agent's real start line (W304 finding 29).

Operator, 2026-09-28: the card showed `claude --resume <id>` with every approved
host root as --add-dir, the same for every agent, while the agents run
`claude --add-dir ~/.kdcube --dangerously-skip-permissions --disallowedTools
AskUserQuestion` from their workspace. `pb worker listen` now captures the
start line of the runtime process; the relay builds the resume command from
it, in tmux when the agent runs in tmux, and without a capture shows the
documented line marked "reconstructed", never the host-roots list.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from project_board.client import host_config
from project_board.client.resume_command import RECONSTRUCTED, build_session_resume_command
from project_board.client.runtime_launch import Probes, capture, capture_session_binding, observe_session, sanitize

SESSION = "1815da0e-8302-499b-b371-ba3a3a7fe17c"
# W763: every Claude agent runs in its account folder; the line names it.
PROFILE = {"config_dir": "/home/ana/.claude-accounts/ana@example.com", "executable": "/home/ana/.local/bin/claude"}
ENV = "env CLAUDE_CONFIG_DIR=/home/ana/.claude-accounts/ana@example.com /home/ana/.local/bin/claude"


class FakeProbes(Probes):
    """A process tree: pid -> (parent, argv, cwd)."""

    def __init__(self, tree, *, tmux: str = "") -> None:
        super().__init__(env={"TMUX": "/tmp/tmux-501/default,1,0"} if tmux else {})
        self.tree = tree
        self.tmux = tmux

    def parent(self, pid):
        return self.tree.get(pid, (0, [], ""))[0]

    def argv(self, pid):
        return list(self.tree.get(pid, (0, [], ""))[1])

    def cwd(self, pid):
        return self.tree.get(pid, (0, [], ""))[2]

    def tmux_session(self):
        return self.tmux


CLAUDE_LINE = ["claude", "--add-dir", "/home/ana/.kdcube", "--dangerously-skip-permissions", "--disallowedTools", "AskUserQuestion"]


class SessionProbes(FakeProbes):
    def __init__(self, command, environment=None):
        super().__init__({301: (200, ["sh"], ""), 200: (1, command, "")})
        self.env = environment or {}
        self.sample = ("boot:42", "running")

    def process(self, pid):
        return self.sample if pid == 200 else ("", "unknown")


@pytest.mark.parametrize("runtime,command,env", [
    ("claude-code", ["claude", "--resume", SESSION], {}),
    ("claude-code", CLAUDE_LINE, {"CLAUDE_CODE_SESSION_ID": SESSION}),
    ("codex", ["codex", "resume", SESSION], {}),
    ("codex", ["codex"], {"CODEX_THREAD_ID": SESSION}),
])
def test_model_presence_is_bound_to_the_exact_runtime_process(runtime, command, env):
    probes = SessionProbes(command, env)
    binding = capture_session_binding(runtime, SESSION, probes=probes, start_pid=301)
    assert binding["session_id"] == SESSION
    assert binding["pid"] == 200
    assert observe_session(binding, probes=probes) == "running"
    probes.sample = ("boot:42", "unknown")
    assert observe_session(binding, probes=probes) == "unknown"
    probes.sample = ("", "absent")
    assert observe_session(binding, probes=probes) == "absent"
    probes.sample = ("boot:43", "running")
    assert observe_session(binding, probes=probes) == "absent"
    probes.sample = ("another-boot:42", "running")
    assert observe_session(binding, probes=probes) == "absent"


@pytest.mark.parametrize("runtime,command,env", [
    # W1217: a Codex home without thread-writer locks gives no evidence; test_w1217_codex_presence covers the locks
    ("codex", ["codex", "app-server"], {"CODEX_THREAD_ID": SESSION, "CODEX_HOME": "/nonexistent/codex-home"}),
    ("codex", ["codex", "resume", "different"], {"CODEX_THREAD_ID": SESSION, "CODEX_HOME": "/nonexistent/codex-home"}),
    ("claude-code", ["claude"], {}),
    ("claude-code", ["claude"], {"CLAUDE_CODE_SESSION_ID": "different"}),
    ("claude-code", ["node", "/tmp/other/cli.js"], {"CLAUDE_CODE_SESSION_ID": SESSION}),
])
def test_model_presence_is_unknown_without_an_exact_native_binding(runtime, command, env):
    probes = SessionProbes(command, env)
    binding = capture_session_binding(runtime, SESSION, probes=probes, start_pid=301)
    assert "pid" not in binding
    assert observe_session(binding, probes=probes) == "unknown"


def test_listen_finds_the_runtime_above_pb_and_keeps_its_real_line():
    tree = {
        300: (200, ["/usr/bin/python3", "/home/ana/.local/bin/pb", "worker", "listen"], "/home/ana/ws/ana@mint"),
        200: (100, ["/bin/zsh", "-c", "pb worker listen"], "/home/ana/ws/ana@mint"),
        100: (1, CLAUDE_LINE, "/home/ana/.kdcube/pb/workspaces/ana@mint"),
    }
    launch = capture("claude-code", probes=FakeProbes(tree, tmux="ana@mint"), start_pid=300)
    assert launch["argv"] == CLAUDE_LINE
    assert launch["cwd"] == "/home/ana/.kdcube/pb/workspaces/ana@mint"
    assert launch["tmux_session"] == "ana@mint" and launch["captured_at"].endswith("Z")
    # No runtime above pb: nothing is captured.
    assert capture("claude-code", probes=FakeProbes({300: (1, ["bash"], "/")}), start_pid=300) == {}
    # node running the claude script reads as `claude`.
    node = {100: (1, ["/usr/local/bin/node", "/usr/local/lib/node_modules/.bin/claude", "--add-dir", "/x"], "/w")}
    assert capture("claude-code", probes=FakeProbes(node), start_pid=100)["argv"] == ["claude", "--add-dir", "/x"]


@pytest.mark.parametrize(
    ("runtime", "argv", "kept"),
    [
        ("claude-code", ["claude", "--resume", "old-id", "--add-dir", "/k"], ["claude", "--add-dir", "/k"]),
        ("claude-code", ["claude", "-r", "old-id", "--continue", "-c", "--resume=x", "--model", "opus"], ["claude", "--model", "opus"]),
        ("codex", ["codex", "resume", "old-id", "-C", "/w", "--search"], ["codex", "-C", "/w", "--search"]),
        ("codex", ["codex", "resume", "--last", "-c", "sandbox_workspace_write.network_access=true"],
         ["codex", "-c", "sandbox_workspace_write.network_access=true"]),
        ("claude-code", ["claude", "--api-key", "sk-live-1", "--token=abc", "GITHUB_TOKEN=ghp_x", "--add-dir", "/k"], ["claude", "--add-dir", "/k"]),
        # argv[0] stays as the process shows it; the resume line always names `claude`.
        ("claude-code", ["/opt/bin/claude", "ghp_0123456789abcdefABCDEF0123456789abcd", "--add-dir", "/k"], ["/opt/bin/claude", "--add-dir", "/k"]),
    ],
)
def test_earlier_resume_switches_and_secrets_are_dropped(runtime, argv, kept):
    assert sanitize(argv, runtime) == kept


def test_every_value_is_bounded():
    long = ["claude", *[f"--flag{i}" for i in range(100)], "--x", "y" * 2000]
    kept = sanitize(long, "claude-code")
    assert len(kept) == 64 and all(len(item.encode()) <= 512 for item in kept)


def test_resume_is_the_captured_line_with_the_switch_added():
    launch = {"argv": CLAUDE_LINE, "cwd": "/home/ana/.kdcube/pb/workspaces/ana@mint", "tmux_session": ""}
    built = build_session_resume_command(
        runtime_kind="claude-code", runtime_session_id=SESSION, launch=launch, profile=PROFILE
    )
    assert built["source"] == "captured"
    assert built["command"] == (
        f"cd /home/ana/.kdcube/pb/workspaces/ana@mint && {ENV} --resume {SESSION} "
        "--add-dir /home/ana/.kdcube --dangerously-skip-permissions --disallowedTools AskUserQuestion"
    )
    assert f"claude --resume {SESSION}" in built["command"]

    codex = build_session_resume_command(
        runtime_kind="codex", runtime_session_id=SESSION,
        launch={"argv": ["codex", "-C", "/w", "--sandbox", "danger-full-access"], "cwd": "/w"},
    )
    assert codex["command"] == f"codex resume {SESSION} -C /w --sandbox danger-full-access"
    no_c = build_session_resume_command(runtime_kind="codex", runtime_session_id=SESSION, launch={"argv": ["codex", "--search"], "cwd": "/w"})
    assert no_c["command"] == f"cd /w && codex resume {SESSION} --search"


def test_in_tmux_the_command_starts_the_same_tmux_session():
    launch = {"argv": CLAUDE_LINE, "cwd": "/home/ana/ws", "tmux_session": "ana@mint"}
    built = build_session_resume_command(
        runtime_kind="claude-code", runtime_session_id=SESSION, launch=launch, profile=PROFILE
    )
    first, second = built["command"].split("\n")
    assert first.startswith(f"tmux new-session -d -s ana@mint 'cd /home/ana/ws && {ENV} --resume ")
    assert second == "tmux attach -t ana@mint"
    assert f"claude --resume {SESSION}" in built["command"]


def test_without_a_capture_the_documented_line_is_marked_reconstructed_and_no_roots_are_listed():
    claude = build_session_resume_command(
        runtime_kind="claude-code", runtime_session_id=SESSION, working_directory="/tmp", profile=PROFILE
    )
    assert claude["source"] == "reconstructed"
    assert claude["command"].split("\n")[0] == RECONSTRUCTED
    assert claude["command"].split("\n")[1] == (
        f"cd {Path('/tmp').resolve()} && {ENV} --resume {SESSION} --add-dir ~/.kdcube --dangerously-skip-permissions --disallowedTools AskUserQuestion"
    )
    codex = build_session_resume_command(runtime_kind="codex", runtime_session_id=SESSION, working_directory="/tmp")
    assert codex["command"].split("\n")[1] == (
        f"codex resume {SESSION} -C {Path('/tmp').resolve()} --sandbox danger-full-access --ask-for-approval never --search"
    )
    for built in (claude, codex):
        assert built["command"].count("--add-dir") <= 1


def test_listen_keeps_the_capture_on_the_channel_and_a_later_listen_without_one_keeps_it(tmp_path):
    from test_attendance_materializes_project import _fresh_host

    host, identity, field, config = _fresh_host(tmp_path)
    launch = {"argv": CLAUDE_LINE, "cwd": str(tmp_path), "tmux_session": "", "captured_at": "2026-09-28T10:00:00Z"}
    host_config.enroll_worker_channel(host.path, identity=identity, runtime_launch=launch)
    assert dict(host_config.HostRelayConfig.load(host.path).worker(identity).runtime_launch) == launch
    host_config.enroll_worker_channel(host.path, identity=identity, runtime_launch={})
    assert dict(host_config.HostRelayConfig.load(host.path).worker(identity).runtime_launch) == launch


def test_the_relay_serves_the_captured_resume_command(tmp_path):
    import asyncio
    import dataclasses

    from project_board.client import relay
    from project_board.client.io import content_hash
    from test_attendance_materializes_project import _fresh_host

    host, identity, field, config = _fresh_host(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    calls = []

    class Client:
        async def action(self, *, object_ref, action, payload=None):
            calls.append((action, dict(payload or {})))
            return {"ok": True, "object": {}}

    # The fixture's session is a Codex one.
    assert config.runtime_kind == "codex"
    codex_line = ["codex", "--sandbox", "danger-full-access", "--ask-for-approval", "never", "--search"]
    launched = dataclasses.replace(
        config,
        runtime_launch={"argv": codex_line, "cwd": str(workspace), "tmux_session": ""},
    )
    adapter = relay.ProblemBoardHostRelayAdapter(config=launched, field=field, client=Client())
    payload = {"view_ref": "work:session_resume:20260928T101500Z:resume_0123456789abcdef0123456789abcdef:card"}
    control = {"kind": "session.resume", "project_ref": "", "payload": payload, "payload_hash": content_hash(payload)}
    asyncio.run(adapter._serve_session_resume_view(control))  # noqa: SLF001
    [(action, published)] = calls
    assert action == "session.resume.publish"
    assert published["command"] == (
        f"cd {workspace} && codex resume {config.runtime_session_id} --sandbox danger-full-access --ask-for-approval never --search"
    )



def test_codex_s_shared_app_server_daemon_is_never_captured_as_an_agent_s_line():
    """W1356: an agent's commands ran under Codex's shared app-server daemon, and every Codex agent recorded the
    daemon's line, folder and tmux session as its own."""
    daemon = ["/x/bin/codex", "app-server", "--listen", "unix://", "--analytics-default-enabled", "--managed-daemon"]
    tree = {300: (200, ["bash", "-lc", "pb worker listen"], "/w/one"), 200: (1, daemon, "/w/other")}
    assert capture("codex", probes=FakeProbes(tree, tmux="other@machine"), start_pid=300) == {}
    tui = {300: (200, ["bash"], "/w/one"), 200: (1, ["codex", "resume", "abc"], "/w/one")}
    assert capture("codex", probes=FakeProbes(tui), start_pid=300)["cwd"] == "/w/one"   # a person's session still is


def test_only_codex_s_subcommand_makes_a_line_a_server():
    from project_board.client.runtime_launch import is_codex_server

    assert is_codex_server(["codex", "app-server", "--listen", "unix://"])
    assert is_codex_server(["codex", "--search", "exec", "x"])
    assert not is_codex_server(["codex", "resume", "abc", "--search", "exec"])   # a prompt word, not a server
    # an option's value before the subcommand is skipped (review of the follow-up, 10 Dec)
    assert is_codex_server(["codex", "-m", "gpt-5", "exec", "x"])
    assert is_codex_server(["codex", "-c", "model=x", "app-server"])
    assert is_codex_server(["codex", "--profile", "p", "mcp-server"])
    assert is_codex_server(["codex", "--model=gpt-5", "exec"])
    assert not is_codex_server(["codex", "-m", "exec"])   # "exec" is the model's name here, and nothing follows
    assert not is_codex_server(["codex", "-C", "/w", "resume", "abc", "exec"])
