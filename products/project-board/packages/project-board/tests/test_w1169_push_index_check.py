"""W1169: pb worker push refuses a push whose touched project's PM Center index is stale.

The operator, 6 Dec 2026 about 01:20Z (verbatim on W1169): "GA constantl yfailed (something abot indexing. whats
that indexing is about there even?)". The repository's knowledge-index-check failed about 14 times from 4 to 6 Dec,
each time because an agent pushed a project's changed data without its regenerated index, and each failure mailed
the operator. pb now runs the same check before pushing, read-only, only for the projects the pushed commits touch.
"""

from __future__ import annotations

import logging
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

from project_board.client import cli
from project_board.client.push_index_check import stale_projects
from test_workspace_report import _git, _remote

PKG = "src/pkg@1-0"


def _commit(repo: Path, message: str) -> None:
    _git("add", "-A", cwd=repo)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", message, cwd=repo)


def _repository(tmp_path: Path, *, with_package: bool = True) -> Path:
    """A clone of a bare remote, holding a PM Center package and two projects with committed indexes."""

    remote = _remote(tmp_path / "remotes", "apps")
    clone = tmp_path / "clone"
    _git("clone", "-q", str(remote), str(clone), cwd=tmp_path)
    if with_package:
        (clone / PKG / "knowledge" / "hooks").mkdir(parents=True)
        (clone / PKG / "knowledge" / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
        (clone / PKG / "data" / "wiki").mkdir(parents=True)
        (clone / PKG / "data" / "wiki" / "start.md").write_text("start\n")
    for name in ("alpha", "beta"):
        data = clone / "projects" / name / "data"
        (data / "index").mkdir(parents=True)
        (data / "project.yaml").write_text(f"name: {name}\n")
        (data / "index" / "manifest.json").write_text("{}\n")
        (data / "wiki").mkdir()
        (data / "wiki" / "page.md").write_text("page\n")
    _commit(clone, "base")
    _git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=clone)
    _git("checkout", "-q", "-b", "work/change", cwd=clone)
    return clone


