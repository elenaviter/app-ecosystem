"""W1167: a Claude Code session nobody watches never waits on a prompt.

The operator, 6 Dec 2026 (verbatim on W1167): "imagine 15 agents running on different machine and some of their
terminal shown the message like that and the agent simply stack". Tested on the item with her launch flags: Claude
Code's removal check counts down two minutes, a hook that answers "ask" waits forever, and a fresh workspace stops
at the trust dialog and the bypass confirmation (both default to "No, exit"). With
permissions.denyInsteadOfPrompting both prompts became an immediate denial. pb procedure install writes these
settings into every Claude profile it covers and trusts the agents' workspace root; pb status reports each.
"""

from __future__ import annotations

import json
import sys
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import cli
from project_board.client.claude_settings import (
    UNATTENDED_SETTINGS,
    accept_workspace_trust,
    claude_global_config,
    merge_claude_code_settings,
    unattended_state,
)
from project_board.client.first_run import first_run_status
from project_board.client.render import render_envelope
from project_board.contract.errors import DomainError

PB = "/home/agent-user/.local/bin/pb"


def _settings(folder: Path) -> dict:
    return json.loads((folder / "settings.json").read_text(encoding="utf-8"))


# --- the settings -------------------------------------------------------------------------------------------------

def test_a_fresh_profile_gets_every_unattended_setting(tmp_path):
    report = merge_claude_code_settings(tmp_path, pb=PB)

    settings = _settings(tmp_path / ".claude")
    assert settings["permissions"] == {"denyInsteadOfPrompting": True}
    assert settings["skipDangerousModePermissionPrompt"] is True
    assert settings["autoContinueAtUsageLimit"] is True
    assert report["added"][-3:] == [key for key, _ in UNATTENDED_SETTINGS]


def test_a_profile_s_own_permissions_are_kept_beside_the_new_one(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "settings.json").write_text(json.dumps({"permissions": {"allow": ["Bash(ls:*)"], "deny": ["WebFetch"]}}))

    merge_claude_code_settings(tmp_path, pb=PB, config_dir=profile)

    assert _settings(profile)["permissions"] == {"allow": ["Bash(ls:*)"], "deny": ["WebFetch"], "denyInsteadOfPrompting": True}


def test_a_setting_a_person_turned_off_stays_off_and_is_named(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "settings.json").write_text(json.dumps({"autoContinueAtUsageLimit": False}))

    report = merge_claude_code_settings(tmp_path, pb=PB, config_dir=profile)

    assert _settings(profile)["autoContinueAtUsageLimit"] is False
    assert "autoContinueAtUsageLimit" in report["kept"]
    assert any("autoContinueAtUsageLimit is false" in note for note in report["notes"])


def test_a_permissions_value_that_is_not_an_object_is_refused_and_left_alone(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "settings.json").write_text(json.dumps({"permissions": ["allow"]}))

    with pytest.raises(DomainError) as refused:
        merge_claude_code_settings(tmp_path, pb=PB, config_dir=profile)

    assert refused.value.code == "work_claude_settings_invalid"
    assert json.loads((profile / "settings.json").read_text()) == {"permissions": ["allow"]}


def test_a_second_run_changes_nothing(tmp_path):
    merge_claude_code_settings(tmp_path, pb=PB)
    again = merge_claude_code_settings(tmp_path, pb=PB)

    assert again["changed"] is False
    assert set(key for key, _ in UNATTENDED_SETTINGS) <= set(again["kept"])


# --- the workspace trust --------------------------------------------------------------------------------------------

def test_the_global_file_of_the_default_profile_is_beside_home_and_of_a_named_one_inside_it(tmp_path):
    assert claude_global_config(tmp_path / ".claude", tmp_path) == tmp_path / ".claude.json"
    assert claude_global_config(tmp_path / "acct", tmp_path) == tmp_path / "acct" / ".claude.json"


def test_the_workspace_root_is_trusted_and_everything_else_in_the_file_is_kept(tmp_path):
    home, profile = tmp_path / "home", tmp_path / "home" / "acct"
    root = home / "ws"
    root.mkdir(parents=True)
    profile.mkdir()
    (profile / ".claude.json").write_text(json.dumps({"numStartups": 7, "projects": {"/elsewhere": {"allowedTools": ["x"]}}}))

    report = accept_workspace_trust(profile, home=home, folder=root)

    data = json.loads((profile / ".claude.json").read_text())
    assert report["changed"] is True and report["state"] == "trusted"
    assert data["projects"][str(root)]["hasTrustDialogAccepted"] is True
    assert data["projects"]["/elsewhere"] == {"allowedTools": ["x"]}
    assert data["numStartups"] == 7
    assert list(data) == ["numStartups", "projects"]  # Claude Code's own order, not sorted
    assert (profile / ".claude.json").stat().st_mode & 0o777 == 0o600


