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
