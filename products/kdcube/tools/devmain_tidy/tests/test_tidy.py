"""The tidy (phase 2): its four rules, the window it never acts in, the dry run, and what it reports. No real docker,
lsof, du or disk is used, and nothing outside a temporary folder is touched."""
from __future__ import annotations

import datetime as dt
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_tidy import tidy  # noqa: E402

NOW = dt.datetime(2026, 12, 7, 8, 30, tzinfo=dt.timezone.utc)
OLD = (NOW - dt.timedelta(days=4)).timestamp()
RECENT = (NOW - dt.timedelta(hours=2)).timestamp()


class FakeRun:
    """Stands in for subprocess.run: docker prunes report what they reclaimed, ps lists processes, lsof working
    folders, du a fixed size."""

    def __init__(self, ps="", cwds=("/usr/lib/dyld",), dangling=2, lsof_rc=0):
        self.ps, self.cwds, self.dangling, self.lsof_rc, self.calls = ps, list(cwds), dangling, lsof_rc, []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        out = ""
        if argv[:2] == ["docker", "builder"]:
            out = "Deleted build cache objects:\nabc\n\nTotal reclaimed space: 1.5GB\n"
        elif argv[:3] == ["docker", "image", "prune"]:
            out = "Total reclaimed space: 512MB\n"
        elif argv[:2] == ["docker", "images"]:
            out = "\n".join(f"sha{n}" for n in range(self.dangling))
        elif argv[0] == "ps":
            out = self.ps
        elif argv[0] == "lsof":
            out = "".join(f"p1\nf4\nn{path}\n" for path in self.cwds)
        elif argv[0] == "du":
            out = f"2048\t{argv[-1]}\n"
        if argv[0] == "lsof" and self.lsof_rc == "timeout":
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        rc = self.lsof_rc if argv[0] == "lsof" else 0
        return subprocess.CompletedProcess(argv, rc, out, "")


