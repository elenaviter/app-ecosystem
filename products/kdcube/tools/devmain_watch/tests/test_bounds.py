"""Every command the watch runs is bounded (14 Dec 2026, dev-main: a full disk, Docker hung, and the watch's own Docker
Desktop restart ran out its 300 s while a person restarted Docker by hand). These tests put a fake Docker CLI on PATH
that hangs, and one that leaves a grandchild holding its output, as a CLI plugin can."""
from __future__ import annotations

import json
import os
import stat
import subprocess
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
            d = run.one_pass(self.cfg, self.home, gather=lambda cfg: self.hung, go_cache=lambda: 17.0, runner=runner,
                             processes=NO_PS)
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


# The process list cannot be read: no Go build cache trim, whatever the host runs (tests stay independent of it).
NO_PS = lambda: (1, "")  # noqa: E731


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
        d = run.one_pass(self.cfg, self.home, gather=lambda cfg: self.low, go_cache=measure, processes=NO_PS,
                         runner=lambda argv, **kw: None)
        self.assertIn("disk_low", d.problems)
        self.assertIn("Go build cache 17.2 GB", (self.home / "ACTIVE").read_text())
        self.assertIn("Go build cache 17.2 GB", d.reason)
        record = json.loads(next((self.home / "incidents").glob("*.json")).read_text())
        self.assertEqual(record["passes"][-1]["checks"]["go_cache_gb"], 17.2)
        run.one_pass(self.cfg, self.home, gather=lambda cfg: replace(self.low, observed_at=self.low.observed_at + 60),
                     go_cache=measure, runner=lambda argv, **kw: None, processes=NO_PS)
        self.assertEqual(len(reads), 1)
        run.one_pass(self.cfg, self.home, gather=lambda cfg: replace(self.low, observed_at=self.low.observed_at + 700),
                     go_cache=measure, runner=lambda argv, **kw: None, processes=NO_PS)
        self.assertEqual(len(reads), 2)

    def test_go_cache_is_read_on_a_roomy_disk_for_the_cap_but_no_alert_names_it(self):
        reads = []
        roomy = replace(self.low, disk_free_gb=60.0)
        run.one_pass(self.cfg, self.home, gather=lambda cfg: roomy, go_cache=lambda: reads.append(1) or 0.5, processes=NO_PS,
                     runner=lambda argv, **kw: None)
        self.assertEqual(reads, [1])
        self.assertFalse((self.home / "ACTIVE").exists())


