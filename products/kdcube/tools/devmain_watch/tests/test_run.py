"""The runner: state across passes, incident records, the ACTIVE marker, the window lock, receipts."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_watch import run  # noqa: E402
from devmain_watch.checks import Config  # noqa: E402
from devmain_watch.decide import Checks  # noqa: E402

HEALTHY = Checks(observed_at=1_796_400_000.0, engine_answers=True, cert_days_left=90, disk_free_gb=30)
DOWN = replace(HEALTHY, app_containers_running=False, board_answers=False)
STATE_TWO_PASSES = {"consecutive": {"stack_down": 2, "board_down": 2}, "incident_id": "devmain-1", "incident_opened_at": 1}


class Recorder:
    """Stands in for subprocess.run; records argv and answers success."""
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="OK\n", stderr="")


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.cfg = Config()

    def test_single_pass_uses_the_configured_probe(self):
        with mock.patch.object(run, "one_pass") as one_pass, mock.patch("builtins.print"):
            one_pass.return_value = run.decide(HEALTHY, run.State())
            run.main(["--dry-run", "--home", str(self.home), "--board-url", "https://service.example/ready"])
        config, home = one_pass.call_args.args
        self.assertEqual(config.board_url, "https://service.example/ready")
        self.assertEqual(home, self.home)
        self.assertTrue(one_pass.call_args.kwargs["dry_run"])

    def pass_with(self, checks, *, dry_run=False, runner=None, primed=False, go_cache=None):
        runner = runner or Recorder()
        if primed:
            self.home.mkdir(exist_ok=True)
            (self.home / "state.json").write_text(json.dumps(STATE_TWO_PASSES))
        return run.one_pass(self.cfg, self.home, dry_run=dry_run, gather=lambda cfg: checks, runner=runner,
                            go_cache=go_cache or (lambda: None)), runner

    def test_healthy_pass_writes_state_and_no_incident(self):
        d, r = self.pass_with(HEALTHY)
        self.assertEqual(d.verdict, "ok")
        self.assertFalse((self.home / "ACTIVE").exists())
        self.assertFalse((self.home / "incidents").exists())
        self.assertEqual(r.calls, [])

    def test_stack_down_acts_once_records_and_marks_active(self):
        d, r = self.pass_with(DOWN, primed=True)
        self.assertEqual(d.action, "kdcube_start")
        self.assertIn(["kdcube", "start", "--workdir", str(self.cfg.workdir)], r.calls)
        self.assertTrue(any(c[0] == "osascript" for c in r.calls))
        self.assertFalse(any(c[:3] == ["pb", "worker", "send"] for c in r.calls))  # no board mail in v1
        active = (self.home / "ACTIVE").read_text()
        self.assertIn("stack_down", active)
        record = json.loads(next((self.home / "incidents").glob("*.json")).read_text())
        self.assertEqual(record["passes"][0]["receipt"]["action"], "kdcube_start")
        self.assertEqual(record["passes"][0]["receipt"]["rc"], 0)
        self.assertNotIn("stdout", json.dumps(record))

    def test_a_docker_restart_is_announced_before_it_runs_and_reported_after(self):
        """W129: an alert to both coordinators before and after (ACTIVE is what their guard turns relay)."""
        hung = replace(HEALTHY, engine_answers=False, board_answers=False)
        self.home.mkdir(exist_ok=True)
        (self.home / "state.json").write_text(json.dumps({"consecutive": {"docker_unreachable": 2}, "incident_id": "devmain-1",
                                                          "incident_opened_at": 1}))
        seen = {}

        class Watcher(Recorder):
            def __call__(inner, argv, **kw):
                if list(argv) == ["docker", "desktop", "restart"]:
                    seen["active_at_restart"] = (self.home / "ACTIVE").read_text()
                    seen["notified_before"] = any(c[0] == "osascript" for c in inner.calls)
                return super().__call__(argv, **kw)
        d, r = self.pass_with(hung, runner=Watcher())
        self.assertEqual(d.action, "docker_restart")
        self.assertIn("about to restart Docker Desktop", seen["active_at_restart"])
        self.assertTrue(seen["notified_before"])
        after = (self.home / "ACTIVE").read_text()
        self.assertIn("action docker_restart rc=0", after)
        self.assertEqual(sum(1 for c in r.calls if c[0] == "osascript"), 2)   # before and after

    def test_under_memory_pressure_no_restart_and_the_alert_names_the_readings(self):
        hung = replace(HEALTHY, engine_answers=False, board_answers=False, memory_pressure=True,
                       memory_readings=("swap_used_pct=92", "fseventsd_mb=7100"))
        self.home.mkdir(exist_ok=True)
        (self.home / "state.json").write_text(json.dumps({"consecutive": {"docker_unreachable": 2}, "incident_id": "devmain-1",
                                                          "incident_opened_at": 1}))
        d, r = self.pass_with(hung)
        self.assertIsNone(d.action)
        self.assertFalse(any(c[0] == "docker" for c in r.calls))
        record = json.loads(next((self.home / "incidents").glob("*.json")).read_text())
        self.assertIn("fseventsd_mb=7100", record["passes"][-1]["reason"])

    def test_a_dry_run_docker_restart_announces_but_runs_nothing(self):
        hung = replace(HEALTHY, engine_answers=False, board_answers=False)
        self.home.mkdir(exist_ok=True)
        (self.home / "state.json").write_text(json.dumps({"consecutive": {"docker_unreachable": 2}, "incident_id": "devmain-1",
                                                          "incident_opened_at": 1}))
        d, r = self.pass_with(hung, dry_run=True)
        self.assertEqual(d.action, "docker_restart")
        self.assertFalse(any(c[0] == "docker" for c in r.calls))
        self.assertIn("(dry run)", (self.home / "ACTIVE").read_text())

    def test_recovery_clears_active_and_notifies(self):
        self.pass_with(DOWN)
        d, r = self.pass_with(replace(HEALTHY, observed_at=HEALTHY.observed_at + 60))
        self.assertEqual((d.verdict, d.reason), ("ok", "recovered"))
        self.assertFalse((self.home / "ACTIVE").exists())
        self.assertTrue(any(c[0] == "osascript" for c in r.calls))
        self.assertFalse(any(c[0] == "pb" for c in r.calls))

    def test_dry_run_runs_no_action_and_says_so(self):
        d, r = self.pass_with(DOWN, dry_run=True, primed=True)
        self.assertEqual(d.action, "kdcube_start")
        self.assertFalse(any(c[0] == "kdcube" for c in r.calls))
        record = json.loads(next((self.home / "incidents").glob("*.json")).read_text())
        self.assertTrue(record["passes"][0]["receipt"]["dry_run"])
        self.assertIn("(dry run)", (self.home / "ACTIVE").read_text())

    def test_window_lock_only_observes(self):
        (self.home).mkdir(exist_ok=True)
        (self.home / "WINDOW").write_text("window 3 START\n")
        d, r = self.pass_with(DOWN)
        self.assertEqual((d.verdict, d.action), ("window", None))
        self.assertFalse(any(c[0] == "kdcube" for c in r.calls))

    def test_a_stale_window_lock_alerts_and_still_never_acts(self):
        self.home.mkdir(exist_ok=True)
        (self.home / "WINDOW").write_text("kdcube-maintenance W105 2026-12-04T10:00:00Z 2026-12-04T10:30:00Z\n")
        d, r = self.pass_with(DOWN, primed=True)    # observed_at is far past 10:30Z + 30 min
        self.assertEqual((d.verdict, d.action), ("window", None))
        self.assertIn("window_lock_stale", d.warnings)
        self.assertTrue(any(c[0] == "osascript" for c in r.calls))
        self.assertFalse(any(c[0] == "kdcube" for c in r.calls))

    def test_a_fresh_window_lock_is_not_stale(self):
        self.assertFalse(run.window_lock_stale("p W1 2026-12-04T10:00:00Z 2026-12-04T10:30:00Z", 1796381100.0))  # 10:45Z: inside the 30-minute grace
        self.assertTrue(run.window_lock_stale("p W1 2026-12-04T10:00:00Z 2026-12-04T10:30:00Z", 1_796_400_000.0))
        self.assertFalse(run.window_lock_stale("malformed line", 1_796_400_000.0))

    def test_a_malformed_lock_warns_and_expires_four_hours_after_it_was_written(self):
        now = 1_796_400_000.0
        for line in ("", "window 3 START", "p W1 2026-12-04T10:00:00Z not-a-date"):
            with self.subTest(line=line):
                self.assertEqual(run.window_lock_warnings(line, now, now - 60), {"window_lock_malformed"})
                self.assertEqual(run.window_lock_warnings(line, now, now - (4 * 3600 + 31 * 60)),
                                 {"window_lock_malformed", "window_lock_stale"})
                self.assertEqual(run.window_lock_warnings(line, now, None), {"window_lock_malformed"})
        self.assertEqual(run.window_lock_warnings("p W1 2026-12-04T10:00:00Z 2026-12-04T10:30:00Z", 1796381100.0, None), set())

    def test_a_malformed_lock_alerts_once_and_still_never_acts(self):
        self.home.mkdir(exist_ok=True)
        (self.home / "WINDOW").write_text("\n")
        d, r = self.pass_with(DOWN, primed=True)
        self.assertEqual((d.verdict, d.action), ("window", None))
        self.assertIn("window_lock_malformed", d.warnings)
        self.assertTrue(any(c[0] == "osascript" and "WINDOW lock's line" in " ".join(c) for c in r.calls))
        self.assertFalse(any(c[0] == "kdcube" for c in r.calls))
        _, r2 = self.pass_with(replace(DOWN, observed_at=DOWN.observed_at + 60))
        self.assertFalse(any(c[0] == "osascript" for c in r2.calls))   # alerted once, not every pass

    def test_a_corrupt_state_file_starts_fresh(self):
        self.home.mkdir(exist_ok=True)
        (self.home / "state.json").write_text("{not json")
        d, _ = self.pass_with(HEALTHY)
        self.assertEqual(d.verdict, "ok")

    def test_a_warning_alerts_once_when_it_appears_and_never_acts(self):
        expiring = replace(HEALTHY, cert_days_left=25)
        d, r = self.pass_with(expiring)
        self.assertEqual((d.verdict, d.action), ("warn", None))
        self.assertTrue(any(c[0] == "osascript" for c in r.calls))
        _, r2 = self.pass_with(replace(expiring, observed_at=expiring.observed_at + 60))
        self.assertEqual(r2.calls, [])          # unchanged warning: no repeat alert
        self.assertFalse(any(c[0] in ("docker", "kdcube") for c in r.calls + r2.calls))

    def test_low_disk_is_raised_in_active_at_each_lower_band_and_cleared_on_recovery(self):
        """W288, 13 Dec 2026 00:52Z: the data volume filled (311 MiB free) while disk_low had been a warning on all
        6641 passes. Now each band crossing raises ACTIVE again, a pass in the same band raises nothing, and recovery
        clears it. The watch takes no disk action for it (the Go build cache cap is separate)."""
        gb = lambda gib: gib * 2 ** 30 / 1e9  # noqa: E731 - the check reads decimal GB
        t, raised, texts = HEALTHY.observed_at, [], []
        for i, gib in enumerate((19.5, 19.0, 9.5, 9.0, 4.5, 0.3, 0.3, 25.0)):
            d, r = self.pass_with(replace(HEALTHY, observed_at=t + 60 * i, disk_free_gb=gb(gib)))
            alerts = [c for c in r.calls if c[0] == "osascript"]
            raised.append(bool(alerts))
            texts.append(" ".join(" ".join(c) for c in alerts))
            self.assertFalse(any(c[0] in ("docker", "kdcube") for c in r.calls))
            if gib < 20:
                self.assertEqual((d.verdict, d.problems, d.action), ("incident", ("disk_low",), None))
                self.assertTrue((self.home / "ACTIVE").exists())
        self.assertEqual(raised, [True, False, True, False, True, False, False, True])
        self.assertIn("under 20 GiB", texts[0])
        self.assertIn("under 10 GiB", texts[2])
        self.assertIn("under 5 GiB", texts[4])
        self.assertIn("recovered", texts[7])
        self.assertFalse((self.home / "ACTIVE").exists())
        self.assertEqual(d.verdict, "ok")

    def test_low_disk_raises_again_inside_an_incident_opened_for_something_else(self):
        down = replace(HEALTHY, app_containers_running=False)
        self.pass_with(down)
        before = (self.home / "ACTIVE").read_text()
        _, r = self.pass_with(replace(down, observed_at=down.observed_at + 60, disk_free_gb=9.0))
        after = (self.home / "ACTIVE").read_text()
        self.assertNotEqual(before, after)
        self.assertIn("disk_low", after)
        self.assertIn("under 10 GiB", after)
        self.assertTrue(any(c[0] == "osascript" for c in r.calls))

    def test_a_docker_outage_inside_a_low_disk_incident_is_raised_and_so_is_its_recovery(self):
        """Review of W288: with disk_low holding the incident open, a Docker outage under memory pressure (so no restart
        receipt) raised nothing, and neither did its recovery."""
        low = replace(HEALTHY, disk_free_gb=15.0)
        self.pass_with(low)
        before = (self.home / "ACTIVE").read_text()
        out = replace(low, observed_at=low.observed_at + 60, engine_answers=False, memory_pressure=True)
        d, r = self.pass_with(out)
        self.assertEqual(d.problems, ("docker_unreachable", "memory_pressure", "disk_low"))
        active = (self.home / "ACTIVE").read_text()
        self.assertNotEqual(active, before)
        self.assertIn("new: docker_unreachable, memory_pressure", active)
        self.assertTrue(any(c[0] == "osascript" for c in r.calls))
        # The same outage on the next pass raises nothing new.
        _, r2 = self.pass_with(replace(out, observed_at=out.observed_at + 60))
        self.assertFalse(any(c[0] == "osascript" for c in r2.calls))
        # Docker back, the disk still low: the recovery is raised and the incident stays open for the disk.
        d3, r3 = self.pass_with(replace(low, observed_at=out.observed_at + 120))
        active = (self.home / "ACTIVE").read_text()
        self.assertEqual(d3.problems, ("disk_low",))
        self.assertIn("recovered: docker_unreachable, memory_pressure; still: disk_low", active)
        self.assertTrue(any(c[0] == "osascript" for c in r3.calls))

    def test_a_window_pass_inside_a_low_disk_incident_raises_nothing_new_afterwards(self):
        low = replace(HEALTHY, disk_free_gb=15.0)
        self.pass_with(low)
        (self.home / "WINDOW").write_text("quickstart W1 2026-12-13T00:00:00Z 2099-01-01T00:00:00Z\n")
        _, r = self.pass_with(replace(low, observed_at=low.observed_at + 60))
        (self.home / "WINDOW").unlink()
        _, r2 = self.pass_with(replace(low, observed_at=low.observed_at + 120))
        self.assertFalse(any(c[0] == "osascript" for c in r.calls + r2.calls))

    def test_the_low_disk_text_points_to_the_reclaim_steps(self):
        self.pass_with(replace(HEALTHY, disk_free_gb=15.0))
        active = (self.home / "ACTIVE").read_text()
        self.assertIn("After a refresh: reclaim and record", active)
        self.assertIn("install-meta.json", active)

    def test_docker_disk_warning_names_the_reading_and_the_procedure(self):
        d, r = self.pass_with(replace(HEALTHY, vm_disk_free_gb=3.3))
        self.assertEqual((d.verdict, d.action), ("warn", None))
        alert = " ".join(" ".join(c) for c in r.calls if c[0] == "osascript")
        self.assertIn("Docker's disk 3.3 GB free (< 14 GB", alert)
        self.assertFalse(any(c[0] in ("docker", "kdcube") for c in r.calls))

    def test_action_commands_are_exactly_the_safe_set(self):
        self.assertEqual(set(run.ACTION_COMMANDS), {"kdcube_start", "docker_restart"})
        self.assertEqual(run.ACTION_COMMANDS["docker_restart"](self.cfg), ["docker", "desktop", "restart"])
        flat = " ".join(" ".join(f(self.cfg)) for f in run.ACTION_COMMANDS.values())
        for forbidden in ("refresh", "prune", "rm ", "rollback", "--replace-card"):
            self.assertNotIn(forbidden, flat)


if __name__ == "__main__":
    unittest.main()
