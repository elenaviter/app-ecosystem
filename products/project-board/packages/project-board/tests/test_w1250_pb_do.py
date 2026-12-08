"""W1250 S2: ``pb do <name>`` runs one of the project's own commands.

The name is looked up in the project's command list (pb worker commands); who may run it is checked; then
run-utility runs the utility's pinned code with its approved secrets and pb do's own variables, and shows the
command's ``result.json`` masked like its output. A command that reads no secret needs no approval.
"""

from __future__ import annotations

import io
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import cli, run_utility as ru, team_commands as tc
from project_board.contract.errors import DomainError

PROJECT = "work:project:alpha-abc"
WORKER = "claude-code-11111111-2222"
SECRET = "s3cr3t-value-0123456789"


# --- finding the command and who may run it --------------------------------------------------------------------------

LISTED = {"commands": [{"name": "tasks.next", "who": ["members"]}],
          "refused": [{"name": "send.later", "utility_id": "u2", "code": "command_name_reserved", "reason": "r"}]}


def test_a_listed_command_is_found_and_a_refused_one_keeps_its_code():
    assert tc.find(LISTED, "tasks.next")["name"] == "tasks.next"
    with pytest.raises(DomainError) as refused:
        tc.find(LISTED, "send.later")
    assert refused.value.code == "command_name_reserved"
    with pytest.raises(DomainError) as missing:
        tc.find(LISTED, "tasks.gone")
    assert missing.value.code == "command_not_found" and "tasks.next" in str(missing.value)


CONTEXT = {"attending": True, "coordinators": ["claude-code-coord"],
           "roles": {"knowledge-keeper": {"holder": {"worker_name": "claude-code-keeper"}}, "lab": {"holder": None}}}


@pytest.mark.parametrize("who,worker,allowed", [
    (["members"], WORKER, True),
    (["role:coordinator"], "claude-code-coord", True),
    (["role:coordinator"], WORKER, False),
    (["role:knowledge-keeper"], "claude-code-keeper", True),
    (["role:lab"], WORKER, False),
    ([WORKER], WORKER, True),
    (["admins"], WORKER, False),
])
def test_who_may_run_a_command(who, worker, allowed):
    ok, why = tc.may_run(who, worker, CONTEXT)
    assert ok is allowed and (ok or why.startswith("only "))
    if "admins" in who:
        assert "admins are people" in why


def test_the_program_line_is_the_codes_file_after_its_interpreter(tmp_path):
    (tmp_path / "tools").mkdir()
    for name in ("est.sh", "est.py", "est"):
        (tmp_path / "tools" / name).write_text("x")
    assert tc.program("repo:team/tools/tools/est.sh", str(tmp_path)) == ["bash", str(tmp_path / "tools/est.sh")]
    assert tc.program("repo:team/tools/tools/est.py", str(tmp_path)) == ["python3", str(tmp_path / "tools/est.py")]
    assert tc.program("repo:team/tools/tools/est", str(tmp_path)) == [str(tmp_path / "tools/est")]
    for code, refusal in [("repo:team/tools/tools", "command_code_folder"), ("https://x", "command_code_invalid")]:
        with pytest.raises(DomainError) as refused:
            tc.program(code, str(tmp_path))
        assert refused.value.code == refusal


# --- run-utility's part: pb do's variables and a masked result.json --------------------------------------------------

def _clone(tmp_path: Path, script: str) -> Path:
    clone = tmp_path / "tools-clone"
    (clone / "bin").mkdir(parents=True)
    (clone / "bin" / "est.sh").write_text(script)
    git = ["git", "-C", str(clone)]
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    subprocess.run([*git, "remote", "add", "origin", "https://github.com/team/tools.git"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "c"], check=True)
    return clone


SCRIPT = """#!/bin/bash
echo "project=$PB_PROJECT_REF item=${PB_ITEM_KEY:-none} contract=$PB_EXTENSION_CONTRACT"
echo "token=${tracker_token:-unset}"
printf '{"estimate": 3, "echo": "%s"}' "${tracker_token:-}" > "$PB_OUTPUT_DIR/result.json"
"""


