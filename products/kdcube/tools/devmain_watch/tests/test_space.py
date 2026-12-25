"""W335: the low-disk records name the largest temporary folders and whose they are, read-only."""
from __future__ import annotations

import json
import os
import pwd
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_watch import run, space  # noqa: E402
from devmain_watch.checks import TIMED_OUT, Config, bounded_run  # noqa: E402
from devmain_watch.decide import Checks  # noqa: E402

ME = pwd.getpwuid(os.getuid()).pw_name
HEALTHY = Checks(observed_at=1_796_400_000.0, engine_answers=True, cert_days_left=90, disk_free_gb=30)
LOW = replace(HEALTHY, disk_free_gb=15)          # under the 20 GiB band: disk_low
VM_LOW = replace(HEALTHY, vm_disk_free_gb=10)    # under 14 GB: the vm_disk_low warning


def _write(path: Path, size: int, mtime: float = 1_796_000_000.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))


def _snapshot(root: Path) -> dict:
    return {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in sorted(root.rglob("*"))}


class TempTree(unittest.TestCase):
    """A /private/tmp stand-in: a keeper round folder, a worktree of an agent, two Claude scratchpads, a small file."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        _write(self.root / "keeper-round-7" / "build.bin", 3_000_000)
        wt = self.root / "w1688walk"
        _write(wt / "src" / "main.go", 2_000_000)
        (wt / ".git").write_text("gitdir: /Users/x/.kdcube/pb/workspaces/claude-cb-ref@e-home/app/.git/worktrees/w1688walk\n")
        _write(self.root / "claude-501" / "s" / "abc" / "scratchpad" / "builds.tar", 5_000_000, mtime=1_796_100_000.0)
        _write(self.root / "claude-501" / "s" / "def" / "notes.txt", 10_000)
        _write(self.root / "loose.txt", 9_000_000)   # a file, not a folder: never listed
        os.utime(self.root / "keeper-round-7", (1_795_000_000.0, 1_795_000_000.0))


class LargestTempFoldersTest(TempTree):
    def test_the_largest_folders_come_first_each_with_its_owner_and_last_write(self):
        folders = space.largest_temp_folders(self.root)
        names = [Path(f["path"]).relative_to(self.root).as_posix() for f in folders]
        self.assertEqual(names, ["claude-501/s/abc", "keeper-round-7", "w1688walk", "claude-501/s/def"])
        by = {Path(f["path"]).name: f for f in folders}
        self.assertGreater(by["abc"]["gb"], 0.004)
        self.assertEqual(by["w1688walk"]["agents"], ["claude-cb-ref@e-home"])  # read from the worktree's gitdir
        self.assertEqual(by["keeper-round-7"]["agents"], [])
        self.assertEqual({f["user"] for f in folders}, {ME})
        # the newest mtime of the folder and its direct entries: build.bin, written after the folder's own mtime
        self.assertEqual(by["keeper-round-7"]["last_write"], "2026-11-30T00:53:20Z")

    def test_a_claude_folder_is_listed_by_session_scratchpad_not_as_a_whole(self):
        paths = [Path(f["path"]).relative_to(self.root).as_posix() for f in space.largest_temp_folders(self.root, top=50)]
        self.assertNotIn("claude-501", paths)
        self.assertIn("claude-501/s/abc", paths)
        self.assertNotIn("loose.txt", paths)

    @unittest.skipIf(os.getuid() == 0, "root reads every folder")
    def test_a_folder_it_may_not_read_is_skipped_never_an_error(self):
        """Found on spark1's real /tmp: another user's claude-*/s made Path.is_dir raise PermissionError."""
        locked = self.root / "claude-1000"
        _write(locked / "s" / "x" / "f", 10)
        (locked / "s").chmod(0)
        self.addCleanup((locked / "s").chmod, 0o700)
        folders = space.largest_temp_folders(self.root)
        self.assertEqual(Path(folders[0]["path"]).name, "abc")
        paths = [f["path"] for f in folders]
        # its scratchpads unreadable: GNU du sizes what it could read (claude-1000/s); macOS du prints nothing for it,
        # so the folder stays whole (claude-1000). Either way it is listed, never an error.
        self.assertTrue(str(locked / "s") in paths or str(locked) in paths, paths)

    def test_an_alias_in_the_path_itself_names_the_agent(self):
        ws = self.root / "pb" / "workspaces" / "codex-keeper@e-home"
        _write(ws / "f", 10)
        self.assertEqual(space.owner(ws)["agents"], ["codex-keeper@e-home"])

    def test_it_never_changes_the_folders_it_reads(self):
        before = _snapshot(self.root)
        space.largest_temp_folders(self.root)
        self.assertEqual(_snapshot(self.root), before)

    def test_it_runs_bounded_du_d1_calls_one_argument_each_whatever_the_number_of_folders(self):
        """spark1's /tmp held 102,746 folders on 21 Dec 2026: one du naming each could not even start."""
        for i in range(3000):
            (self.root / f"many-{i:05d}-{'x' * 60}").mkdir()
        calls = []

        def spy(argv, timeout):
            calls.append((list(argv), timeout))
            return bounded_run(argv, timeout)
        folders = space.largest_temp_folders(self.root, run=spy)
        self.assertEqual(Path(folders[0]["path"]).name, "abc")
        # the root, then one walk of claude-501 that sizes its folders and its scratchpads together
        self.assertEqual([c[0][:5] for c in calls], [["du", "-k", "-x", "-d", "1"], ["du", "-k", "-x", "-d", "2"]])
        self.assertTrue(all(len(c[0]) == 6 for c in calls))
        self.assertTrue(all(0 < c[1] <= space.DU_TIMEOUT for c in calls))

    def test_a_du_that_times_out_or_a_missing_root_reads_as_unknown(self):
        self.assertIsNone(space.largest_temp_folders(self.root, run=lambda argv, timeout: (TIMED_OUT, "")))
        self.assertIsNone(space.largest_temp_folders(self.root / "missing"))

    def test_the_alert_line_names_path_size_owner_and_last_write(self):
        line = space.summary(space.largest_temp_folders(self.root))
        self.assertTrue(line.startswith("largest temp folders: "))
        self.assertIn("w1688walk", line)
        self.assertIn("claude-cb-ref@e-home", line)
        self.assertIn("last write", line)
        self.assertEqual(line.count(" GB ("), space.IN_ALERT)


