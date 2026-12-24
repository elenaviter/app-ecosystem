"""Docker's open files: when the watch makes Docker's Linux forget the unused ones, and when it leaves it alone."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_watch import checks, docker_files, run  # noqa: E402
from devmain_watch.decide import Checks  # noqa: E402

HIGH = Checks(observed_at=1_797_985_000.0, engine_answers=True, cert_days_left=90, disk_free_gb=50,
              open_files=140_000, max_files=368_640, free_vnodes=189_150, max_vnodes=263_168)


class DockerFilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.switch = self.home / docker_files.SWITCH
        self.switch.touch()
        self.asked = []
        self.calls, self.count, self.rc, self.frees = [], 125_000, 0, 40_000

    def at(self, seconds, *, dry_run=False, **changes):
        def runner(argv, **kw):
            if argv[0] == "docker":
                self.calls.append(list(argv))
                if isinstance(self.rc, BaseException):
                    raise self.rc
                self.count -= self.frees
            return subprocess.CompletedProcess(argv, self.rc)
        observed = replace(HIGH, observed_at=HIGH.observed_at + seconds, **changes)
        return run.one_pass(checks.Config(), self.home, dry_run=dry_run, gather=lambda cfg: observed, runner=runner,
                            go_cache=lambda: None, temp_folders=lambda: None, file_holders=self.holders,
                            docker_open_files=lambda: self.count)

    def holders(self):
        self.asked.append(1)
        return {"top": [], "unread_processes": 0}

    def log(self):
        path = self.home / docker_files.LOG
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def test_a_run_is_recorded_with_the_count_a_minute_later_and_repeats_after_an_hour(self):
        self.at(0)
        self.assertEqual(self.calls, [docker_files.COMMAND])
        self.assertEqual(self.log(), [])
        self.at(60)
        self.assertEqual([(x["before"], x["after"], x["freed"], x["rc"], x["stopped"]) for x in self.log()],
                         [(125_000, 85_000, 40_000, 0, False)])
        self.count = 130_000
        self.at(3540)
        self.assertEqual(len(self.calls), 1)
        self.at(3600)
        self.assertEqual(len(self.calls), 2)

    def test_docker_near_its_own_limit_is_an_incident_while_the_whole_mac_still_looks_fine(self):
        self.switch.unlink()                             # the alarm doesn't depend on the clean-up
        self.count = 149_999
        self.assertEqual(self.at(0, open_files=165_000).problems, ())
        self.count = 150_000
        d = self.at(60, open_files=165_000)              # 45 % of the Mac's own limit
        self.assertEqual((d.verdict, d.problems, d.action), ("incident", ("docker_files_high",), None))
        self.assertIn("Docker holds 150000 files open, its limit is 184320", d.reason)
        self.count = 140_000
        self.assertEqual(self.at(120, open_files=155_000).problems, ("docker_files_high",))
        self.count = 139_999
        self.assertEqual(self.at(180, open_files=155_000).problems, ())

    def test_the_incident_names_the_holders_and_the_count_is_not_taken_while_the_mac_holds_few(self):
        self.switch.unlink()
        self.count = 160_000
        d = self.at(0, open_files=139_999)
        self.assertEqual((d.problems, len(self.asked)), ((), 0))
        self.at(60, open_files=175_000)
        self.assertEqual(len(self.asked), 1)
        record = json.loads(next((self.home / "incidents").glob("*.json")).read_text())
        self.assertEqual(record["passes"][-1]["checks"]["docker_files"], 160_000)
        self.assertEqual(record["passes"][-1]["file_holders"], {"top": [], "unread_processes": 0})

    def test_a_docker_that_is_gone_can_still_be_restarted(self):
        """Its own count never blocks the restart, unlike a full table of the Mac, where the check itself may fail."""
        for i in range(6):
            d = self.at(60 * i, open_files=175_000, engine_answers=False, memory_pressure=False)
            if d.action:
                break
        self.assertEqual(d.action, "docker_restart")

    def test_the_command_is_the_approved_one(self):
        self.assertEqual(" ".join(docker_files.COMMAND),
                         "docker run --rm --pull=never --network none --privileged --entrypoint sh "
                         "alpine@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e -c "
                         "echo 2 > /proc/sys/vm/drop_caches")

    def test_nothing_without_the_switch_or_under_the_line(self):
        self.count = 119_999
        self.at(0)
        self.count = 125_000
        self.at(60, open_files=119_999)
        self.at(120, open_files=None)
        self.switch.unlink()
        self.at(180)
        self.assertEqual((self.calls, self.log()), ([], []))

    def test_never_in_a_window_or_without_docker_and_it_says_so_once(self):
        window = self.home / "WINDOW"
        window.write_text("quickstart W1 2026-12-23T00:00:00Z 2027-12-23T00:00:00Z\n")
        self.at(0)
        self.at(60)
        window.unlink()
        self.at(120, window_process=True)
        self.at(180, engine_answers=False)
        self.assertEqual(self.calls, [])
        self.assertEqual([x["skipped"] for x in self.log()], ["a window is open", "Docker does not answer"])
        self.at(240)
        self.assertEqual(len(self.calls), 1)

    def test_a_dry_run_only_says_what_it_would_do(self):
        self.at(0, dry_run=True)
        self.assertEqual((self.calls, self.log()[0]["dry_run"]), ([], True))

    def test_two_runs_that_free_little_stop_it_with_a_warning(self):
        for rc in (0, 125, subprocess.TimeoutExpired("docker", 60), FileNotFoundError("docker")):
            with self.subTest(rc=rc):
                for name in (docker_files.STATE, docker_files.LOG):
                    (self.home / name).unlink(missing_ok=True)
                self.calls, self.count, self.rc, self.frees = [], 130_000, rc, 500
                hourly = (0, 60, 3600, 3660) if rc else (0, 60, 300, 360, 3900, 3960)
                for t in hourly:
                    self.assertEqual(self.at(t).warnings, ())
                self.assertEqual(self.at(7300).warnings, (docker_files.STOPPED,))
                self.assertEqual([x["stopped"] for x in self.log()], [False, True] if rc else [False, False, True])
                self.assertEqual(len(self.calls), len(self.log()))

    def test_a_run_during_a_search_is_tried_again_after_five_minutes_once(self):
        self.count, self.frees = 165_000, -300
        self.at(0)
        self.at(60)
        self.at(299)
        self.assertEqual(len(self.calls), 1)
        self.frees = 60_000                              # the search has ended
        self.at(300)
        self.at(360)
        self.assertEqual([(x["freed"], x.get("second_try", False)) for x in self.log()], [(-300, False), (60_000, True)])
        self.assertEqual(docker_files.load(self.home)["little"], 0)
        self.count = 130_000
        self.at(700)
        self.at(3899)
        self.assertEqual(len(self.calls), 2)             # a good run waits its hour again
        self.at(3900)
        self.assertEqual(len(self.calls), 3)

    def test_from_the_urgent_line_it_does_not_wait_for_the_hour_once_that_is_switched_on(self):
        self.frees = 500
        self.at(0)                                       # the hourly run at 125,000
        self.count = 160_000
        self.at(60, open_files=175_000)
        self.at(120, open_files=175_000)
        self.assertEqual(len(self.calls), 1)             # without its switch: the hour holds
        (self.home / docker_files.URGENT_SWITCH).touch()
        self.at(180, open_files=175_000)
        self.at(200, open_files=175_000)
        self.assertEqual(len(self.calls), 2)
        self.at(240, open_files=175_000)                 # the count of that run, and the next one at once
        self.assertEqual(len(self.calls), 3)
        self.count = 149_999
        self.at(300, open_files=165_000)
        self.at(360, open_files=165_000)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual([x.get("urgent", False) for x in self.log()], [False, True, True])
        self.assertLess(docker_files.load(self.home)["little"], 2)     # urgent runs judge nothing

    def test_the_urgent_run_keeps_out_of_a_window_and_helps_after_a_stop(self):
        (self.home / docker_files.URGENT_SWITCH).touch()
        (self.home / docker_files.STATE).write_text(json.dumps({"stopped": True, "little": 2, "last_at": HIGH.observed_at - 60}))
        self.count = 160_000
        self.at(0, open_files=175_000, window_process=True)
        self.assertEqual(self.calls, [])
        self.at(60, open_files=175_000)
        self.assertEqual(len(self.calls), 1)

    def test_a_second_try_that_is_cut_off_is_not_repeated_before_the_hour(self):
        self.count, self.frees = 165_000, 0
        self.at(0)
        self.at(60)
        self.rc = KeyboardInterrupt()                    # the watch is ended while the command runs
        with self.assertRaises(KeyboardInterrupt):
            self.at(300)
        self.rc = 0
        for t in (600, 900, 3899):
            self.at(t)
        self.assertEqual(len(self.calls), 2)
        self.at(3900)
        self.assertEqual(len(self.calls), 3)

    def test_a_dry_run_after_a_poor_run_says_it_once_then_hourly(self):
        self.count, self.frees = 165_000, 0
        self.at(0)
        self.at(60)
        for t in (300, 600, 900, 3899, 3900):
            self.at(t, dry_run=True)
        self.assertEqual((len(self.calls), sum("dry_run" in x for x in self.log())), (1, 2))

    def test_a_poor_second_try_waits_the_hour_and_does_not_stop_it(self):
        self.count, self.frees = 165_000, 0
        for t in (0, 60, 300, 360, 700, 3899):
            self.at(t)
        self.assertEqual((len(self.calls), docker_files.load(self.home)["little"]), (2, 1))
        self.assertEqual(docker_files.warnings(self.home), set())

    def test_one_good_run_between_two_poor_ones_keeps_it_going(self):
        for hour, frees in enumerate((500, 40_000, 500, 40_000)):
            self.count, self.frees = 130_000, frees
            self.at(hour * 3600)
            self.at(hour * 3600 + 60)
        self.assertEqual((len(self.calls), docker_files.warnings(self.home)), (4, set()))

    def test_docker_gone_within_the_minute_is_not_a_poor_run(self):
        self.at(0)
        self.count = None
        self.at(60)
        self.assertEqual((self.log()[0]["freed"], docker_files.load(self.home).get("little", 0)), (None, 0))

    def test_a_count_hours_later_is_written_down_but_judges_nothing(self):
        for night in range(2):
            self.count = 125_000
            self.at(night * 36_000)
            self.count = 128_000
            self.at(night * 36_000 + 10_800, open_files=100_000)
        self.assertEqual([(x["after"], x["freed"], x["stopped"]) for x in self.log()], [(128_000, None, False)] * 2)
        self.assertEqual((len(self.calls), docker_files.warnings(self.home)), (2, set()))

    def test_a_failing_count_never_stops_the_pass(self):
        def broken():
            raise OSError("too many open files in system")
        run.one_pass(checks.Config(), self.home, gather=lambda cfg: HIGH, runner=lambda *a, **k: None,
                     go_cache=lambda: None, temp_folders=lambda: None, docker_open_files=broken)
        self.assertTrue((self.home / "state.json").exists())

    def test_only_dockers_machine_is_counted(self):
        ps = "  7 /bin/zsh -c com.apple.Virtualization.VirtualMachine x\n 812 /S/x/com.apple.Virtualization.VirtualMachine\n"
        self.assertEqual(docker_files.docker_open_files(run=lambda a, t: (0, ps), counter=lambda: {7: 9, 812: 38_000}.get),
                         38_000)
        self.assertIsNone(docker_files.docker_open_files(run=lambda a, t: (0, "1 /sbin/launchd\n"), counter=lambda: {}.get))


if __name__ == "__main__":
    unittest.main()
