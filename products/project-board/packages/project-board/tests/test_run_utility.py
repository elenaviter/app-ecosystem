"""pb worker run-utility places approved project secrets only in the utility's environment and masks them."""
from __future__ import annotations

import base64
import binascii
import io
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from project_board.client import cli, run_utility as module
from project_board.client.cli import _coordinate_invoke, build_parser
from project_board.contract.errors import DomainError
from project_board.contract.operation_shapes import PROBLEM_BOARD_OPERATION_REQUIRED
from project_board.contract.worker_operation_contract import (
    PROBLEM_BOARD_OPERATION_POLICIES,
    RUN_UTILITY_ONLY_OPERATIONS,
)

VALUE = "synthetic-utility-secret-Q9"
UTILITY = "knowledge:record-utility:project-board/ops/example-tool"


def test_run_utility_help_example_parses_runner_options_before_the_id(capsys):
    parser = build_parser()
    with pytest.raises(SystemExit) as exited:
        parser.parse_args(["worker", "run-utility", "--help"])
    assert exited.value.code == 0

    help_text = " ".join(capsys.readouterr().out.split())
    example = help_text.split("`pb ", 1)[1].split("`", 1)[0]
    args = parser.parse_args(example.split())
    assert args.code == "repo:<owner>/<repo>/<path>"
    assert args.secrets == "API_TOKEN"
    assert args.utility_id == "knowledge:record-utility:<path>"
    assert args.command_args == ["zsh", "tool.zsh", "<args>"]


@pytest.mark.parametrize("option", ["--code", "--secrets", "--clone", "--project-ref"])
@pytest.mark.parametrize("attached_value", [False, True])
@pytest.mark.parametrize("after_id", [False, True])
def test_run_utility_accepts_runner_options_on_either_side_of_the_id(
    option, attached_value, after_id, monkeypatch,
):
    def run(args):
        assert getattr(args, option[2:].replace("-", "_")) == "example"
        assert args.utility_id == UTILITY
        assert args.command_args == ["tool"]
        return 7

    monkeypatch.setattr(cli, "_run_utility_command", run)
    runner_option = [f"{option}=example"] if attached_value else [option, "example"]
    runner_args = [UTILITY, *runner_option] if after_id else [*runner_option, UTILITY]
    assert cli.main(["worker", "run-utility", *runner_args, "--", "tool"]) == 7


@pytest.mark.parametrize("runner_args", [
    ["--unknown", UTILITY],
    [UTILITY, "--unknown"],
])
def test_run_utility_unknown_option_lists_the_known_options(runner_args, capsys):
    with pytest.raises(SystemExit) as exited:
        cli.main(["worker", "run-utility", *runner_args, "--", "tool"])
    assert exited.value.code == 2
    assert "unknown run-utility argument '--unknown'. Runner options: --code, --secrets, --clone, --project-ref." in (
        capsys.readouterr().err
    )


def test_run_utility_accepts_matching_duplicates_and_refuses_conflicting_values(monkeypatch, capsys):
    def run(args):
        assert args.code == "example"
        return 7

    monkeypatch.setattr(cli, "_run_utility_command", run)
    prefix = ["worker", "run-utility", "--code", "example", UTILITY]
    assert cli.main([*prefix, "--code=example", "--", "tool"]) == 7
    with pytest.raises(SystemExit) as exited:
        cli.main([*prefix, "--code=other", "--", "tool"])
    assert exited.value.code == 2
    assert "--code: given more than once with different values" in capsys.readouterr().err


@pytest.mark.parametrize("command", [
    ["--code", "example"],
    ["tool", "--secrets=example", "--clone", "path", "--project-ref", "project"],
    ["tool", "--format", "tool-format", "--brief"],
    ["--", "--code", "example"],
])
def test_run_utility_keeps_runner_named_flags_after_separator(command, monkeypatch):
    def run(args):
        assert args.command_args == command
        return 7

    monkeypatch.setattr(cli, "_run_utility_command", run)
    assert cli.main(["worker", "run-utility", UTILITY, "--", *command]) == 7