def test_the_real_path_and_its_nfc_form_are_recorded_too(tmp_path):
    home = tmp_path / "home"
    real = home / "réal"  # a decomposed accent, as macOS file names can be
    real.mkdir(parents=True)
    link = home / "ws"
    link.symlink_to(real)

    accept_workspace_trust(home / ".claude", home=home, folder=link)

    projects = json.loads((home / ".claude.json").read_text())["projects"]
    import os

    resolved = os.path.realpath(link)
    assert {str(link), resolved, unicodedata.normalize("NFC", resolved)} <= set(projects)


def test_a_folder_already_trusted_or_under_a_trusted_one_writes_nothing(tmp_path):
    home = tmp_path / "home"
    root = home / "ws" / "agent"
    root.mkdir(parents=True)
    (home / ".claude.json").write_text(json.dumps({"projects": {str(home / "ws"): {"hasTrustDialogAccepted": True}}}))
    before = (home / ".claude.json").read_bytes()

    report = accept_workspace_trust(home / ".claude", home=home, folder=root)

    assert report == {"path": str(home / ".claude.json"), "folder": str(root), "changed": False,
                      "state": "trusted", "covered_by": str(home / "ws")}
    assert (home / ".claude.json").read_bytes() == before


def test_the_home_folder_is_never_recorded(tmp_path):
    report = accept_workspace_trust(tmp_path / ".claude", home=tmp_path, folder=tmp_path)

    assert report["state"] == "not_recorded" and report["changed"] is False
    assert not (tmp_path / ".claude.json").exists()


def test_a_workspace_root_that_does_not_exist_yet_writes_nothing(tmp_path):
    report = accept_workspace_trust(tmp_path / ".claude", home=tmp_path, folder=tmp_path / "later")

    assert report["state"] == "no_folder" and not (tmp_path / ".claude.json").exists()


def test_a_global_file_that_is_not_json_is_refused_and_left_alone(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / ".claude.json").write_text("{not json")

    with pytest.raises(DomainError) as refused:
        accept_workspace_trust(tmp_path / ".claude", home=tmp_path, folder=tmp_path / "ws")

    assert refused.value.code == "work_claude_settings_invalid"
    assert (tmp_path / ".claude.json").read_text() == "{not json"


# --- what pb status says -------------------------------------------------------------------------------------------

def test_a_ready_profile_reads_ready_and_one_that_is_not_names_its_fix(tmp_path):
    home, profile = tmp_path / "home", tmp_path / "home" / "acct"
    (home / "ws").mkdir(parents=True)
    profile.mkdir()

    before = unattended_state(profile, home=home, folder=home / "ws")
    assert before["ready"] is False
    assert before["settings"] == {key: "missing" for key, _ in UNATTENDED_SETTINGS}
    assert before["workspace_trusted"] is False
    assert before["fix"] == f"pb procedure install --target claude-code --claude-config-dir {profile}"

    merge_claude_code_settings(home, pb=PB, config_dir=profile)
    accept_workspace_trust(profile, home=home, folder=home / "ws")

    after = unattended_state(profile, home=home, folder=home / "ws")
    assert after["ready"] is True and "fix" not in after


def test_pb_status_reports_each_profile_only_when_asked_with_a_home(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)

    without = first_run_status(targets_root=tmp_path / "targets")
    assert "claude_unattended" not in without["machine"]

    status = first_run_status(targets_root=tmp_path / "targets", claude_home=home)
    [profile] = status["machine"]["claude_unattended"]
    # No relay configuration binds an agent to it, so pb writes nothing there and names nothing to fix.
    assert profile["config_dir"] == str(home / ".claude") and profile["unattended"] == "not_an_agent_profile"
    assert profile["ready"] is None and "fix" not in profile
    text = render_envelope({"ok": True, "result": status})
    assert not any("can stop at a prompt" in line for line in text.splitlines())


# --- pb procedure install ------------------------------------------------------------------------------------------

