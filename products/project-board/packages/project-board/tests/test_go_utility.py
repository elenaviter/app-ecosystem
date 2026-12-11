from __future__ import annotations

import io
import os
import shutil
import statistics
import subprocess
import time
from pathlib import Path

import pytest

from project_board.client import go_utility, run_utility
from project_board.contract.errors import DomainError


def git(clone, *argv):
    return subprocess.check_output(
        ["git", "-C", str(clone), "-c", "user.name=Utility Test", "-c",
         "user.email=utility-test@example.com", *argv], text=True,
    ).strip()


def commit(clone):
    git(clone, "add", "utility")
    git(clone, "commit", "-qm", "snapshot")
    return git(clone, "rev-parse", "HEAD")


def test_a_recorded_go_utility_builds_caches_and_rebuilds(tmp_path, monkeypatch):
    compiler = shutil.which("go")
    if compiler is None:
        pytest.skip("install Go to exercise real utility compilation")
    # The user's Go installation is on PATH, outside any system search folder.
    monkeypatch.setattr(go_utility, "GO_DIRS", ())
    monkeypatch.setenv("PATH", os.pathsep.join((str(Path(compiler).parent), os.environ["PATH"])))
    clone = tmp_path / "clone"
    module = clone / "utility"
    module.mkdir(parents=True)
    git(clone, "init", "-q")
    git(clone, "remote", "add", "origin", "https://example.com/team/tools.git")
    (module / "go.mod").write_text("module example.com/utility\n\ngo 1.22\n")
    main = module / "main.go"
    main.write_text('package main\nimport "fmt"\nfunc main(){fmt.Println("first")}\n')
    first = commit(clone)
    code = "repo:team/tools/utility"
    cache = tmp_path / "cache"

    def resolve(revision):
        record = go_utility.go_record({"go": {"commit": revision, "package": "."}})
        return go_utility.go_program(code, record, clone, with_secrets=False, cache=cache)

    commands = []
    run = subprocess.run

    def track(argv, *args, **kwargs):
        if Path(argv[0]).name == "go":
            commands.append(tuple(argv[1:]))
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(go_utility.subprocess, "run", track)
    started = time.monotonic()
    executable, digest, hit = resolve(first)
    assert not hit
    assert subprocess.check_output([executable], text=True) == "first\n"
    cold = time.monotonic() - started
    cached = []
    direct = []
    for _ in range(5):
        started = time.monotonic()
        assert resolve(first) == (executable, digest, True)
        subprocess.check_output([executable])
        cached.append(time.monotonic() - started)
        started = time.monotonic()
        subprocess.check_output([executable])
        direct.append(time.monotonic() - started)
    print(f"Go utility cold run: {cold * 1000:.1f} ms; cached median: {statistics.median(cached) * 1000:.1f} ms; "
          f"binary median: {statistics.median(direct) * 1000:.1f} ms; "
          f"overhead: {(statistics.median(cached) - statistics.median(direct)) * 1000:.1f} ms")

    assert [command[0] for command in commands] == ["env", "build"]

    main.write_text('package main\nimport "fmt"\nfunc main(){fmt.Println("second")}\n')
    assert resolve(first) == (executable, digest, True)
    second = commit(clone)
    new_executable, new_digest, hit = resolve(second)
    assert (new_executable, new_digest) != (executable, digest)
    assert not hit
    assert [command[0] for command in commands] == ["env", "build", "build"]
    assert subprocess.check_output([new_executable], text=True) == "second\n"
    assert resolve(second) == (new_executable, new_digest, True)

    build = go_utility.go_program
    monkeypatch.setattr(go_utility, "go_program", lambda *args, **kwargs: build(*args, **kwargs, cache=cache))
    stdout, stderr = io.BytesIO(), io.BytesIO()
    result = run_utility.run_utility(
        utility_id="knowledge:record-utility:example", code=code, secrets=[], command=[],
        call=lambda *_: pytest.fail("a Go utility without secrets needs no secret approval"),
        clone=clone, cwd=tmp_path, host_id="", environ={}, stdout=stdout, stderr=stderr,
        go={"commit": second},
    )
    assert result == 0 and stdout.getvalue() == b"second\n"
    assert b"cache hit" in stderr.getvalue()

    monkeypatch.setattr(go_utility, "go_program", build)
    with pytest.raises(DomainError) as refused:
        build(code, {"commit": first}, clone, with_secrets=True, cache=cache)
    assert refused.value.code == "run_utility_go_toolchain_unavailable"

    monkeypatch.setattr(go_utility.shutil, "which", lambda *_args, **_kwargs: None)
    with pytest.raises(DomainError) as refused:
        resolve(first)
    assert refused.value.code == "run_utility_go_toolchain_unavailable"


def test_an_unrecorded_go_package_is_refused():
    with pytest.raises(DomainError) as refused:
        go_utility.go_record({"code": "repo:team/tools/utility"})
    assert refused.value.code == "run_utility_go_unrecorded"


@pytest.mark.parametrize("line", ["go 1.24", "go 1.22\ntoolchain go1.24.0"])
def test_a_module_needing_a_newer_toolchain_has_a_named_refusal(line):
    with pytest.raises(DomainError) as refused:
        go_utility._check_toolchain(line, "go1.23.1")
    assert refused.value.code == "run_utility_go_toolchain_unavailable"
    assert "installed: go1.23.1" in str(refused.value)