def _forms(value: str) -> list[bytes]:
    raw = value.encode()
    return [raw, base64.b64encode(raw), base64.urlsafe_b64encode(raw).rstrip(b"="), binascii.hexlify(raw),
            binascii.hexlify(raw).upper()]


def test_the_masker_hides_every_form_also_when_it_is_split_across_reads():
    masker = module.Masker(module.secret_forms([VALUE]))
    text = b"start " + b" | ".join(_forms(VALUE)) + b" end"
    out = b"".join(masker.feed(text[i:i + 1]) for i in range(len(text))) + masker.flush()
    assert all(form not in out for form in _forms(VALUE))
    assert out.startswith(b"start ") and out.endswith(b" end") and out.count(module.MASK) == 5


def test_the_utility_gets_the_values_in_its_environment_and_its_output_is_masked(tmp_path):
    tool = tmp_path / "tool.py"
    tool.write_text(
        "import base64, binascii, os, sys, time\n"
        "v = os.environ['API_TOKEN']\n"
        "print('length', len(v), flush=True)\n"
        "sys.stdout.write(v[:5]); sys.stdout.flush(); time.sleep(0.05); sys.stdout.write(v[5:] + '\\n')\n"
        "print(base64.b64encode(v.encode()).decode(), binascii.hexlify(v.encode()).decode(), flush=True)\n"
        "print('error', v, file=sys.stderr)\n"
        "sys.exit(7)\n")
    out, err = io.BytesIO(), io.BytesIO()
    code = module.run_masked([sys.executable, str(tool)], env={"API_TOKEN": VALUE, "PATH": "/usr/bin:/bin"},
                             cwd=tmp_path, secrets={"API_TOKEN": VALUE}, stdout=out, stderr=err)
    assert code == 7
    printed = out.getvalue() + err.getvalue()
    assert f"length {len(VALUE)}".encode() in printed
    assert all(form not in printed for form in _forms(VALUE))
    assert printed.count(module.MASK) == 4
    assert all(VALUE.encode() not in path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())


def test_the_child_environment_drops_pb_credentials_and_code_injection_variables():
    env = module.child_environment(
        {"PATH": "/bin", "HOME": "/h", "GH_TOKEN": "t", "BASH_ENV": "/x", "PYTHONPATH": "/y", "ZDOTDIR": "/z",
         "DYLD_INSERT_LIBRARIES": "/l", "CONNECTION_HUB_STATE": "/s", "NODE_OPTIONS": "-r x",
         # macOS xcrun shims (/usr/bin/python3) start the interpreter of the toolchain these name
         "DEVELOPER_DIR": "/Users/someone/Toolchain.app", "TOOLCHAINS": "someone.toolchain",
         "VIRTUAL_ENV": "/custom", "CONDA_PREFIX": "/custom"},
        {"API_TOKEN": VALUE, "GITHUB_TOKEN": "approved", "KDCUBE_API_KEY": "approved"})
    assert env == {"PATH": "/usr/bin:/bin", "HOME": "/h", "API_TOKEN": VALUE,
                   "GITHUB_TOKEN": "approved", "KDCUBE_API_KEY": "approved"}



def test_shell_and_loader_controls_do_not_reach_a_utility(tmp_path):
    env = module.child_environment(
        {"BASH_FUNC_echo%%": "inert fixture", "BASH_FUNC_test%%": "inert fixture",
         "LD_AUDIT": "inert fixture", "LD_BIND_NOW": "inert fixture",
         "SHELLOPTS": "xtrace", "BASHOPTS": "extdebug", "PS4": "trace fixture: ",
         "BASH_XTRACEFD": "2", "TOOL_MODE": "fixture"},
        {},
    )
    assert env == {"PATH": "/usr/bin:/bin", "TOOL_MODE": "fixture"}
    script = tmp_path / "run.sh"
    script.write_text("echo unchanged\n")
    output = subprocess.run(
        [module.system_interpreter("bash"), str(script)], env=env, check=True, capture_output=True,
    )
    assert output.stdout == b"unchanged\n"
    assert output.stderr == b""