def _worker(config_dir: Path, session: str, kind: str = "claude-code") -> SimpleNamespace:
    return SimpleNamespace(runtime_kind=kind, runtime_session_id=session, claude_profile={"config_dir": str(config_dir)})


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_procedure_install_writes_the_settings_and_trusts_the_workspace_root(tmp_path, monkeypatch):
    running = _executable(tmp_path / "bin" / "pb")
    monkeypatch.setattr(sys, "argv", [str(running), "procedure", "install"])
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = tmp_path / "home"
    root = home / ".kdcube" / "pb" / "workspaces"
    root.mkdir(parents=True)
    monkeypatch.setattr(cli, "_agent_workspace_root", lambda: str(root))
    monkeypatch.setattr(cli, "_host_workers", lambda: (_worker(home / ".claude", "s-agent"),))

    result = cli._procedure_command(  # noqa: SLF001 - the command under test
        SimpleNamespace(procedure_command="install", target=["claude-code"], home=str(home), force=False,
                        allow_downgrade=False, config=None)
    )

    [entry] = result["claude_code_settings_by_dir"]
    assert entry["workspace_trust"]["state"] == "trusted" and entry["workspace_trust"]["changed"] is True
    assert json.loads((home / ".claude.json").read_text())["projects"][str(root)]["hasTrustDialogAccepted"] is True
    assert _settings(home / ".claude")["permissions"]["denyInsteadOfPrompting"] is True


def test_procedure_install_before_setup_says_the_workspace_root_is_not_known(tmp_path, monkeypatch):
    running = _executable(tmp_path / "bin" / "pb")
    monkeypatch.setattr(sys, "argv", [str(running), "procedure", "install"])
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(cli, "_agent_workspace_root", lambda: "")
    monkeypatch.setattr(cli, "_host_workers", lambda: (_worker(tmp_path / "home" / ".claude", "s-agent"),))

    result = cli._procedure_command(  # noqa: SLF001 - the command under test
        SimpleNamespace(procedure_command="install", target=["claude-code"], home=str(tmp_path / "home"), force=False,
                        allow_downgrade=False, config=None)
    )

    [entry] = result["claude_code_settings_by_dir"]
    assert entry["workspace_trust"]["state"] == "no_workspace_root"


# --- claude-e-app's review of #1172 ----------------------------------------------------------------------------------

def test_a_folder_a_person_marked_not_trusted_stays_so_and_is_named(tmp_path):
    (tmp_path / "ws").mkdir()
    entry = {"hasTrustDialogAccepted": False, "allowedTools": []}
    (tmp_path / ".claude.json").write_text(json.dumps({"projects": {str(tmp_path / "ws"): entry}}))

    report = accept_workspace_trust(tmp_path / ".claude", home=tmp_path, folder=tmp_path / "ws")

    assert report["state"] == "declined" and report["changed"] is False
    assert "marked not trusted" in report["note"]
    assert json.loads((tmp_path / ".claude.json").read_text())["projects"][str(tmp_path / "ws")] == entry


def test_a_symlinked_global_file_stays_a_link_and_its_target_changes(tmp_path):
    (tmp_path / "ws").mkdir()
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    (dotfiles / "claude.json").write_text(json.dumps({"projects": {}}))
    (tmp_path / ".claude.json").symlink_to(dotfiles / "claude.json")

    accept_workspace_trust(tmp_path / ".claude", home=tmp_path, folder=tmp_path / "ws")

    assert (tmp_path / ".claude.json").is_symlink()
    assert json.loads((dotfiles / "claude.json").read_text())["projects"][str(tmp_path / "ws")]["hasTrustDialogAccepted"] is True


def test_a_stale_temporary_file_from_the_same_pid_does_not_stop_the_write(tmp_path):
    import os

    (tmp_path / "ws").mkdir()
    (tmp_path / f"..claude.json.pb-{os.getpid()}.tmp").write_text("stale")

    report = accept_workspace_trust(tmp_path / ".claude", home=tmp_path, folder=tmp_path / "ws")

    assert report["state"] == "trusted"
    assert not (tmp_path / f"..claude.json.pb-{os.getpid()}.tmp").exists()


def test_an_entry_an_open_session_wrote_away_reads_not_kept_with_what_to_do(tmp_path, monkeypatch):
    from project_board.client import claude_settings

    (tmp_path / "ws").mkdir()
    (tmp_path / ".claude.json").write_text(json.dumps({"projects": {}}))
    real_write = claude_settings._write_claude_json

    def session_writes_back(path, value):  # the write lands, then an open session writes its own copy over it
        real_write(path, value)
        Path(path).write_text(json.dumps({"projects": {}}))

    monkeypatch.setattr(claude_settings, "_write_claude_json", session_writes_back)

    report = accept_workspace_trust(tmp_path / ".claude", home=tmp_path, folder=tmp_path / "ws")

    assert report["state"] == "not_kept" and report["changed"] is True
    assert "Restart any Claude session open on this profile" in report["note"]


# --- the coordinator's decision on claude-dev's review of #1172: agent profiles only, never a person's ------------------

from project_board.client.claude_settings import (  # noqa: E402
    agent_profiles,
    interactive_sessions,
    set_unattended_choice,
    unattended_choice,
    unattended_decision,
)


