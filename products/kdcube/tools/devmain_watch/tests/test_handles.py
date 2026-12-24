"""The file table: an early warning, and who holds the open files."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_watch import checks, handles, run  # noqa: E402
from devmain_watch.decide import Checks, State, decide  # noqa: E402

# dev-main half an hour after its restart, 23 Dec 2026 00:17Z.
HEALTHY = Checks(observed_at=1_797_985_000.0, engine_answers=True, cert_days_left=90, disk_free_gb=50,
                 open_files=50_642, max_files=368_640, free_vnodes=189_150, max_vnodes=263_168)
# The open files at "too many open files in system", 22 Dec 2026 23:45Z.
FAILED = replace(HEALTHY, open_files=231_957)
VNODES_LOW = replace(HEALTHY, free_vnodes=40_000)
HOLDERS = {"top": [{"pid": 50812, "name": "com.apple.Virtualization.VirtualMachine", "open_files": 173_151},
                   {"pid": 76554, "name": "claude", "open_files": 23_000}],
           "counted": 220_000, "unread_processes": 297}


class DecideTest(unittest.TestCase):
    def test_a_healthy_table_raises_nothing(self):
        self.assertEqual(decide(HEALTHY, State()).verdict, "ok")

    def test_the_failure_of_22_december_is_an_incident_without_an_action(self):
        d = decide(FAILED, State())
        self.assertEqual((d.verdict, d.problems, d.action), ("incident", ("file_handles_high",), None))
        self.assertIn("231957 of 368640 open files, 63 %", d.reason)

    def test_few_free_entries_are_raised_with_the_open_files_well_under_their_limit(self):
        d = decide(VNODES_LOW, State())
        self.assertEqual((d.problems, d.action), (("vnodes_low",), None))
        self.assertIn("40000 of 263168 file entries free, 15 %", d.reason)

    def test_a_problem_clears_only_clearly_past_its_threshold(self):
        raised = decide(FAILED, State()).state
        for used, held in ((212_000, True), (202_000, False)):       # 57.5 %, 54.8 %
            self.assertEqual("file_handles_high" in decide(replace(HEALTHY, open_files=used), raised).problems, held)
            self.assertNotIn("file_handles_high", decide(replace(HEALTHY, open_files=used), State()).problems)
        raised = decide(VNODES_LOW, State()).state
        for free, held in ((60_000, True), (66_000, False)):         # 22.8 %, 25.1 %
            self.assertEqual("vnodes_low" in decide(replace(HEALTHY, free_vnodes=free), raised).problems, held)

    def test_an_unread_table_raises_nothing_new_and_clears_nothing(self):
        unread = replace(HEALTHY, open_files=None, free_vnodes=None)
        self.assertEqual(decide(unread, State()).problems, ())
        both = decide(replace(FAILED, free_vnodes=40_000), State()).state
        self.assertEqual(decide(unread, both).problems, ("file_handles_high", "vnodes_low"))

    def test_no_safe_action_while_the_file_table_is_short(self):
        """docker info cannot start on a full table: that is no evidence that Docker is down."""
        for down, action in ((dict(engine_answers=False), "docker_restart"),
                             (dict(app_containers_running=False), "kdcube_start")):
            for short in (dict(free_vnodes=100), dict(open_files=230_000), {}):
                with self.subTest(action=action, short=short):
                    state, actions = State(), []
                    for i in range(6):
                        d = decide(replace(HEALTHY, observed_at=HEALTHY.observed_at + 60 * i, **down, **short), state)
                        state = d.state
                        actions.append(d.action)
                    if short:
                        self.assertEqual(actions, [None] * 6)
                        self.assertIn(f"no {action} while the file table is short", d.reason)
                    else:
                        self.assertEqual(actions[:3], [None, None, action])     # unchanged on a healthy table

    def test_it_never_carries_restarts_from_one_outage_into_the_next(self):
        acted = State(incident_id="x", attempts=3, handed_off=True, problems=("stack_down", "file_handles_high"))
        self.assertEqual(decide(FAILED, acted).state.attempts, 0)


class ReadingTest(unittest.TestCase):
    def test_sysctl_lines(self):
        text = "kern.num_files: 48071\nkern.maxfiles: 368640\nkern.free_vnodes: x\n"
        self.assertEqual(checks.parse_sysctl_ints(text), {"kern.num_files": 48071, "kern.maxfiles": 368640})

    def test_the_largest_come_first_and_unreadable_ones_are_counted(self):
        ps = "    1 /sbin/launchd\n  812 /System/x/com.apple.Virtualization.VirtualMachine\n  900 /App/Google Chrome\n"
        counts = {812: 38_000, 900: 373}
        found = handles.holders(run=lambda argv, timeout: (0, ps), counter=lambda: counts.get)
        self.assertEqual([(h["name"], h["open_files"]) for h in found["top"]],
                         [("com.apple.Virtualization.VirtualMachine", 38_000), ("Google Chrome", 373)])
        self.assertEqual((found["counted"], found["unread_processes"]), (38_373, 1))

    def test_nothing_readable_is_unknown_never_empty(self):
        self.assertIsNone(handles.holders(counter=lambda: None))
        self.assertIsNone(handles.holders(run=lambda a, t: (checks.NOT_RUN, ""), counter=lambda: lambda pid: 1))
        self.assertIsNone(handles.holders(run=lambda a, t: (0, "1 x\n"), counter=lambda: lambda pid: None))

    @unittest.skipUnless(sys.platform == "darwin", "libproc is macOS's")
    def test_it_counts_this_process_for_real(self):
        count = handles.open_file_counter()
        before = count(os.getpid())
        files = [open(os.devnull) for _ in range(40)]
        try:
            self.assertEqual(count(os.getpid()) - before, 40)
        finally:
            for f in files:
                f.close()


class RecordTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.argvs = []

    def one(self, observed, holders=lambda: HOLDERS):
        def runner(argv, **kw):
            self.argvs.append(list(argv))
        return run.one_pass(checks.Config(), self.home, gather=lambda cfg: observed, runner=runner,
                            go_cache=lambda: None, temp_folders=lambda: None, file_holders=holders,
                            docker_open_files=lambda: None)

    def test_the_incident_and_the_active_line_name_the_holders(self):
        d = self.one(FAILED)
        passes = json.loads((self.home / "incidents" / f"{d.state.incident_id}.json").read_text())["passes"]
        self.assertEqual(passes[-1]["file_holders"], HOLDERS)
        self.assertIn("com.apple.Virtualization.VirtualMachine (pid 50812) 173151", (self.home / "ACTIVE").read_text())
        self.assertEqual({argv[0] for argv in self.argvs}, {"osascript"})      # it only notifies

    def test_a_healthy_pass_does_not_count_anyones_files(self):
        self.one(HEALTHY, holders=lambda: self.fail("counted on a healthy pass"))

    def test_a_failed_count_does_not_stop_the_pass(self):
        def broken():
            raise OSError("too many open files in system")
        self.assertEqual(self.one(FAILED, holders=broken).problems, ("file_handles_high",))
        self.assertTrue((self.home / "ACTIVE").exists())


if __name__ == "__main__":
    unittest.main()
