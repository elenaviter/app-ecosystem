"""W1165 4b: the index step for places a project keeps on this machine (``project_board.client.machine_index``)."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from pathlib import Path

from project_board.client import machine_index as mi


class FakeProgram:
    """Answers index-check and index-update as the knowledge program prints them: one JSON line, exit 1 on a refusal."""

    def __init__(self, check: dict, update: dict | None = None, *, timeout: bool = False):
        self.check, self.update, self.timeout = check, update or {"state": "updated"}, timeout
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if self.timeout:
            raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))
        answer = self.check if args[1] == "index-check" else self.update
        status = 1 if answer.get("code") else 0
        return subprocess.CompletedProcess(args, status, stdout=json.dumps(answer) + "\n", stderr="")


STALE = {"code": "core_index_stale", "reason": "stale"}


def _git_tree(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def test_a_current_plain_folder_is_only_checked(tmp_path, caplog):
    run = FakeProgram({"state": "current"})
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    place = mi.MachinePlace("content", tmp_path / "project")
    place.folder.mkdir()
    code = mi.index_place(place, program="knowledge", package_root="/pkg", hash_cache=tmp_path / "c.json",
                          project_ref="p", run=run)
    assert code == "current"
    assert run.calls == [["knowledge", "index-check", "--package", "/pkg", "--project-root", str(place.folder),
                          "--hash-cache", str(tmp_path / "c.json")]]
    assert "outcome=current code=- step=index project=p place=content folder=plain" in caplog.text


def test_a_stale_plain_folder_is_reindexed_and_a_builtins_origin_uses_its_origin(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    origin = tmp_path / "guide"
    origin.mkdir()
    run = FakeProgram(STALE)
    code = mi.index_place(mi.MachinePlace("builtins", origin), program="knowledge", package_root="/pkg",
                          hash_cache=tmp_path / "c.json", run=run)
    assert code == "updated"
    assert run.calls == [
        ["knowledge", "index-check", "--package", "/pkg", "--builtins", "--origin", str(origin)],
        ["knowledge", "index-update", "--package", "/pkg", "--builtins", "--origin", str(origin)],
    ]
    assert "outcome=updated" in caplog.text and str(origin) not in caplog.text   # the place's kind, never its path


def test_a_stale_git_working_tree_is_never_rewritten(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    tree = _git_tree(tmp_path / "project")
    run = FakeProgram(STALE)
    assert mi.index_place(mi.MachinePlace("content", tree), program="k", package_root="/pkg", run=run) == "stale_in_git"
    assert [call[1] for call in run.calls] == ["index-check"]
    assert "outcome=refused code=stale_in_git step=index project=- place=content folder=git" in caplog.text


def test_another_refusal_is_reported_with_its_code_and_nothing_is_written(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    (tmp_path / "p").mkdir()
    run = FakeProgram({"code": "index_busy"})
    assert mi.index_place(mi.MachinePlace("content", tmp_path / "p"), program="k", package_root="/pkg",
                          run=run) == "index_busy"
    assert len(run.calls) == 1
    assert "outcome=refused code=index_busy" in caplog.text
    unreadable = FakeProgram({})
    unreadable.check = {"state": "unknown"}
    assert mi.index_place(mi.MachinePlace("content", tmp_path / "p"), program="k", package_root="/pkg",
                          run=unreadable) == "index_check_failed"


def test_a_program_that_hangs_or_fails_is_logged(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    (tmp_path / "p").mkdir()
    place = mi.MachinePlace("content", tmp_path / "p")
    assert mi.index_place(place, program="k", package_root="/pkg", run=FakeProgram({}, timeout=True)) == "index_timeout"

    def broken(args, **kwargs):
        raise OSError("gone")

    assert mi.index_place(place, program="k", package_root="/pkg", run=broken) == "index_program_failed"
    assert "code=index_timeout" in caplog.text and "code=index_program_failed" in caplog.text


def test_places_are_indexed_in_turn_each_with_its_own_hash_cache(tmp_path):
    run = FakeProgram({"state": "current"})
    for name in ("p", "g"):
        (tmp_path / name).mkdir()
    places = [mi.MachinePlace("content", tmp_path / "p"), mi.MachinePlace("builtins", tmp_path / "g")]
    codes = asyncio.run(mi.index_places(places, program="k", package_root="/pkg", cache_root=tmp_path / "cache",
                                        run=run))
    assert codes == {"content": "current", "builtins": "current"}
    assert str(tmp_path / "cache" / "content-hashes.json") in run.calls[0]


def test_this_machine_names_itself_to_the_writer_only_where_it_reads_a_guide(tmp_path):
    # W1162: index-update checks a project's links into a guide kept on a machine only on that machine, so the resident
    # passes its host id there. index-check reads no guide, and a guide's own index names no other machine.
    project = tmp_path / "project"
    project.mkdir()
    run = FakeProgram(STALE)
    assert mi.index_place(mi.MachinePlace("content", project), program="knowledge", package_root="/pkg",
                          host="host-1", run=run) == "updated"
    assert run.calls == [
        ["knowledge", "index-check", "--package", "/pkg", "--project-root", str(project)],
        ["knowledge", "index-update", "--package", "/pkg", "--project-root", str(project), "--host", "host-1"],
    ]
    origin = tmp_path / "guide"
    origin.mkdir()
    run = FakeProgram(STALE)
    mi.index_place(mi.MachinePlace("builtins", origin), program="knowledge", package_root="/pkg", host="host-1", run=run)
    assert all("--host" not in call for call in run.calls)
    run = FakeProgram(STALE)
    mi.index_place(mi.MachinePlace("content", project), program="knowledge", package_root="/pkg", run=run)
    assert all("--host" not in call for call in run.calls)   # an older program is never sent the flag


def test_with_its_own_index_folder_the_serving_machine_builds_even_a_git_tree_and_writes_only_there(tmp_path, caplog):
    # W1165: a content folder, plain or a git working tree, is only read; the index is built in the resident's own
    # folder (index-update --index-out) when the current generation reads stale, and only then.
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    out = tmp_path / "state" / "index" / "content"
    for folder in (tmp_path / "plain", _git_tree(tmp_path / "clone")):
        folder.mkdir(exist_ok=True)
        run = FakeProgram(STALE)
        code = mi.index_place(mi.MachinePlace("content", folder, index_out=out), program="knowledge",
                              package_root="/pkg", hash_cache=tmp_path / "c.json", project_ref="p", run=run)
        assert code == "updated"
        assert run.calls == [
            ["knowledge", "index-check", "--package", "/pkg", "--project-root", str(folder), "--index-out", str(out),
             "--hash-cache", str(tmp_path / "c.json")],
            ["knowledge", "index-update", "--package", "/pkg", "--project-root", str(folder), "--index-out", str(out)],
        ]
    assert caplog.text.count("outcome=updated code=- step=index project=p place=content folder=own") == 2
    assert "stale_in_git" not in caplog.text

    current = FakeProgram({"state": "current"})
    assert mi.index_place(mi.MachinePlace("content", tmp_path / "plain", index_out=out), program="knowledge",
                          package_root="/pkg", run=current) == "current"
    assert [call[1] for call in current.calls] == ["index-check"]


def test_a_brand_new_folder_gets_its_first_generation_built(tmp_path, caplog):
    # W1165 (spark1's walk, 6 Dec): a fresh project folder has no index at all, so the check answers
    # core_index_missing; with the serving machine's own index folder that is the first build to make, never a refusal.
    caplog.set_level(logging.INFO, logger="project_board.relay.resident")
    folder = tmp_path / "fresh"
    folder.mkdir()
    out = tmp_path / "state" / "index" / "content"
    run = FakeProgram({"code": "core_index_missing", "reason": "missing"})
    code = mi.index_place(mi.MachinePlace("content", folder, index_out=out), program="knowledge", package_root="/pkg",
                          project_ref="p", run=run)
    assert code == "updated"
    assert [call[1] for call in run.calls] == ["index-check", "index-update"]
    assert "outcome=updated code=- step=index project=p place=content folder=own" in caplog.text

    # without its own index folder (an older package) a missing index stays the writer's: logged, nothing built
    old = FakeProgram({"code": "core_index_missing", "reason": "missing"})
    assert mi.index_place(mi.MachinePlace("content", folder), program="knowledge", package_root="/pkg",
                          run=old) == "core_index_missing"
    assert [call[1] for call in old.calls] == ["index-check"]