class GoCacheCapTest(unittest.TestCase):
    """W365: over the cap, outside any window and with no Go build running, the watch runs `go clean -cache` and
    records what it freed; below the cap, inside a window or while a Go build runs it stays still."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cfg = checks.Config()
        self.roomy = Checks(observed_at=1_797_000_000.0, engine_answers=True, cert_days_left=90, disk_free_gb=60.0)

    def runner(self, *, clean_rc=0):
        calls = []

        def run_(argv, **kw):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, clean_rc if argv[:3] == ["go", "clean", "-cache"] else 0,
                                               stdout="", stderr="")
        return calls, run_

    # `ps -axo etime=,command=` as dev-main showed it on 17 Dec: a PM Center viewer up 3 h as `go run`.
    IDLE_PS = (0, "03:04:31 /opt/homebrew/bin/go run -C /x/applications/src/project-mgmt@1-0 ./viewer/launcher/cmd/run-live\n"
                  "   12:01 /usr/bin/python3 -m devmain_watch.run\n")

    def sizes(self, *values):
        seq = list(values)
        return lambda: seq.pop(0) if len(seq) > 1 else seq[0]

    def one(self, checks_, runner, go_cache, processes=None, **kw):
        ps = processes or (lambda: self.IDLE_PS)
        return run.one_pass(self.cfg, self.home, gather=lambda cfg: checks_, runner=runner, go_cache=go_cache,
                            processes=ps, **kw)

    def trims(self):
        path = self.home / "go_cache_trims.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_over_the_cap_it_cleans_the_build_cache_and_records_what_it_freed(self):
        calls, runner = self.runner()
        self.one(self.roomy, runner, self.sizes(4.3, 0.01))
        self.assertIn(["go", "clean", "-cache"], calls)
        self.assertNotIn(["go", "clean", "-modcache"], calls)
        [trim] = self.trims()
        self.assertEqual((trim["before_gb"], trim["after_gb"], trim["freed_gb"], trim["rc"]), (4.3, 0.01, 4.29, 0))
        self.assertEqual(trim["cap_gb"], run.GO_CACHE_CAP_GB)
        self.assertEqual(json.loads((self.home / "go_cache.json").read_text())["gb"], 0.01)

    def test_below_the_cap_it_stays_still(self):
        calls, runner = self.runner()
        self.one(self.roomy, runner, self.sizes(run.GO_CACHE_CAP_GB - 0.1))
        self.assertFalse(any(c[:2] == ["go", "clean"] for c in calls))
        self.assertEqual(self.trims(), [])

    def test_inside_a_window_lock_it_stays_still(self):
        (self.home / "WINDOW").write_text("quickstart-works W1 2026-12-17T21:00:00Z 2099-01-01T00:00:00Z\n")
        calls, runner = self.runner()
        self.one(self.roomy, runner, self.sizes(9.0))
        self.assertFalse(any(c[:2] == ["go", "clean"] for c in calls))
        self.assertEqual(self.trims(), [])

    def test_while_a_window_process_runs_it_stays_still(self):
        calls, runner = self.runner()
        self.one(replace(self.roomy, window_process=True), runner, self.sizes(9.0))
        self.assertFalse(any(c[:2] == ["go", "clean"] for c in calls))

    def test_while_a_go_build_runs_or_that_is_unknown_it_stays_still(self):
        cases = {
            "go test started 2 minutes ago": (0, "   02:00 /opt/homebrew/bin/go test ./...\n"),
            "go build started 9 minutes ago": (0, "   09:59 go build -o pb ./cmd/pb\n"),
            "go run still compiling": (0, "      05 /opt/homebrew/bin/go run ./cmd/x\n"),
            "an age that does not parse": (0, "  ?? go install ./...\n"),
            "ps failed": (1, ""),
            "ps timed out": (124, ""),
        }
        for name, listing in cases.items():
            with self.subTest(name):
                calls, runner = self.runner()
                self.one(self.roomy, runner, self.sizes(9.0), processes=lambda listing=listing: listing)
                self.assertFalse(any(c[:2] == ["go", "clean"] for c in calls))

    def test_a_long_lived_go_run_or_go_test_does_not_block_the_trim(self):
        """dev-main, 17 Dec: two `go run` PM Center viewers up 3 h would have kept the cap from ever trimming."""
        listing = (0, "03:04:31 /opt/homebrew/bin/go run -C /x ./viewer/launcher/cmd/run-live\n"
                      "1-02:00:00 go test ./slow/...\n   10:00 go build ./...\n")
        calls, runner = self.runner()
        self.one(self.roomy, runner, self.sizes(9.0, 0.1), processes=lambda: listing)
        self.assertIn(["go", "clean", "-cache"], calls)

    def test_etime_parses_every_ps_form(self):
        self.assertEqual(run._etime_seconds("05"), 5)
        self.assertEqual(run._etime_seconds("12:01"), 721)
        self.assertEqual(run._etime_seconds("03:04:31"), 11071)
        self.assertEqual(run._etime_seconds("1-02:00:00"), 93600)
        self.assertIsNone(run._etime_seconds("??"))

    def test_not_in_a_pass_that_runs_a_recovery_action(self):
        (self.home / "state.json").write_text(json.dumps(
            {"consecutive": {"stack_down": 2, "board_down": 2}, "incident_id": "devmain-1", "incident_opened_at": 1}))
        calls, runner = self.runner()
        d = self.one(replace(self.roomy, app_containers_running=False, board_answers=False), runner, self.sizes(9.0))
        self.assertEqual(d.action, "kdcube_start")
        self.assertFalse(any(c[:2] == ["go", "clean"] for c in calls))

    def test_at_most_once_every_ten_minutes_even_when_it_fails(self):
        calls, runner = self.runner(clean_rc=1)
        self.one(self.roomy, runner, self.sizes(9.0))
        self.one(replace(self.roomy, observed_at=self.roomy.observed_at + 60), runner, self.sizes(9.0))
        self.assertEqual(sum(c[:2] == ["go", "clean"] for c in calls), 1)
        self.one(replace(self.roomy, observed_at=self.roomy.observed_at + 700), runner, self.sizes(9.0))
        self.assertEqual(sum(c[:2] == ["go", "clean"] for c in calls), 2)
        self.assertEqual([t["rc"] for t in self.trims()], [1, 1])

    def test_dry_run_records_what_it_would_trim_and_runs_nothing(self):
        calls, runner = self.runner()
        self.one(self.roomy, runner, self.sizes(5.0), dry_run=True)
        self.assertFalse(any(c[:2] == ["go", "clean"] for c in calls))
        [trim] = self.trims()
        self.assertTrue(trim["dry_run"])
        self.assertEqual(trim["before_gb"], 5.0)


class GoCacheCapDocsTest(unittest.TestCase):
    """The watch README and the runtime profile name the same cap; the installed agent can find `go`."""

    def test_the_installed_agent_has_go_on_its_path(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import install  # noqa: E402
        fake = {"go": "/opt/somewhere/bin/go"}
        with mock.patch.object(install.shutil, "which", lambda name: fake.get(name)):
            env = install.plist(False, "/usr/bin/python3", Path("/tmp/h"))["EnvironmentVariables"]["PATH"]
        self.assertIn("/opt/somewhere/bin", env.split(":"))

    def test_readme_and_runtime_profile_say_the_same_cap(self):
        here = Path(__file__).resolve()
        readme = (here.parents[1] / "README.md").read_text()
        profile = (here.parents[3] / "procedures" / "runtime-profile-maintainer.md").read_text()
        cap = f"{run.GO_CACHE_CAP_GB:g} GB"
        self.assertIn(f"Go build cache over {cap}", readme)
        step = profile[profile.index("Bound the shared Go build cache"):]
        step = step[:step.index("\n\n")]
        self.assertIn(f"Bound the shared Go build cache at {cap}", step)
        self.assertNotIn("8 GB", step)

if __name__ == "__main__":
    unittest.main()