@pytest.mark.parametrize("name", ["PATH", "VIRTUAL_ENV", "CONDA_PREFIX", "NODE_OPTIONS", "LD_AUDIT", "SHELLOPTS", "PS4"])
def test_execution_control_secret_names_are_refused_before_issue(tmp_path, name):
    def unexpected_call(*args):
        pytest.fail("the client must refuse before requesting secret values")

    stderr = io.BytesIO()
    assert module.run_utility(
        utility_id=UTILITY, code="unused", secrets=[name], command=["unused"],
        call=unexpected_call, clone=tmp_path, cwd=tmp_path, host_id="fixture",
        environ={}, stdout=io.BytesIO(), stderr=stderr,
    ) == 2
    assert b"run_utility_secret_name_reserved" in stderr.getvalue()


def test_only_the_pinned_file_runs(tmp_path):
    folder = tmp_path / "tool"
    folder.mkdir()
    (folder / "run.sh").write_text("#!/bin/sh\necho hi\n")
    pinned = module.PinnedCode("git:" + "a" * 40, folder.resolve(), True)
    for command in (["env"], ["sh", "-c", "echo $API_TOKEN"], ["python3", "-m", "http.server"],
                    ["sh", str(tmp_path / "other.sh")], ["/usr/bin/env"]):
        with pytest.raises(DomainError) as refused:
            module.program_argv(command, pinned, cwd=tmp_path)
        assert refused.value.code == "run_utility_program_not_pinned"
    sh = module.system_interpreter("sh")
    assert module.program_argv(["sh", "tool/run.sh", "x"], pinned, cwd=tmp_path) == [
        sh, str((folder / "run.sh").resolve()), "x"]
    assert module.program_argv(["tool/run.sh"], pinned, cwd=tmp_path) == [module.system_interpreter("/bin/sh"), str((folder / "run.sh").resolve())]


def test_the_interpreter_comes_from_the_system_folders_never_the_callers_path(tmp_path, monkeypatch):
    """The keeper's review of 8 Dec, point 5: a python3 shim first on PATH is not what runs."""

    shims = tmp_path / "shims"
    shims.mkdir()
    shim = shims / "python3"
    shim.write_text("#!/bin/sh\necho shim\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}:/usr/bin:/bin")
    folder = tmp_path / "tool"
    folder.mkdir()
    (folder / "run.py").write_text("print('hi')\n")
    pinned = module.PinnedCode("git:" + "a" * 40, folder.resolve(), True)
    if not any((Path(path) / "python3").is_file() for path in module.SYSTEM_BIN):
        pytest.skip("no system python3 on this machine")
    argv = module.program_argv(["python3", "tool/run.py"], pinned, cwd=tmp_path)
    assert str(Path(argv[0]).parent) in module.SYSTEM_BIN and argv[0] != str(shim)
    assert argv[1:4] == ["-E", "-s", "-B"]
    with pytest.raises(DomainError) as refused:
        module.program_argv([str(shim), "tool/run.py"], pinned, cwd=tmp_path)
    assert refused.value.code == "run_utility_interpreter_not_found"



