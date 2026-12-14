"""Every command the watch runs is bounded (14 Dec 2026, dev-main: a full disk, Docker hung, and the watch's own Docker
Desktop restart ran out its 300 s while a person restarted Docker by hand). These tests put a fake Docker CLI on PATH
that hangs, and one that leaves a grandchild holding its output, as a CLI plugin can."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_watch import checks, run  # noqa: E402
from devmain_watch.decide import Checks, State, decide  # noqa: E402

# Answers `docker info` at once; hangs on every other subcommand, after starting a grandchild that keeps stdout open.
FAKE_DOCKER = """#!/bin/sh
case "$1" in
  info) echo 27.3.1; exit 0 ;;
esac
( sleep 300 ) &
echo "$!" >> "$FAKE_DOCKER_PIDS"
sleep 300
"""
HANGS = "#!/bin/sh\n( sleep 300 ) &\necho \"$!\" >> \"$FAKE_DOCKER_PIDS\"\nsleep 300\n"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A killed child of ours can linger as a zombie until reaped; a zombie is not running.
    return "Z" not in os.popen(f"ps -o stat= -p {pid}").read()


class FakeBin:
    def __init__(self, test: unittest.TestCase, **scripts: str):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.pids = self.dir / "pids"
        self.pids.write_text("")
        for name, body in scripts.items():
            path = self.dir / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        env = mock.patch.dict(os.environ, {"PATH": f"{self.dir}{os.pathsep}{os.environ['PATH']}",
                                           "FAKE_DOCKER_PIDS": str(self.pids)})
        env.start()
        test.addCleanup(env.stop)
        test.addCleanup(self.kill_leftovers)

    def grandchildren(self) -> list[int]:
        return [int(p) for p in self.pids.read_text().split()]

    def kill_leftovers(self):
        for pid in self.grandchildren():
            try:
                os.kill(pid, 9)
            except OSError:
                pass


def short(real):
    """The watch's own timeouts (8 to 15 s), cut to one second so a hanging fake costs the suite seconds, not minutes."""
    return lambda argv, timeout: real(argv, min(timeout, 1.0))


class BoundedRunTest(unittest.TestCase):
    def test_a_hanging_command_returns_timed_out_and_its_whole_group_is_killed(self):
        fake = FakeBin(self, docker=HANGS)
        started = time.monotonic()
        rc, out = checks.bounded_run(["docker", "ps"], timeout=1)
        took = time.monotonic() - started
        self.assertEqual((rc, out), (checks.TIMED_OUT, ""))
        self.assertLess(took, 1 + checks.REAP_SECONDS + 1)
        time.sleep(0.2)
        self.assertTrue(fake.grandchildren())
        self.assertFalse([p for p in fake.grandchildren() if alive(p)], "the grandchild holding stdout was left running")

    def test_a_missing_binary_is_not_run_never_an_exception(self):
        self.assertEqual(checks.bounded_run(["no-such-binary-devmain-watch"], timeout=1), (checks.NOT_RUN, ""))

    def test_output_and_exit_code_come_back(self):
        self.assertEqual(checks.bounded_run(["sh", "-c", "echo hi; exit 3"], timeout=5), (3, "hi\n"))


class GatherUnderAHungDockerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        missing = Path(tmp.name) / "missing"
        self.cfg = checks.Config(board_url="http://127.0.0.1:9/", vault_server_cert=missing, vault_client_cert=missing,
                                 docker_backend_log=missing, data_volume=Path(tmp.name))

    def test_docker_that_answers_info_then_hangs_is_unreachable_never_stack_down(self):
        """An empty `docker ps` from a hung engine must not read as the stack being down: that would run
        `kdcube start` against a hung Docker."""
        FakeBin(self, docker=FAKE_DOCKER)
        started = time.monotonic()
        with mock.patch.object(checks, "_run", short(checks._run)):
            observed = checks.gather(self.cfg)
        self.assertLess(time.monotonic() - started, 30)
        self.assertFalse(observed.engine_answers)
        self.assertFalse(observed.app_containers_running)
        self.assertIsNone(observed.vm_disk_free_gb)
        d = decide(observed, State())
        self.assertIn("docker_unreachable", d.problems)
        self.assertNotIn("stack_down", d.problems)

    def test_docker_that_hangs_on_info_is_unreachable(self):
        FakeBin(self, docker=HANGS)
        with mock.patch.object(checks, "_run", short(checks._run)):
            observed = checks.gather(self.cfg)
        self.assertFalse(observed.engine_answers)
        self.assertIn("docker_unreachable", decide(observed, State()).problems)


class RestartTimeoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cfg = checks.Config()
        self.hung = Checks(observed_at=1_797_000_000.0, engine_answers=False, board_answers=False, cert_days_left=90,
                           disk_free_gb=30, memory_pressure=False)
        (self.home / "state.json").write_text(json.dumps({"consecutive": {"docker_unreachable": 2},
                                                          "incident_id": "devmain-1", "incident_opened_at": 1}))

    def test_the_real_runner_bounds_the_restart_and_hands_off_when_it_times_out(self):
        fake = FakeBin(self, docker=HANGS, osascript="#!/bin/sh\nexit 0\n")
        with mock.patch.dict(run.ACTION_TIMEOUTS, {"docker_restart": 1}):
            started = time.monotonic()
            d = run.one_pass(self.cfg, self.home, gather=lambda cfg: self.hung, go_cache=lambda: None)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(d.verdict, "handed_off")
        self.assertTrue(d.state.handed_off)
        active = (self.home / "ACTIVE").read_text()
        self.assertIn("handed_off", active)
        self.assertIn("timed out", active)
        receipt = json.loads(next((self.home / "incidents").glob("*.json")).read_text())["passes"][-1]["receipt"]
        self.assertEqual((receipt["action"], receipt["rc"], receipt["timed_out"]), ("docker_restart", 124, True))
        self.assertFalse([p for p in fake.grandchildren() if alive(p)])

        # The next pass, Docker still down and past the cooldown: no second restart, still handed off.
        later = replace(self.hung, observed_at=self.hung.observed_at + 3600)
        calls = []
        d2 = run.one_pass(self.cfg, self.home, gather=lambda cfg: later, go_cache=lambda: None,
                          runner=lambda argv, **kw: calls.append(list(argv)))
        self.assertEqual((d2.verdict, d2.action), ("handed_off", None))
        self.assertNotIn(["docker", "desktop", "restart"], calls)

    def test_a_restart_that_finishes_with_an_error_is_not_handed_off_at_once(self):
        """Only a timeout hands off at once; a failed restart keeps the attempt limit (three, then a person)."""
        class Fails:
            def __call__(self, argv, **kw):
                import subprocess
                return subprocess.CompletedProcess(argv, 1 if argv[0] == "docker" else 0)
        d = run.one_pass(self.cfg, self.home, gather=lambda cfg: self.hung, go_cache=lambda: None, runner=Fails())
        self.assertEqual(d.verdict, "incident")
        self.assertFalse(d.state.handed_off)

    def test_restart_bound_is_well_under_the_old_300_seconds(self):
        self.assertLessEqual(run.ACTION_TIMEOUTS["docker_restart"], 150)


