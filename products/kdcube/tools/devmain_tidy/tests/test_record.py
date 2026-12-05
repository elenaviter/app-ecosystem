"""The recorder: what it measures, what it skips, and the report it gives. No real du, docker or disk is used."""
from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_tidy import record  # noqa: E402

Usage = namedtuple("Usage", "total used free")
AT = dt.datetime(2026, 12, 5, 7, 0, tzinfo=dt.timezone.utc)


class FakeRun:
    """Stands in for subprocess.run: du answers from a size table, docker from a fixed answer."""
    def __init__(self, sizes, docker_rc=0, slow=()):
        self.sizes, self.docker_rc, self.slow, self.calls = sizes, docker_rc, set(slow), []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[0] == "du":
            name = Path(argv[-1]).name
            if name in self.slow:
                raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
            return subprocess.CompletedProcess(argv, 0, stdout=f"{self.sizes.get(name, 4)}\t{argv[-1]}\n", stderr="")
        if argv[0] == "docker":
            rows = [{"Type": "Images", "TotalCount": "3", "Active": "2", "Size": "1GB", "Reclaimable": "0.5GB"}]
            return subprocess.CompletedProcess(argv, self.docker_rc, stdout="\n".join(json.dumps(r) for r in rows), stderr="")
        raise AssertionError(f"unexpected command {argv}")


class RecordTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        (self.home / ".kdcube/pb/workspaces/agent-a").mkdir(parents=True)
        (self.home / ".kdcube/pb/workspaces/agent-b").mkdir(parents=True)
        (self.home / ".kdcube/pb/workspaces/.hidden").mkdir(parents=True)
        (self.home / ".codex").mkdir()
        (self.home / "Documents").mkdir()          # a person's own folder: never in ROOTS, never read
        self.scratch = self.tmp / "scratch"
        (self.scratch / "workspace-1").mkdir(parents=True)
        self.store = self.tmp / "store"

    def host(self, run, free_kib=50 * 1024 ** 2, at=AT):
        return record.Host(home=self.home, scratch=self.scratch, run=run,
                           disk_usage=lambda _p: Usage(500 * 1024 ** 3, 0, free_kib * 1024), now=lambda: at)

    def test_measures_split_roots_child_by_child_and_skips_hidden_and_unlisted(self):
        run = FakeRun({"agent-a": 100, "agent-b": 200, ".codex": 300, "workspace-1": 50})
        entry = record.record(self.store, self.host(run))
        self.assertEqual(entry["folders_kib"], {
            ".kdcube/pb/workspaces/agent-a": 100, ".kdcube/pb/workspaces/agent-b": 200,
            ".codex": 300, "scratch/workspace-1": 50})
        read = {Path(c[-1]).name for c in run.calls if c[0] == "du"}
        self.assertNotIn("Documents", read)
        self.assertNotIn(".hidden", read)
        self.assertEqual(entry["docker"]["Images"]["Reclaimable"], "0.5GB")
        lines = (self.store / record.RECORD_FILE).read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["at"], "2026-12-05T07:00:00Z")

    def test_a_folder_that_times_out_is_recorded_as_unknown_not_zero(self):
        entry = record.record(self.store, self.host(FakeRun({}, slow={"agent-a"})))
        self.assertIsNone(entry["folders_kib"][".kdcube/pb/workspaces/agent-a"])

    def test_docker_failure_leaves_docker_unknown_and_still_records(self):
        entry = record.record(self.store, self.host(FakeRun({}, docker_rc=1)))
        self.assertIsNone(entry["docker"])
        self.assertTrue((self.store / record.RECORD_FILE).is_file())

    def test_report_names_the_largest_growth_first(self):
        record.record(self.store, self.host(FakeRun({"agent-a": 1024 ** 2, "agent-b": 1024 ** 2}), at=AT))
        later = AT + dt.timedelta(hours=12)
        record.record(self.store, self.host(FakeRun({"agent-a": 3 * 1024 ** 2, "agent-b": 1024 ** 2}),
                                            free_kib=48 * 1024 ** 2, at=later))
        text = record.report(self.store, days=7, top=2, now=later)
        self.assertIn("Free disk: 50.0 GB -> 48.0 GB", text)
        self.assertIn("+2.00 GB  .kdcube/pb/workspaces/agent-a", text.splitlines()[3])

    def test_a_new_folder_counts_its_whole_size_and_a_removed_one_its_loss(self):
        changes = record.growth({"folders_kib": {"a": 1000, "old": 2048}},
                                {"folders_kib": {"a": 1000, "new-agent": 5 * 1024 ** 2}})
        self.assertEqual(changes[0], (5 * 1024 ** 2, "new-agent", None, 5 * 1024 ** 2, "new"))
        self.assertIn((-2048, "old", 2048, None, "gone"), changes)

    def test_an_unmeasured_folder_is_unknown_and_never_counted(self):
        changes = record.growth({"folders_kib": {"slow": None, "b": 10}}, {"folders_kib": {"slow": 999999, "b": 10}})
        self.assertEqual(changes[-1], (0, "slow", None, 999999, "unknown"))

    def test_report_shows_new_and_gone_folders(self):
        record.record(self.store, self.host(FakeRun({"agent-a": 1024 ** 2}), at=AT))
        (self.home / ".kdcube/pb/workspaces/agent-c").mkdir()
        later = AT + dt.timedelta(hours=12)
        record.record(self.store, self.host(FakeRun({"agent-a": 1024 ** 2, "agent-c": 3 * 1024 ** 2}), at=later))
        text = record.report(self.store, now=later)
        self.assertIn("+3.00 GB  .kdcube/pb/workspaces/agent-c  (new, 3.00 GB)", text)

    def test_an_unlistable_split_root_is_unknown_and_the_record_is_still_written(self):
        real = record.Path.iterdir
        locked = self.home / ".kdcube/pb/workspaces"

        def iterdir(path):
            if path == locked:
                raise PermissionError("denied")
            return real(path)
        record.Path.iterdir = iterdir
        try:
            entry = record.record(self.store, self.host(FakeRun({".codex": 7})))
        finally:
            record.Path.iterdir = real
        self.assertIsNone(entry["folders_kib"][".kdcube/pb/workspaces"])
        self.assertEqual(entry["folders_kib"][".codex"], 7)
        self.assertTrue((self.store / record.RECORD_FILE).is_file())

    def test_children_of_a_root_unlisted_in_one_record_are_unknown_not_gone(self):
        first = {"folders_kib": {"ws/agent-a": 100, "ws/agent-b": 200, "scratch/w1": 5, "other": 1}}
        last = {"folders_kib": {"ws": None, "scratch": None, "other": 1}}
        changes = record.growth(first, last)
        kinds = {name: kind for _delta, name, _old, _new, kind in changes}
        self.assertEqual(kinds["ws/agent-a"], "unknown")
        self.assertEqual(kinds["scratch/w1"], "unknown")
        self.assertEqual(kinds["ws"], "unknown")
        self.assertEqual(kinds["other"], "")
        self.assertNotIn("gone", kinds.values())
        # the reverse: unlisted first, listed later, never reads as "new"
        self.assertNotIn("new", {kind for *_rest, kind in record.growth(last, first)})

    def test_report_with_one_record_says_so(self):
        record.record(self.store, self.host(FakeRun({})))
        self.assertIn("Fewer than two records", record.report(self.store, now=AT))

    def test_report_skips_a_broken_line(self):
        record.record(self.store, self.host(FakeRun({}), at=AT))
        with (self.store / record.RECORD_FILE).open("a") as handle:
            handle.write("{not json\n")
        record.record(self.store, self.host(FakeRun({}), at=AT + dt.timedelta(hours=1)))
        self.assertIn("(2 records)", record.report(self.store, now=AT + dt.timedelta(hours=1)))


if __name__ == "__main__":
    unittest.main()