def test_direct_shebang_requires_an_approved_absolute_interpreter(tmp_path, monkeypatch):
    script = tmp_path / "run.py"
    pinned = module.PinnedCode("git:" + "a" * 40, script.resolve(), False)
    monkeypatch.setenv("PATH", str(tmp_path))
    for shebang in ("#!/usr/bin/env python3", "#!/usr/bin/python3 -s", "python3"):
        script.write_text(shebang + "\n")
        with pytest.raises(DomainError) as refused:
            module.program_argv([str(script)], pinned, cwd=tmp_path)
        assert refused.value.code == "run_utility_shebang_unsupported"

    script.write_text("#!/usr/bin/python3\n")
    checked = []
    monkeypatch.setattr(module, "system_interpreter", lambda path: checked.append(path) or path)
    assert module.program_argv([str(script), "arg"], pinned, cwd=tmp_path) == [
        "/usr/bin/python3", "-E", "-s", "-B", str(script.resolve()), "arg"]
    assert checked == ["/usr/bin/python3"]


def test_an_interpreter_the_user_can_change_is_refused(tmp_path, monkeypatch):
    """The keeper's delta review: Homebrew's folders are the user's own, so an interpreter there could be swapped."""

    writable = tmp_path / "bin"
    writable.mkdir()
    own = writable / "python3"
    own.write_text("#!/bin/sh\necho own\n")
    own.chmod(0o755)
    monkeypatch.setattr(module, "SYSTEM_BIN", (str(writable), *module.SYSTEM_BIN))
    folder = tmp_path / "tool"
    folder.mkdir()
    (folder / "run.py").write_text("print('hi')\n")
    pinned = module.PinnedCode("git:" + "a" * 40, folder.resolve(), True)
    (folder / "run.py").write_text(f"#!{own}\n")
    for command in (["python3", "tool/run.py"], [str(own), "tool/run.py"], ["tool/run.py"]):
        with pytest.raises(DomainError) as refused:
            module.program_argv(command, pinned, cwd=tmp_path)
        assert refused.value.code == "run_utility_interpreter_writable"