def test_the_decision_table():
    assert unattended_decision(bound=True, interactive=0, choice="") == (True, "agent_profile")
    assert unattended_decision(bound=True, interactive=2, choice="") == (False, "also_used_by_a_person")
    assert unattended_decision(bound=True, interactive=2, choice="on") == (True, "opted_in")
    assert unattended_decision(bound=True, interactive=0, choice="off") == (False, "opted_out")
    assert unattended_decision(bound=False, interactive=0, choice="") == (False, "not_an_agent_profile")
    assert unattended_decision(bound=False, interactive=0, choice="on") == (False, "not_an_agent_profile")


def test_only_bound_claude_workers_name_a_profile(tmp_path):
    a, b = tmp_path / "acct-a", tmp_path / "acct-b"
    workers = [_worker(a, "s1"), _worker(a, "s2"), _worker(b, "s3", kind="codex"),
               SimpleNamespace(runtime_kind="claude-code", runtime_session_id="s4", claude_profile={})]
    import os

    assert agent_profiles(workers) == {os.path.realpath(a): {"s1", "s2"}}


def test_a_person_s_recent_sessions_are_counted_and_agents_and_old_ones_are_not(tmp_path):
    import os
    import time

    project = tmp_path / "acct" / "projects" / "-some-folder"
    project.mkdir(parents=True)
    for name in ("agent-1", "person-1", "person-old"):
        (project / f"{name}.jsonl").write_text("{}\n")
    old = time.time() - 30 * 86400
    os.utime(project / "person-old.jsonl", (old, old))

    assert interactive_sessions(tmp_path / "acct", {"agent-1"}) == 1


def test_a_person_s_choice_is_recorded_and_read_back(tmp_path):
    assert unattended_choice(tmp_path) == ""
    assert set_unattended_choice(tmp_path, on=True, by="person") == {"config_dir": str(tmp_path), "unattended": "on"}
    assert unattended_choice(tmp_path) == "on"
    set_unattended_choice(tmp_path, on=False, by="person")
    assert unattended_choice(tmp_path) == "off"


def test_a_choice_for_a_folder_that_is_not_there_is_refused(tmp_path):
    with pytest.raises(DomainError) as refused:
        set_unattended_choice(tmp_path / "nope", on=True, by="person")
    assert refused.value.code == "work_claude_profile_missing"


def _install(tmp_path, monkeypatch, workers):
    running = _executable(tmp_path / "bin" / "pb")
    monkeypatch.setattr(sys, "argv", [str(running), "procedure", "install"])
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(cli, "_agent_workspace_root", lambda: "")
    monkeypatch.setattr(cli, "_host_workers", lambda: workers)
    return cli._procedure_command(  # noqa: SLF001 - the command under test
        SimpleNamespace(procedure_command="install", target=["claude-code"], home=str(tmp_path / "home"), force=False,
                        allow_downgrade=False, config=None)
    )


def test_a_profile_no_agent_is_bound_to_gets_only_pb_s_hooks(tmp_path, monkeypatch):
    result = _install(tmp_path, monkeypatch, ())

    [entry] = result["claude_code_settings_by_dir"]
    settings = _settings(tmp_path / "home" / ".claude")
    assert entry["unattended"] == "not_an_agent_profile" and "workspace_trust" not in entry
    assert "permissions" not in settings and "skipDangerousModePermissionPrompt" not in settings
    assert settings["hooks"]["Stop"]  # pb's own hooks still go in


def test_an_agent_profile_a_person_also_works_in_is_left_alone_until_they_choose(tmp_path, monkeypatch):
    profile = tmp_path / "home" / ".claude"
    (profile / "projects" / "-x").mkdir(parents=True)
    (profile / "projects" / "-x" / "person-session.jsonl").write_text("{}\n")
    workers = (_worker(profile, "agent-session"),)

    first = _install(tmp_path, monkeypatch, workers)
    assert first["claude_code_settings_by_dir"][0]["unattended"] == "also_used_by_a_person"
    assert "permissions" not in _settings(profile)

    set_unattended_choice(profile, on=True, by="person")
    second = _install(tmp_path, monkeypatch, workers)
    assert second["claude_code_settings_by_dir"][0]["unattended"] == "written"
    assert _settings(profile)["permissions"]["denyInsteadOfPrompting"] is True


def test_pb_worker_claude_profile_unattended_records_the_choice(tmp_path):
    parser = cli.build_parser()
    args = parser.parse_args(["worker", "claude-profile", "unattended", "--config-dir", str(tmp_path), "--off"])

    result = cli._worker_command(args)  # noqa: SLF001 - the command under test

    assert result["unattended"] == "off" and unattended_choice(tmp_path) == "off"
    assert result["next"] == f"pb procedure install --target claude-code --claude-config-dir {tmp_path}"