def _program(tmp_path: Path, *, answer: str = "stale") -> tuple[Path, Path]:
    """A stand-in for `knowledge`: it records each call and answers by the project's STALE marker in the tree it
    is run on (so it proves the pushed tree is what is read), or with ``answer`` for the whole run."""

    log = tmp_path / "calls.log"
    script = tmp_path / "knowledge"
    script.write_text(
        "#!/bin/sh\n"
        f'echo "$PWD $*" >> "{log}"\n'
        'root=$5\n'
        f'case "{answer}" in\n'
        '  package) echo \'{"code":"core_index_stale","files":[],"reason":"package"}\'; exit 1 ;;\n'
        "esac\n"
        'if [ -f "$root/data/STALE" ]; then\n'
        '  echo \'{"code":"core_index_stale","files":["data/STALE"],"reason":"stale"}\'; exit 1\n'
        "fi\n"
        "echo '{\"state\":\"current\"}'\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log


def _git_out(repo: Path):
    def run(*command: str) -> str:
        found = subprocess.run(["git", *command], cwd=str(repo), capture_output=True, text=True, check=False)
        return found.stdout.strip() if found.returncode == 0 else ""
    return run


def _calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def test_a_change_to_a_project_without_its_index_is_named_with_the_fix(tmp_path):
    clone = _repository(tmp_path)
    program, log = _program(tmp_path)
    (clone / "projects" / "alpha" / "data" / "STALE").write_text("changed\n")
    _commit(clone, "alpha changed, index not regenerated")

    stale = stale_projects(["origin", "work/change"], "origin", _git_out(clone), program=str(program))

    assert stale == [{"project": "projects/alpha", "package": PKG, "files": "data/STALE",
                      "fix": f"{program} index-update --package {PKG} --project-root projects/alpha"}]
    assert len(_calls(log)) == 1 and "--project-root projects/alpha" in _calls(log)[0]  # beta is untouched


def test_a_push_with_current_indexes_passes(tmp_path):
    clone = _repository(tmp_path)
    program, log = _program(tmp_path)
    (clone / "projects" / "alpha" / "data" / "wiki" / "page.md").write_text("edited\n")
    _commit(clone, "alpha edited with its index")

    assert stale_projects(["origin", "work/change"], "origin", _git_out(clone), program=str(program)) == []
    assert len(_calls(log)) == 1


def test_a_repository_without_a_pm_center_package_runs_no_check(tmp_path):
    clone = _repository(tmp_path, with_package=False)
    program, log = _program(tmp_path)
    (clone / "projects" / "alpha" / "data" / "STALE").write_text("changed\n")
    _commit(clone, "no package here")

    assert stale_projects(["origin", "work/change"], "origin", _git_out(clone), program=str(program)) == []
    assert _calls(log) == []


def test_commits_that_touch_no_project_data_run_no_check(tmp_path):
    clone = _repository(tmp_path)
    program, log = _program(tmp_path)
    (clone / "README.md").write_text("readme\n")
    (clone / "projects" / "alpha" / "data" / "index" / "manifest.json").write_text('{"regenerated": true}\n')
    _commit(clone, "a readme and an index only")

    assert stale_projects(["origin", "work/change"], "origin", _git_out(clone), program=str(program)) == []
    assert _calls(log) == []


def test_a_change_to_the_package_checks_every_project(tmp_path):
    clone = _repository(tmp_path)
    program, log = _program(tmp_path)
    (clone / PKG / "data" / "wiki" / "start.md").write_text("start, changed\n")
    _commit(clone, "the package changed")

    stale_projects(["origin", "work/change"], "origin", _git_out(clone), program=str(program))

    assert sorted(call.split("--project-root ")[1] for call in _calls(log)) == ["projects/alpha", "projects/beta"]


def test_the_pushed_commit_is_read_not_the_working_tree(tmp_path):
    clone = _repository(tmp_path)
    program, log = _program(tmp_path)
    (clone / "projects" / "alpha" / "data" / "wiki" / "page.md").write_text("edited\n")
    _commit(clone, "alpha edited with its index")
    (clone / "projects" / "alpha" / "data" / "STALE").write_text("uncommitted\n")  # not pushed

    assert stale_projects(["origin", "work/change"], "origin", _git_out(clone), program=str(program)) == []
    assert str(clone) not in _calls(log)[0].split(" ")[0]  # run in a scratch copy of the pushed tree


def test_a_named_refspec_is_what_is_checked(tmp_path):
    clone = _repository(tmp_path)
    program, _ = _program(tmp_path)
    (clone / "projects" / "beta" / "data" / "STALE").write_text("changed\n")
    _commit(clone, "beta stale")

    stale = stale_projects(["origin", "HEAD:refs/heads/elsewhere"], "origin", _git_out(clone), program=str(program))

    assert [entry["project"] for entry in stale] == ["projects/beta"]


def test_an_answer_other_than_stale_is_logged_and_the_push_goes_on(tmp_path, caplog):
    clone = _repository(tmp_path)
    program, _ = _program(tmp_path, answer="package")
    (clone / "projects" / "alpha" / "data" / "wiki" / "page.md").write_text("edited\n")
    _commit(clone, "alpha edited")

    with caplog.at_level(logging.WARNING, logger="project_board.client.push_index_check"):
        assert stale_projects(["origin", "work/change"], "origin", _git_out(clone), program=str(program)) == []

    assert "code=work_push_index_unchecked step=check project=projects/alpha answer=core_index_stale reason=package" in caplog.text


def test_without_the_program_the_push_goes_on_and_says_so(tmp_path, caplog):
    clone = _repository(tmp_path)
    (clone / "projects" / "alpha" / "data" / "STALE").write_text("changed\n")
    _commit(clone, "alpha stale")

    with caplog.at_level(logging.WARNING, logger="project_board.client.push_index_check"):
        assert stale_projects(["origin", "work/change"], "origin", _git_out(clone), program="") == []

    assert "code=work_push_index_unchecked step=program projects=projects/alpha reason=no_program" in caplog.text


def test_pb_worker_push_refuses_a_stale_index_with_one_sentence_and_pushes_nothing(tmp_path, monkeypatch, capsys, caplog):
    clone = _repository(tmp_path)
    program, _ = _program(tmp_path)
    (clone / "projects" / "alpha" / "data" / "STALE").write_text("changed\n")
    _commit(clone, "alpha stale")
    remote = _git_out(clone)("remote", "get-url", "origin")
    _git("remote", "set-url", "--push", "origin", "https://127.0.0.1:9/example-org/apps.git", cwd=clone)
    monkeypatch.setattr(cli, "_card_push_refusal", lambda *a, **k: "")
    monkeypatch.setenv("PM_CENTER_KNOWLEDGE", str(program))
    monkeypatch.chdir(clone)

    with caplog.at_level(logging.WARNING):
        exit_code = cli._push_command(SimpleNamespace(git_args=["--", "origin", "work/change"]))  # noqa: SLF001

    said = capsys.readouterr().err
    assert exit_code == 2
    assert "projects/alpha's PM Center index is older than its changes: run" in said
    assert f"{program} index-update --package {PKG} --project-root projects/alpha" in said
    assert "nothing was pushed (work_push_index_stale)" in said
    assert "code=work_push_index_stale" in caplog.text
    assert _git_out(Path(remote))("rev-parse", "--verify", "-q", "refs/heads/work/change") == ""