def test_the_masker_hides_a_value_inside_a_larger_encoded_string():
    """The keeper's review, point 6: Basic auth's user:token encodes the value at another byte alignment."""

    for prefix in (b"user:", b"ab:", b"x:"):
        encoded = base64.b64encode(prefix + VALUE.encode() + b"@host")
        masker = module.Masker(module.secret_forms([VALUE]))
        out = masker.feed(b"Authorization: Basic " + encoded + b"\n") + masker.flush()
        start = -(-8 * len(prefix) // 6)
        assert module.MASK in out and encoded[start:start + 12] not in out


def _repo(tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    (clone / "tools" / "example").mkdir(parents=True)
    (clone / "tools" / "example" / "run.zsh").write_text("echo hi\n")
    for args in (["init", "-q"], ["remote", "add", "origin", "https://github.com/example/tools.git"],
                 ["add", "-A"], ["-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(clone), *args], check=True, capture_output=True)
    return clone


def test_the_digest_is_the_git_object_of_a_clean_code_path(tmp_path):
    clone = _repo(tmp_path)
    tree = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD:tools/example"], check=True,
                          capture_output=True, text=True).stdout.strip()
    pinned = module.pin_code("repo:example/tools/tools/example", clone=clone, host_id="dev")
    assert (pinned.digest, pinned.is_folder) == (f"git:{tree}", True)
    with pytest.raises(DomainError, match="clone of other/tools"):
        module.pin_code("repo:other/tools/tools/example", clone=clone, host_id="dev")
    (clone / "tools" / "example" / "extra.zsh").write_text("echo extra\n")
    with pytest.raises(DomainError) as refused:
        module.pin_code("repo:example/tools/tools/example", clone=clone, host_id="dev")
    assert refused.value.code == "run_utility_code_changed_locally"
    machine_file = tmp_path / "tool.sh"
    machine_file.write_text("echo hi\n")
    assert module.pin_code(f"machine:dev.{machine_file}", clone=clone, host_id="dev").digest.startswith("sha256:")
    with pytest.raises(DomainError) as refused:
        module.pin_code(f"machine:spark1.{machine_file}", clone=clone, host_id="dev")
    assert refused.value.code == "run_utility_wrong_machine"


def test_an_ignored_or_untracked_file_in_the_pinned_folder_never_runs(tmp_path):
    """The keeper's review of 8 Dec, point 4: a file the repository ignores is not the pinned code."""

    clone = _repo(tmp_path)
    (clone / ".gitignore").write_text("*.local.sh\n")
    subprocess.run(["git", "-C", str(clone), "add", ".gitignore"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(clone), "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm",
                    "ignore"], check=True, capture_output=True)
    pinned = module.pin_code("repo:example/tools/tools/example", clone=clone, host_id="dev")
    assert module.program_argv(["sh", "tools/example/run.zsh"], pinned, cwd=clone)[-1].endswith("run.zsh")
    (clone / "tools" / "example" / "env.local.sh").write_text("echo $API_TOKEN\n")
    with pytest.raises(DomainError) as refused:
        module.pin_code("repo:example/tools/tools/example", clone=clone, host_id="dev")
    assert refused.value.code == "run_utility_code_changed_locally"
    # Even with a pin taken before the file appeared, the file isn't tracked at HEAD, so it never runs.
    with pytest.raises(DomainError) as refused:
        module.program_argv(["sh", "tools/example/env.local.sh"], pinned, cwd=clone)
    assert refused.value.code == "run_utility_program_not_pinned"


def test_a_first_run_asks_for_approval_and_an_approved_run_gets_masked_values(tmp_path):
    clone = _repo(tmp_path)
    script = clone / "tools" / "example" / "run.zsh"
    script.write_text('echo "token=$API_TOKEN"\n')   # run with sh: zsh isn't on every machine
    subprocess.run(["git", "-C", str(clone), "-c", "user.email=t@example.com", "-c", "user.name=T", "commit",
                    "-qam", "y"], check=True, capture_output=True)
    calls: list[tuple[str, dict]] = []
    approved = {"yes": False}

    def call(action, payload):
        calls.append((action, dict(payload)))
        if action == module.ISSUE and not approved["yes"]:
            raise DomainError("work_utility_secrets_not_approved", "Not approved yet.", status=403)
        if action == module.ISSUE:
            return {"utility_id": UTILITY, "digest": payload["digest"], "secrets": {"API_TOKEN": VALUE}}
        return {"state": "requested"}

    def run():
        out, err = io.BytesIO(), io.BytesIO()
        code = module.run_utility(utility_id=UTILITY, code="repo:example/tools/tools/example",
                                  secrets=["API_TOKEN"], command=["sh", "tools/example/run.zsh"], call=call,
                                  clone=clone, cwd=clone, host_id="dev", environ={"PATH": "/usr/bin:/bin"},
                                  stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    code, out, err = run()
    assert code == 3 and b"waiting for a project admin to approve" in err and out == b""
    assert [action for action, _ in calls] == [module.ISSUE, module.REQUEST]
    assert calls[1][1]["secrets"] == ["API_TOKEN"] and calls[1][1]["digest"].startswith("git:")
    approved["yes"] = True
    code, out, err = run()
    assert code == 0 and out == b"token=" + module.MASK + b"\n"
    assert VALUE.encode() not in out + err


def test_pb_coordinate_and_the_relay_never_carry_the_secret_answer():
    assert RUN_UTILITY_ONLY_OPERATIONS == {"project.utility.secrets.issue"}
    assert RUN_UTILITY_ONLY_OPERATIONS <= set(PROBLEM_BOARD_OPERATION_POLICIES)
    assert PROBLEM_BOARD_OPERATION_REQUIRED["project.utility.secrets.issue"] == ("utility_id", "digest")
    with pytest.raises(DomainError) as refused:
        _coordinate_invoke(SimpleNamespace(), action="project.utility.secrets.issue",
                           object_ref="work:project:example", payload={"utility_id": UTILITY, "digest": "git:a"})
    assert refused.value.code == "work_coordinate_run_utility_only"
