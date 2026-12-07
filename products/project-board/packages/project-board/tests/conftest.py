from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _no_host_output_format(monkeypatch):
    """The host's PB_FORMAT never reaches a test (W349).

    The worker procedure tells every agent to `export PB_FORMAT=brief`, so a
    suite started from such a shell ran `pb` (in-process, or as a child that
    inherits the environment) in brief mode, and a test reading its JSON
    failed only in those runs.
    """

    monkeypatch.delenv("PB_FORMAT", raising=False)


def pytest_configure(config):
    config.addinivalue_line("markers", "agent_process_real: the relay's agent-program check runs for real (W1177)")


@pytest.fixture(autouse=True)
def _fresh_relay_channel_state():
    """The relay's per-channel state that outlives an adapter (throttle, last outcome, program state) starts empty in
    every test, so no test sees another's."""

    from project_board.client import relay

    for table in (relay._CONTEXT_CHECKED_AT, relay._CONTEXT_OUTCOME, relay._CONTEXT_TASKS, relay._PROGRAM_GONE):
        table.clear()
    yield
    for table in (relay._CONTEXT_CHECKED_AT, relay._CONTEXT_OUTCOME, relay._CONTEXT_TASKS, relay._PROGRAM_GONE):
        table.clear()


@pytest.fixture(autouse=True)
def _agent_program_unknown(monkeypatch, request):
    """The relay's heartbeat gate (W1177) answers unknown in tests, so a test channel with no real agent process
    keeps its heartbeat as before. Tests of the gate itself mark themselves ``agent_process_real``."""

    if request.node.get_closest_marker("agent_process_real") is None:
        from project_board.client import agent_process

        monkeypatch.setattr(agent_process, "program_runs", lambda *args, **kwargs: None)


# The live agent programs no test may ever start (W1177, the coordinator 7 Dec 2026): at 10:21Z a test run on dev-main
# reached the live tmux server and started a real claude with the join prompt, because a cached PATH skipped the stub.
REAL_AGENT_PROGRAMS = frozenset({"tmux", "claude", "codex"})


def _started_program(argv, env) -> str:
    """The program an argv starts, resolved as the child would find it; ``env NAME=VALUE ... program`` included."""

    import shutil

    words = [str(word) for word in ([argv] if isinstance(argv, (str, bytes, os.PathLike)) else list(argv or []))]
    if words and os.path.basename(words[0]) == "env":
        words = words[1:]
        while words and (words[0].startswith("-") or "=" in words[0]):
            words = words[1:]
    if not words:
        return ""
    name = words[0]
    if os.path.basename(name) not in REAL_AGENT_PROGRAMS:
        return ""
    path = (env or os.environ).get("PATH", os.defpath)
    found = name if os.sep in name else (shutil.which(name, path=path) or "")
    if not found:
        return ""
    # Only the folder is resolved, never the file: a stub in tmp_path may be a link named like the agent to another
    # binary (#1276's real-table test), while the real ~/.local/bin/claude still sits outside the temp folder.
    return os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(found))), os.path.basename(found))


@pytest.fixture(autouse=True)
def _never_a_real_agent_program(monkeypatch):
    """A test that would execute a real tmux, claude or codex fails instead; a stub under the temp folder is fine."""

    import subprocess
    import tempfile

    temp = os.path.realpath(tempfile.gettempdir())
    real_init = subprocess.Popen.__init__

    def guarded(self, args, *rest, **kwargs):
        program = _started_program(args, kwargs.get("env"))
        if program and not program.startswith(temp + os.sep):
            raise AssertionError(f"a test tried to start the real {os.path.basename(program)} ({program}); "
                                 "stub it under tmp_path (W1177 test guard)")
        return real_init(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)


@pytest.fixture(autouse=True)
def _fresh_person_path():
    """The relay's cached person PATH never crosses a test (the 10:21Z incident): cleared before and after each."""

    from project_board.client import person_path

    person_path._cache.clear()
    yield
    person_path._cache.clear()


@pytest.fixture(autouse=True)
def _no_host_git_config(monkeypatch):
    """The host's global and system Git configuration never reaches a test.

    Tests create throwaway repositories and commit in them. A machine's own
    global Git setup (for example an identity guard in a global hooks
    directory, or ``user.useConfigOnly``) then judged those test commits and
    failed tests whose code was correct: dev-main, 2026-10-12, after its
    GitHub identity setup. Git reads ``GIT_CONFIG_GLOBAL`` instead of
    ``~/.gitconfig`` and skips ``/etc/gitconfig`` with ``GIT_CONFIG_NOSYSTEM``;
    child processes inherit both. A test that needs its own global file still
    sets it with ``monkeypatch.setenv``, which wins over this default.
    """

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def _no_host_machine_configuration(monkeypatch, tmp_path_factory):
    """The machine's own Problem Board configuration never reaches a test.

    `resolve_host_config_path` falls back to `PROBLEM_BOARD_CONFIG` and then to the
    default pointer under the client runtime root (`~/.kdcube/client-runtime`). On a
    machine where pb is set up, `pb procedure install` in a test then found the real
    host and tried to switch it to the package under test; in the pb-set release
    gate (project-board installed from its wheel, not a checkout) that refused with
    `work_client_install_not_a_commit` and three install tests failed only on such
    hosts. Each test starts with an empty client runtime root and no config override;
    a test that needs either sets it with ``monkeypatch.setenv``.
    """

    monkeypatch.delenv("PROBLEM_BOARD_CONFIG", raising=False)
    monkeypatch.delenv("PB_PROFILE", raising=False)
    monkeypatch.setenv("KDCUBE_CLIENT_RUNTIME_HOME", str(tmp_path_factory.mktemp("client-runtime")))


@pytest.fixture(autouse=True)
def _no_session_claude_profile(monkeypatch):
    """A test never sees the Claude profile of the session that runs it (W763).

    `pb procedure install` and the status line read `CLAUDE_CONFIG_DIR` as this
    session's own profile; a suite run from a profile-bound session would
    otherwise install into, or attribute usage to, that real profile. A test
    that needs the variable sets it with ``monkeypatch.setenv``.
    """

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


HISTORY_NOW = datetime(2026, 9, 25, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def history_now(monkeypatch):
    """Pin the history stores' clock to the tests' fixed record dates.

    Hour-partitioned reads only look back the retention window from now, so a
    test that writes 2026-09-25 records and reads them with the wall clock
    starts failing once that date is older than the window (W994).
    """

    class _Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            return HISTORY_NOW if tz is None else HISTORY_NOW.astimezone(tz)

    import project_board.client.keyed_history as keyed_history
    import project_board.client.local_store as local_store

    monkeypatch.setattr(local_store, "datetime", _Pinned)
    monkeypatch.setattr(keyed_history, "datetime", _Pinned)
    return HISTORY_NOW


@pytest.fixture(autouse=True)
def _fresh_core_view_fetches():
    """PM Center reads share a fetched commit for 30 s; every test starts without one."""

    from project_board.client import relay_core_view

    relay_core_view._FETCHED.clear()  # noqa: SLF001
    relay_core_view._FETCH_LOCKS.clear()  # noqa: SLF001
    yield
    relay_core_view._FETCHED.clear()  # noqa: SLF001