class Tidy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.scratch, self.records = root / "home", root / "scratch", root / "records"
        self.home.mkdir()
        self.removed: list[Path] = []
        self.free = [20_000_000_000]

    def tearDown(self):
        self.tmp.cleanup()

    def machine(self, run):
        def remove(path):
            self.removed.append(path)
            import shutil
            shutil.rmtree(path)
            self.free[0] += 2048 * 1024

        return tidy.Machine(home=self.home, scratch=self.scratch, run=run, disk_free=lambda _p: self.free[0],
                            now=lambda: NOW, remove_tree=remove)

    def session(self, workspace, name, mtime):
        folder = self.scratch / workspace / name
        (folder / "tasks").mkdir(parents=True)
        out = folder / "tasks" / "out.txt"
        out.write_text("x")
        for path in (out, folder / "tasks", folder):
            os.utime(path, (mtime, mtime))
        return folder

    def sources(self, root, names_by_age):
        folders = []
        for age, name in enumerate(names_by_age):   # first is newest
            folder = self.home / root / name
            folder.mkdir(parents=True)
            stamp = (NOW - dt.timedelta(days=age)).timestamp()
            os.utime(folder, (stamp, stamp))
            folders.append(folder)
        return folders

    def test_live_removes_by_the_four_rules_only_and_reports_what_it_freed(self):
        idle = self.session("ws-a", "sess-old", OLD)
        busy = self.session("ws-a", "sess-cwd", OLD)          # a process works in it
        fresh = self.session("ws-b", "sess-new", RECENT)      # written two hours ago
        watch = self.sources(".kdcube/devmain-watch-src", ["e5", "e4", "e3", "e2"])
        tidy_src = self.sources(".kdcube/devmain-tidy-src", ["t2", "t1"])
        agents = self.home / "Library/LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "tech.kdcube.devmain-watch.plist").write_bytes(plistlib.dumps(
            {"WorkingDirectory": str(watch[3] / "products/kdcube/tools/devmain_watch")}))   # the oldest still runs
        run = FakeRun(cwds=["/usr/lib/dyld", busy / "tasks"])
        entry = tidy.tidy(self.records, live=True, machine=self.machine(run))

        self.assertEqual(sorted(self.removed), sorted([idle, watch[2]]))
        self.assertTrue(busy.exists() and fresh.exists() and watch[3].exists() and all(p.exists() for p in tidy_src))
        rules = {rule["rule"]: rule for rule in entry["rules"]}
        self.assertEqual(rules["docker_build_cache"]["bytes"], 1_500_000_000)
        self.assertEqual(rules["dangling_images"]["bytes"], 512_000_000)
        self.assertEqual(rules["old_sources"]["removed"], 1)
        self.assertEqual(rules["idle_scratchpads"]["removed"], 1)
        self.assertEqual(entry["freed"], 2 * 2048 * 1024)
        self.assertIn(["docker", "builder", "prune", "-f", "--reserved-space", "2GB"], run.calls)
        self.assertIn(["docker", "image", "prune", "-f"], run.calls)
        self.assertFalse(any("-a" in call for call in run.calls if call[:2] == ["docker", "image"]))
        self.assertFalse((self.home / ".kdcube/devmain-watch/WINDOW").exists(), "its own lock is released")
        line = json.loads((self.records / tidy.TIDY_FILE).read_text().splitlines()[-1])
        self.assertTrue(line["live"])
        self.assertEqual(len(line["rules"]), 4)

    def test_a_session_whose_transcript_was_written_lately_keeps_its_scratchpad(self):
        kept = self.session("ws-a", "sess-live", OLD)
        transcript = self.home / ".claude-accounts/someone/projects/ws-a/sess-live.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}")
        os.utime(transcript, (RECENT, RECENT))
        gone = self.session("ws-a", "sess-dead", OLD)
        tidy.tidy(self.records, live=True, machine=self.machine(FakeRun()))
        self.assertEqual(self.removed, [gone])
        self.assertTrue(kept.exists() and transcript.exists())

    def test_a_dry_run_changes_nothing_and_says_what_it_would_do(self):
        idle = self.session("ws-a", "sess-old", OLD)
        run = FakeRun(dangling=3)
        entry = tidy.tidy(self.records, live=False, machine=self.machine(run))
        self.assertEqual(self.removed, [])
        self.assertTrue(idle.exists())
        rules = {rule["rule"]: rule for rule in entry["rules"]}
        self.assertEqual(rules["dangling_images"]["would"], 3)
        self.assertEqual(rules["idle_scratchpads"]["would"], 1)
        self.assertFalse(any(call[:3] in (["docker", "builder", "prune"], ["docker", "image", "prune"])
                             for call in run.calls))
        self.assertIn("dry run, would free", tidy.summary(entry))

    def test_it_never_acts_in_another_window_or_beside_a_running_runtime_command(self):
        idle = self.session("ws-a", "sess-old", OLD)
        lock = self.home / ".kdcube/devmain-watch/WINDOW"
        lock.parent.mkdir(parents=True)
        lock.write_text("work:project:x board-reload 2026-12-07T08:22:15Z 2026-12-07T08:47:15Z\n")
        entry = tidy.tidy(self.records, live=True, machine=self.machine(FakeRun()))
        self.assertEqual(entry["skipped"], "window_lock")
        self.assertEqual(lock.read_text().split()[1], "board-reload", "another team's lock is never touched")
        lock.unlink()
        entry = tidy.tidy(self.records, live=True, machine=self.machine(FakeRun(ps="kdcube refresh --upstream\n")))
        self.assertEqual(entry["skipped"], "window_process")
        self.assertTrue(idle.exists() and self.removed == [])
        self.assertIn("skipped (window_process)", tidy.summary(entry))

    def test_it_holds_the_watch_lock_while_it_acts(self):
        seen = []

        class Watching(FakeRun):
            def __call__(inner, argv, **kw):
                if argv[:3] == ["docker", "image", "prune"]:
                    seen.append((self.home / ".kdcube/devmain-watch/WINDOW").read_text())
                return super().__call__(argv, **kw)

        tidy.tidy(self.records, live=True, machine=self.machine(Watching()))
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith(
            "work:project:quickstart-works-mttfmgqu tidy-W1149 2026-12-07T08:30:00Z 2026-12-07T09:00:00Z"))

    def test_with_open_files_unknown_no_scratchpad_is_removed(self):
        # review: a failed, timed-out or empty lsof fails closed for the scratchpad rule, the others still run
        idle = self.session("ws-a", "sess-old", OLD)
        for run in (FakeRun(lsof_rc=1), FakeRun(lsof_rc="timeout"), FakeRun(cwds=())):
            entry = tidy.tidy(self.records, live=True, machine=self.machine(run))
            rules = {rule["rule"]: rule for rule in entry["rules"]}
            self.assertEqual(rules["idle_scratchpads"]["folders"], 0)
            self.assertIn(["docker", "image", "prune", "-f"], run.calls)
        self.assertTrue(idle.exists() and self.removed == [])


if __name__ == "__main__":
    unittest.main()