def _run(tmp_path, clone, *, secrets, call):
    out = tmp_path / "out"
    out.mkdir()
    stdout, stderr = io.BytesIO(), io.BytesIO()
    code = ru.run_utility(
        utility_id="knowledge:record-utility:work/est", code="repo:team/tools/bin/est.sh", secrets=secrets,
        command=["bash", str(clone / "bin" / "est.sh")], call=call, clone=clone, cwd=clone, host_id="mint",
        environ={"PATH": "/usr/bin:/bin"}, stdout=stdout, stderr=stderr,
        extra_env={"PB_PROJECT_REF": PROJECT, "PB_ITEM_KEY": "W12", "PB_OUTPUT_DIR": str(out),
                   "PB_EXTENSION_CONTRACT": "pb-extension/1"},
        result_path=out / "result.json", label="pb do")
    return code, stdout.getvalue().decode(), stderr.getvalue().decode()


def test_a_command_with_secrets_gets_them_and_pb_dos_variables_and_its_result_is_masked(tmp_path):
    clone = _clone(tmp_path, SCRIPT.replace("tracker_token", "TRACKER_TOKEN"))
    asked = []

    def call(action, payload):
        asked.append(action)
        return {"secrets": {"TRACKER_TOKEN": SECRET}}

    code, out, err = _run(tmp_path, clone, secrets=["TRACKER_TOKEN"], call=call)
    assert code == 0 and asked == [ru.ISSUE], err
    assert f"project={PROJECT} item=W12 contract=pb-extension/1" in out
    assert "token=[secret]" in out and SECRET not in out
    assert 'result.json:\n{"estimate": 3, "echo": "[secret]"}' in out


def test_a_command_without_secrets_runs_its_pinned_code_without_asking_the_board(tmp_path):
    clone = _clone(tmp_path, SCRIPT)

    def call(action, payload):
        raise AssertionError("no approval is asked for a command that reads no secret")

    code, out, err = _run(tmp_path, clone, secrets=[], call=call)
    assert code == 0, err
    assert "token=unset" in out and 'result.json:\n{"estimate": 3, "echo": ""}' in out


def test_a_command_still_waits_for_its_approval(tmp_path):
    clone = _clone(tmp_path, SCRIPT)
    asked = []

    def call(action, payload):
        asked.append(action)
        if action == ru.ISSUE:
            raise DomainError("work_utility_secrets_not_approved", "not yet", status=409)
        return {}

    code, out, err = _run(tmp_path, clone, secrets=["TRACKER_TOKEN"], call=call)
    assert code == 3 and asked == [ru.ISSUE, ru.REQUEST] and err.startswith("pb do: waiting for a project admin")
    assert out == ""


def test_a_result_too_large_or_not_json_is_named_not_shown(tmp_path):
    big, bad = tmp_path / "big.json", tmp_path / "bad.json"
    big.write_bytes(b'"' + b"x" * (ru.RESULT_MAX_BYTES + 1) + b'"')
    bad.write_text("not json")
    for path, said in [(big, b"not shown"), (bad, b"not valid JSON")]:
        out = io.BytesIO()
        ru.show_result(path, {}, out)
        assert said in out.getvalue()
    out = io.BytesIO()
    ru.show_result(tmp_path / "absent.json", {}, out)
    assert out.getvalue() == b""


# --- the command end to end ------------------------------------------------------------------------------------------