class InTheRecordsTest(TempTree):
    def setUp(self):
        super().setUp()
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.measured = 0
        self.notes = []

    def measure(self):
        self.measured += 1
        return space.largest_temp_folders(self.root)

    def runner(self, argv, **_kw):
        if argv[0] == "osascript":
            self.notes.append(argv[-1])
        import subprocess
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def one(self, checks):
        return run.one_pass(Config(), self.home, gather=lambda cfg: checks, runner=self.runner,
                            go_cache=lambda: None, processes=lambda: (0, ""), temp_folders=self.measure)

    def test_disk_low_names_the_folders_in_its_record_and_in_active(self):
        d = self.one(LOW)
        self.assertIn("disk_low", d.problems)
        record = json.loads(next((self.home / "incidents").glob("*.json")).read_text())
        folders = record["passes"][0]["temp_folders"]
        self.assertEqual(Path(folders[0]["path"]).name, "abc")
        active = (self.home / "ACTIVE").read_text()
        self.assertIn("largest temp folders:", active)
        self.assertIn("claude-cb-ref@e-home", active)

    def test_it_is_measured_at_most_every_ten_minutes(self):
        self.one(LOW)
        self.one(replace(LOW, observed_at=LOW.observed_at + 60))
        self.assertEqual(self.measured, 1)
        self.one(replace(LOW, observed_at=LOW.observed_at + run.TEMP_FOLDERS_EVERY_SECONDS))
        self.assertEqual(self.measured, 2)

    def test_on_a_roomy_disk_it_is_never_measured(self):
        self.one(HEALTHY)
        self.assertEqual(self.measured, 0)
        self.assertFalse((self.home / "temp_folders.json").exists())

    def test_vm_disk_low_names_them_in_its_warning(self):
        d = self.one(VM_LOW)
        self.assertIn("vm_disk_low", d.warnings)
        self.assertEqual(self.measured, 1)
        self.assertTrue(any("largest temp folders:" in n for n in self.notes))
        self.assertTrue(json.loads((self.home / "temp_folders.json").read_text())["folders"])

    def test_a_reading_that_fails_never_stops_the_pass(self):
        def broken():
            raise OSError("du gone")
        d = run.one_pass(Config(), self.home, gather=lambda cfg: LOW, runner=self.runner, go_cache=lambda: None,
                         processes=lambda: (0, ""), temp_folders=broken)
        self.assertIn("disk_low", d.problems)
        self.assertNotIn("largest temp folders", (self.home / "ACTIVE").read_text())

    def test_the_readme_documents_the_new_fields(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        for word in ("temp_folders", "/private/tmp", "claude-<uid>/s/<id>", "session", "agents", "never removes"):
            self.assertIn(word, readme)


if __name__ == "__main__":
    unittest.main()


class AgentBehindEachFolderTest(unittest.TestCase):
    """W471: on dev-main every agent runs as one user, so a folder's POSIX owner names nobody to ask."""

    SESSION = "291c0174-b7e8-4b17-a2e8-a433df095d96"
    ALIAS = "claude-yah-dev@e-home"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root, self.workspaces = base / "tmp", base / "workspaces"
        workspace = self.workspaces / self.ALIAS
        workspace.mkdir(parents=True)
        claude = self.root / "claude-501"
        slug = space.cwd_slug(str(workspace))
        _write(claude / slug / self.SESSION / "tasks" / "out.log", 2_000_000)          # the session's task output
        _write(claude / "s" / space.scratchpad_id(self.SESSION) / "scratchpad" / "b.tar", 6_000_000)
        _write(claude / "s" / "111111111111" / "scratchpad" / "x", 4_000_000)            # a session long gone
        _write(claude / "-home-someone-else" / "0000-gone" / "o", 3_000_000)               # no pb workspace
        _write(claude / "bash-edit-diff" / "d", 1_000_000)                                 # kept, not dropped

    def folders(self):
        found = space.largest_temp_folders(self.root, workspace_roots=[self.workspaces])
        return {str(Path(f["path"]).relative_to(self.root / "claude-501")): f for f in found}

    def test_the_scratchpad_id_is_the_one_claude_code_gives_a_session(self):
        # observed on spark1, 21 Dec 2026: this session's scratchpad was /tmp/claude-1101/s/989696976383
        self.assertEqual(space.scratchpad_id("c01541d4-1dce-4316-862d-3fc3740f2036"), "989696976383")

    def test_a_scratchpad_names_its_session_and_its_agent(self):
        pad = self.folders()["s/" + space.scratchpad_id(self.SESSION)]
        self.assertEqual(pad["session"], self.SESSION)
        self.assertEqual(pad["agents"], [self.ALIAS])

    def test_a_working_folders_task_output_names_its_agent(self):
        slug = space.cwd_slug(str(self.workspaces / self.ALIAS))
        self.assertEqual(self.folders()[slug]["agents"], [self.ALIAS])

    def test_unknown_stays_unknown(self):
        found = self.folders()
        self.assertEqual(found["s/111111111111"]["agents"], [])
        self.assertIsNone(found["s/111111111111"]["session"])
        self.assertEqual(found["-home-someone-else"]["agents"], [])

    def test_a_claude_folders_other_entries_are_ranked_not_dropped(self):
        self.assertIn("bash-edit-diff", self.folders())

    def test_the_alert_names_the_agent_then_the_session(self):
        line = space.summary(space.largest_temp_folders(self.root, workspace_roots=[self.workspaces]))
        self.assertIn(f"({self.ALIAS}, last write", line)

    def test_it_never_changes_what_it_reads(self):
        before = _snapshot(self.root.parent)
        space.largest_temp_folders(self.root, workspace_roots=[self.workspaces])
        self.assertEqual(_snapshot(self.root.parent), before)