class FullDiskTest(unittest.TestCase):
    """Nothing the watch writes before its action may stop the pass: on 14 Dec 2026 the disk was full when Docker hung."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cfg = checks.Config()
        # Docker down for the third pass, and the host disk low, so the Go cache is read before the pass decides.
        self.hung = Checks(observed_at=1_797_000_000.0, engine_answers=False, board_answers=False, cert_days_left=90,
                           disk_free_gb=0.5, memory_pressure=False)
        (self.home / "state.json").write_text(json.dumps({"consecutive": {"docker_unreachable": 2},
                                                          "incident_id": "devmain-1", "incident_opened_at": 1}))
        self.real_save = run.save_json

    def full_for(self, *names):
        def save(path, value):
            if path.name in names:
                raise OSError(28, "No space left on device")
            return self.real_save(path, value)
        return mock.patch.object(run, "save_json", save)

    def test_a_go_cache_file_that_cannot_be_written_still_decides_acts_and_reports_the_reading(self):
        calls = []
        runner = lambda argv, **kw: calls.append(list(argv)) or __import__("subprocess").CompletedProcess(argv, 0)  # noqa: E731
        with self.full_for("go_cache.json"):
            d = run.one_pass(self.cfg, self.home, gather=lambda cfg: self.hung, go_cache=lambda: 17.0, runner=runner)
        self.assertEqual(d.action, "docker_restart")
        self.assertIn(["docker", "desktop", "restart"], calls)
        self.assertFalse((self.home / "go_cache.json").exists())
        record = json.loads(next((self.home / "incidents").glob("*.json")).read_text())
        self.assertEqual(record["passes"][-1]["checks"]["go_cache_gb"], 17.0)

    def test_an_announcement_that_cannot_be_written_still_restarts(self):
        calls = []
        runner = lambda argv, **kw: calls.append(list(argv)) or __import__("subprocess").CompletedProcess(argv, 0)  # noqa: E731
        real_write = Path.write_text
        def write(path, *a, **kw):
            if path.name == "ACTIVE" and not calls:
                raise OSError(28, "No space left on device")
            return real_write(path, *a, **kw)
        with mock.patch.object(Path, "write_text", write):
            d = run.one_pass(self.cfg, self.home, gather=lambda cfg: self.hung, go_cache=lambda: None, runner=runner)
        self.assertEqual(d.action, "docker_restart")
        self.assertIn(["docker", "desktop", "restart"], calls)
        self.assertTrue(any(c[0] == "osascript" for c in calls))

    def test_probes_need_no_disk(self):
        """Output comes through a pipe: a probe never creates a file, so a full disk cannot fail it."""
        with mock.patch("tempfile.TemporaryFile", side_effect=OSError(28, "No space left on device")), \
             mock.patch("tempfile.mkstemp", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(checks.bounded_run(["sh", "-c", "echo 27.3.1"], timeout=5), (0, "27.3.1\n"))


class GoCacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cfg = checks.Config()
        self.low = Checks(observed_at=1_797_000_000.0, engine_answers=True, cert_days_left=90, disk_free_gb=8.0)

    def test_go_cache_size_is_read_from_go_env_and_du(self):
        cache = self.home / "go-build"
        cache.mkdir()
        (cache / "blob").write_bytes(b"x" * 300_000)
        FakeBin(self, go=f"#!/bin/sh\necho {cache}\n")
        gb = checks.go_cache_gb()
        self.assertIsNotNone(gb)
        self.assertGreater(gb, 0.0002)

    def test_go_off_or_missing_reads_as_unknown(self):
        FakeBin(self, go="#!/bin/sh\necho off\n")
        self.assertIsNone(checks.go_cache_gb())

    def test_low_disk_alert_names_the_go_cache_and_it_is_read_at_most_every_ten_minutes(self):
        reads = []
        measure = lambda: reads.append(1) or 17.2  # noqa: E731
        d = run.one_pass(self.cfg, self.home, gather=lambda cfg: self.low, go_cache=measure,
                         runner=lambda argv, **kw: None)
        self.assertIn("disk_low", d.problems)
        self.assertIn("Go build cache 17.2 GB", (self.home / "ACTIVE").read_text())
        self.assertIn("Go build cache 17.2 GB", d.reason)
        record = json.loads(next((self.home / "incidents").glob("*.json")).read_text())
        self.assertEqual(record["passes"][-1]["checks"]["go_cache_gb"], 17.2)
        run.one_pass(self.cfg, self.home, gather=lambda cfg: replace(self.low, observed_at=self.low.observed_at + 60),
                     go_cache=measure, runner=lambda argv, **kw: None)
        self.assertEqual(len(reads), 1)
        run.one_pass(self.cfg, self.home, gather=lambda cfg: replace(self.low, observed_at=self.low.observed_at + 700),
                     go_cache=measure, runner=lambda argv, **kw: None)
        self.assertEqual(len(reads), 2)

    def test_go_cache_is_not_read_while_the_disk_has_room(self):
        reads = []
        roomy = replace(self.low, disk_free_gb=60.0)
        run.one_pass(self.cfg, self.home, gather=lambda cfg: roomy, go_cache=lambda: reads.append(1),
                     runner=lambda argv, **kw: None)
        self.assertEqual(reads, [])


if __name__ == "__main__":
    unittest.main()