def test_pb_do_looks_the_name_up_runs_it_and_notes_the_item(tmp_path, monkeypatch, capfdbinary):
    clone = _clone(tmp_path, SCRIPT)
    monkeypatch.chdir(clone)
    command = {"name": "tasks.estimate", "summary": "s", "inputs": "", "who": ["members"],
               "utility_id": "knowledge:record-utility:work/est", "code": "repo:team/tools/bin/est.sh",
               "secrets": [], "contract": "pb-extension/1"}
    channel = SimpleNamespace(profile_for=lambda ref: "p")
    monkeypatch.setattr(cli, "_identity", lambda args: SimpleNamespace(worker_name=WORKER))
    monkeypatch.setattr(cli, "resolve_host_config_path", lambda value: tmp_path / "relay.json")
    monkeypatch.setattr(cli.HostRelayConfig, "load",
                        staticmethod(lambda path: SimpleNamespace(field_root=tmp_path, host_id="mint",
                                                                  worker=lambda identity: channel)))
    monkeypatch.setattr(cli, "SharedFieldStore", lambda root: SimpleNamespace())
    monkeypatch.setattr(cli, "_resolve_project_ref", lambda *a, **k: PROJECT)
    monkeypatch.setattr(cli, "_team_commands", lambda *a, **k: {"commands": [command], "refused": []})
    monkeypatch.setattr(cli, "replace", lambda channel, **kw: channel)
    notes = []

    def invoke(args, *, action, object_ref, payload):
        if action == "project.plan.item":
            return {"operation": action, "object": {"identity_ref": "work:plan:node:x:w12:y", "revision": "4"}}
        notes.append(payload)
        return {"operation": action, "object": {}}

    monkeypatch.setattr(cli, "_coordinate_invoke", invoke)
    args = cli.build_parser().parse_args(["do", "tasks.estimate", "--item", "W12", "--", "--since", "x"])
    assert cli._do_command(args) == 0
    out = capfdbinary.readouterr().out.decode()
    assert f"project={PROJECT} item=W12 contract=pb-extension/1" in out and "result.json:" in out
    [note] = notes
    assert note["work_ref"] == "work:plan:node:x:w12:y" and note["expected_revision"] == 4
    assert note["text"].startswith("ran `pb do tasks.estimate`: done (")


def test_pb_do_refuses_an_unknown_name_and_a_command_its_who_excludes(tmp_path, monkeypatch, capfd):
    channel = SimpleNamespace(profile_for=lambda ref: "p")
    monkeypatch.setattr(cli, "_identity", lambda args: SimpleNamespace(worker_name=WORKER))
    monkeypatch.setattr(cli, "resolve_host_config_path", lambda value: tmp_path / "relay.json")
    monkeypatch.setattr(cli.HostRelayConfig, "load",
                        staticmethod(lambda path: SimpleNamespace(field_root=tmp_path, host_id="mint",
                                                                  worker=lambda identity: channel)))
    monkeypatch.setattr(cli, "SharedFieldStore", lambda root: SimpleNamespace())
    monkeypatch.setattr(cli, "_resolve_project_ref", lambda *a, **k: PROJECT)
    guarded = {"name": "tasks.close", "who": ["role:coordinator"], "code": "repo:team/tools/bin/est.sh",
               "utility_id": "u", "secrets": []}
    monkeypatch.setattr(cli, "_team_commands", lambda *a, **k: {"commands": [guarded], "refused": []})
    monkeypatch.setattr(cli, "_worker_project_context", lambda *a, **k: CONTEXT)
    assert cli._do_command(cli.build_parser().parse_args(["do", "tasks.gone"])) == 1
    assert "(command_not_found)" in capfd.readouterr().err
    assert cli._do_command(cli.build_parser().parse_args(["do", "tasks.close"])) == 1
    assert "only role:coordinator may run it. (command_not_allowed)" in capfd.readouterr().err


def test_pb_dos_options_may_follow_the_name_and_the_commands_arguments_follow_the_dashes():
    args = cli.build_parser().parse_args(["do", "tasks.x", "--item", "W1", "--clone=/c", "--", "--since", "y", "-v"])
    assert cli._do_split_options(args) == ["--since", "y", "-v"]
    assert (args.item, args.clone) == ("W1", "/c")
    early = cli.build_parser().parse_args(["do", "--item", "W2", "tasks.x"])
    assert cli._do_split_options(early) == [] and early.item == "W2"
    typo = cli.build_parser().parse_args(["do", "tasks.x", "--itme", "W1"])
    with pytest.raises(DomainError) as refused:
        cli._do_split_options(typo)
    assert refused.value.code == "command_arguments_invalid"


def test_a_wait_that_isnt_a_number_is_refused_not_a_traceback():
    args = cli.build_parser().parse_args(["do", "tasks.x", "--wait-seconds=abc"])
    with pytest.raises(DomainError) as refused:
        cli._do_split_options(args)
    assert refused.value.code == "command_arguments_invalid"


def test_a_value_is_masked_as_a_json_string_writes_it_too():
    from project_board.client.run_utility import secret_forms
    forms = secret_forms(['p"ss\\wörd'])
    assert b'p\\"ss\\\\w\\u00f6rd' in forms and 'p\\"ss\\\\wörd'.encode() in forms
