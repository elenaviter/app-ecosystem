"""W1245: each project's own folder on a machine, ~/.kdcube/pb/projects/<project id>/{tools,scratch}.

The operator, 8 Dec 2026 about 11:55Z: "why in your scratch folder", then "i think for project there shoudl be on
machine the 'scratch folder'". The relay makes the folders for each project the machine is switched on for; the
scratch folder loses what no one changed for 7 days (a link is removed, never followed); pb status shows the sizes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

from project_board.client import project_folders as pf
from project_board.client import render

OLD = time.time() - 8 * 86400


def test_each_switched_on_project_gets_tools_and_scratch_once(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=pf.LOGGER.name)
    made = pf.ensure(["work:project:project-one-a1b2c3", "work:project:project-two-d4e5f6"], home=tmp_path)
    root = tmp_path / ".kdcube" / "pb" / "projects"
    assert made == [root / "project-one-a1b2c3", root / "project-two-d4e5f6"]
    for project in made:
        assert (project / "tools").is_dir() and (project / "scratch").is_dir()
        assert oct(project.stat().st_mode & 0o777) == "0o700"
    assert pf.ensure(["work:project:project-one-a1b2c3"], home=tmp_path) == [], "already there: nothing made"
    assert caplog.text.count("outcome=made") == 2


def test_a_ref_that_is_not_a_project_names_no_folder(tmp_path):
    for ref in ("work:project:../etc", "work:project:A/B", "project:x", "work:project:", ""):
        assert pf.ensure([ref], home=tmp_path) == []
    assert not (tmp_path / ".kdcube" / "pb" / "projects").exists()


def test_the_sweep_removes_only_old_scratch_never_tools_and_never_follows_a_link(tmp_path):
    project = pf.ensure(["work:project:p-one"], home=tmp_path)[0]
    scratch, tools = project / "scratch", project / "tools"
    old_file, new_file, old_tool = scratch / "run" / "old.txt", scratch / "new.txt", tools / "yt-dlp"
    old_file.parent.mkdir()
    for path in (old_file, new_file, old_tool):
        path.write_text("x" * 10)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    link = scratch / "link"
    link.symlink_to(outside)
    for path in (old_file, old_tool):
        os.utime(path, (OLD, OLD))
    os.utime(link, (OLD, OLD), follow_symlinks=False)
    counts = pf.sweep_scratch(home=tmp_path)
    assert not old_file.exists() and not old_file.parent.exists(), "the old file and its emptied folder go"
    assert new_file.exists() and old_tool.exists(), "recent scratch and every tool stay"
    assert not link.is_symlink() and outside.read_text() == "keep me", "the link goes; what it named stays"
    assert counts["files"] == 2 and counts["bytes"] == 10 and counts["folders"] == 1 and counts["failed"] == 0
    assert scratch.is_dir(), "the scratch folder itself stays"


def test_no_projects_folder_is_nothing_to_sweep(tmp_path):
    assert pf.sweep_scratch(home=tmp_path) == {"files": 0, "bytes": 0, "folders": 0, "failed": 0}


def test_the_report_sizes_each_projects_tools_and_scratch(tmp_path):
    project = pf.ensure(["work:project:p-one"], home=tmp_path)[0]
    (project / "tools" / "program").write_bytes(b"x" * 1_500_000)
    (project / "scratch" / "notes.txt").write_bytes(b"y" * 250)
    assert pf.report(home=tmp_path) == [{"project": "p-one", "folder": str(project), "tools_bytes": 1_500_000,
                                         "scratch_bytes": 250}]


def test_the_sweep_runs_at_most_hourly():
    now = [0.0]
    sweeper = pf.ScratchSweeper(clock=lambda: now[0])
    assert sweeper.due() and not sweeper.due()
    now[0] = pf.SWEEP_SECONDS - 1
    assert not sweeper.due()
    now[0] = pf.SWEEP_SECONDS + 1
    assert sweeper.due()


def test_the_machine_read_makes_the_folders_and_sweeps(tmp_path, monkeypatch):
    from project_board.client import machine

    seen = {"ensure": [], "sweep": 0}
    monkeypatch.setattr(pf, "ensure", lambda refs, home=None: seen["ensure"].append(list(refs)) or [])
    monkeypatch.setattr(pf, "sweep_scratch", lambda **_: seen.__setitem__("sweep", seen["sweep"] + 1) or {})
    presence = machine.Presence.__new__(machine.Presence)
    presence._sweeper = pf.ScratchSweeper(clock=lambda: 0.0)
    asyncio.run(presence._project_folders(["work:project:p-one"]))
    asyncio.run(presence._project_folders(["work:project:p-one"]))
    assert seen["ensure"] == [["work:project:p-one"], ["work:project:p-one"]] and seen["sweep"] == 1


def test_pb_status_says_each_project_folders_size():
    lines = "\n".join(render._render_first_run_status({  # noqa: SLF001
        "state": "session_attending", "machine": {"default_target": {"target_id": "t", "host_id": "dev-main"}},
        "project_folders": [{"project": "p-one", "folder": "/x", "tools_bytes": 1_500_000, "scratch_bytes": 0}]}))
    assert "project folders: p-one tools 1.5 MB scratch 0 MB" in lines
