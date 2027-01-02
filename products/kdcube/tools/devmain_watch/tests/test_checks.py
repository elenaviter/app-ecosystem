"""The check parsers, against output captured on dev-main on 2026-12-04."""
from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_watch import checks  # noqa: E402

PROJECT = "custom-ui-managed-infra"
PS_AFTER_DOCKER_RESTART = """custom-ui-managed-infra-web-proxy-1\tRestarting (1) 23 seconds ago
custom-ui-managed-infra-web-ui-1\tUp 3 minutes
custom-ui-managed-infra-chat-ingress-1\tExited (0) 3 minutes ago
custom-ui-managed-infra-chat-proc-1\tExited (255) 3 minutes ago
custom-ui-managed-infra-metrics-1\tExited (0) 3 minutes ago
custom-ui-managed-infra-clamav-1\tUp 3 minutes (healthy)
custom-ui-managed-infra-kdcube-secrets-1\tUp 3 minutes (healthy)
kdcube-local-postgres\tUp 35 hours (healthy)"""
PS_HEALTHY = """custom-ui-managed-infra-chat-proc-1\tUp 22 seconds (healthy)
custom-ui-managed-infra-chat-ingress-1\tUp 17 seconds
custom-ui-managed-infra-metrics-1\tUp 23 seconds
custom-ui-managed-infra-web-proxy-1\tUp 17 seconds
custom-ui-managed-infra-kdcube-secrets-1\tUp 30 seconds (healthy)"""
BACKEND_LOG_HUNG = """[2026-12-04T11:47:29.265947546Z][com.docker.backend.kmsg] virtio_net virtio0 eth0: TX timeout on queue: 0, sq: output.0, vq: 0x1, name: output.0, 701662000 usecs ago  SUBSYSTEM=virtio
[2026-12-04T11:47:29.812663000Z][com.docker.backend.apiproxy] still dialing 192.168.65.7:2375 after 3.614551375s: connect tcp 192.168.65.7:2376: no route to host"""


class ParserTest(unittest.TestCase):
    def test_container_states_after_the_docker_restart(self):
        states = checks.parse_container_states(PS_AFTER_DOCKER_RESTART, PROJECT)
        self.assertNotIn("kdcube-local-postgres", states)
        self.assertFalse(checks.is_up(states["chat-proc"]))
        self.assertFalse(checks.is_up(states["web-proxy"]))
        self.assertTrue(checks.is_healthy(states["kdcube-secrets"]))
        self.assertFalse(all(checks.is_up(states.get(s)) for s in checks.APP_CONTAINERS))

    def test_a_healthy_stack(self):
        states = checks.parse_container_states(PS_HEALTHY, PROJECT)
        self.assertTrue(all(checks.is_up(states.get(s)) for s in checks.APP_CONTAINERS))
        self.assertTrue(checks.is_healthy(states["chat-proc"]))

    def test_an_unhealthy_container_is_running_but_not_healthy(self):
        """An unhealthy chat-proc is service_unhealthy (a person), never stack_down (kdcube start)."""
        self.assertTrue(checks.is_up("Up 5 minutes (unhealthy)"))
        self.assertFalse(checks.is_healthy("Up 5 minutes (unhealthy)"))
        self.assertFalse(checks.is_healthy("Up 10 seconds (health: starting)"))

    def test_vm_network_hang_is_recognised(self):
        self.assertTrue(checks.vm_network_hung(BACKEND_LOG_HUNG))
        self.assertFalse(checks.vm_network_hung("[..][com.docker.backend.ipc] GET /backend/state"))

    def test_pool_exhaustion_count(self):
        log = "redis.exceptions.ConnectionError: Too many connections\nINFO ok\nToo many connections\n"
        self.assertEqual(checks.count_pool_exhaustion(log), 2)
        self.assertEqual(checks.count_pool_exhaustion("INFO ok\n"), 0)

    def test_certificate_end_date(self):
        when = checks.parse_not_after("notAfter=Mar  4 11:10:17 2027 GMT\n")
        self.assertEqual(when, dt.datetime(2027, 3, 4, 11, 10, 17, tzinfo=dt.timezone.utc))
        self.assertIsNone(checks.parse_not_after("unable to load certificate"))

    def test_board_answer_needs_no_session(self):
        """401 "Bearer access token is required" comes from the board app itself: it answers."""
        self.assertTrue(checks.board_answer_from_status(401))
        self.assertTrue(checks.board_answer_from_status(200))
        for down in (0, 404, 502, 503):     # 0: curl printed 000 (refused or timed out)
            self.assertFalse(checks.board_answer_from_status(down))
        self.assertIsNone(checks.board_answer_from_status(None))

    def test_the_tunnel_is_up_only_when_ngrok_leads_to_its_port(self):
        up = '{"tunnels":[{"config":{"addr":"http://localhost:18080"}}]}'
        self.assertTrue(checks.ngrok_carries(up, 18080))
        for other in ('{"tunnels":[]}', '{"tunnels":[{"config":{"addr":"localhost:3478"}}]}', "", "[]"):
            self.assertFalse(checks.ngrok_carries(other, 18080), other)

    def test_no_tunnel_set_up_is_unknown_not_down(self):
        self.assertIsNone(checks.tunnel_up(checks.Config(tunnel_config=Path("/nonexistent"))))

    def test_a_tunnel_nobody_runs_is_down(self):
        self.assertIs(checks.tunnel_up(checks.Config(tunnel_config=Path(__file__), tunnel_port=1)), False)

    def test_window_processes(self):
        self.assertTrue(checks.window_process_running("/usr/bin/python3 /x/bin/kdcube refresh --workdir /w --build\n"))
        self.assertTrue(checks.window_process_running("docker compose -p custom-ui-managed-infra up -d\n"))
        self.assertTrue(checks.window_process_running("docker buildx build .\n"))
        self.assertFalse(checks.window_process_running("/usr/bin/python3 -m devmain_watch.run --dry-run\n"))
        self.assertFalse(checks.window_process_running("kdcube info --workdir /w\n"))


class DockerDiskTest(unittest.TestCase):
    def test_df_inside_chat_proc_reads_free_gb(self):
        """dev-main's chat-proc, 2026-12-06 about 16:40Z (df -h prints this as 16G, in GiB)."""
        text = ("Filesystem     1024-blocks     Used Available Capacity Mounted on\n"
                "overlay           61202244 42003676  16057244      73% /\n")
        self.assertAlmostEqual(checks.parse_df_free_gb(text), 16.44, places=2)

    def test_unreadable_df_is_unknown(self):
        for text in ("", "Filesystem 1024-blocks Used Available Capacity Mounted on\n", "overlay x y z\n" * 2):
            self.assertIsNone(checks.parse_df_free_gb(text))


class GatherTest(unittest.TestCase):
    def test_gather_degrades_to_failed_checks_without_raising(self):
        """No docker, no pb, no openssl on PATH: every check fails closed, nothing raises."""
        import os
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            c = checks.gather(checks.Config(docker_backend_log=Path("/nonexistent")), now=1_796_400_000.0)
        self.assertFalse(c.engine_answers)
        self.assertFalse(c.app_containers_running)
        self.assertIsNone(c.board_answers)        # no curl: unknown, never "down"
        self.assertIsNone(c.cert_days_left)

    def test_missing_probe_setting_leaves_other_checks_running(self):
        with (
            mock.patch.object(checks, "DEFAULT_PROBE_URL", Path("/nonexistent/board-url.txt")),
            mock.patch.object(checks, "_run", return_value=(checks.NOT_RUN, "")) as run,
        ):
            config = checks.Config(tunnel_config=Path("/nonexistent/tunnel"))
            observed = checks.gather(config)
        commands = [call.args[0][0] for call in run.call_args_list]
        self.assertIn("docker", commands)
        self.assertNotIn("curl", commands)
        self.assertIsNone(observed.board_answers)


class MemoryTest(unittest.TestCase):
    """Quickstart's condition 1: read memory before a Docker restart (vm_stat, sysctl vm.swapusage, fseventsd)."""

    VM_STAT = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:                                3200.\n"
               "Pages active:                            732586.\n")

    def test_the_parsers_read_real_output(self):
        from devmain_watch import checks
        self.assertAlmostEqual(checks.parse_vm_free_mb(self.VM_STAT), 50.0)
        self.assertEqual(checks.parse_swapusage("vm.swapusage: total = 19968.00M  used = 18432.00M  free = 1536.00M  (encrypted)"),
                         (18432.0, 19968.0))
        self.assertAlmostEqual(checks.parse_rss_mb("7270400\n  10608\n"), 7100.0)
        self.assertIsNone(checks.parse_rss_mb(""))
        self.assertIsNone(checks.parse_swapusage("garbage"))

    def test_the_2_3_dec_readings_are_pressure_and_today_s_are_not(self):
        from devmain_watch import checks
        pressure, readings = checks.memory_state((18432.0, 19968.0), 7100.0, 4, 50.0)
        self.assertTrue(pressure)
        self.assertEqual(readings, ("swap_used_pct=92", "fseventsd_mb=7100", "pressure_level=4", "free_mb=50"))
        calm, _ = checks.memory_state((4800.0, 6144.0), 9.0, 1, 134.0)      # dev-main on 4 Dec: 78 % swap, normal
        self.assertFalse(calm)

    def test_each_signal_alone_is_pressure(self):
        from devmain_watch import checks
        self.assertTrue(checks.memory_state((900.0, 1000.0), None, None, None)[0])     # swap 90 %
        self.assertTrue(checks.memory_state(None, 2048.0, None, None)[0])              # fseventsd 2 GB
        self.assertTrue(checks.memory_state(None, None, 2, None)[0])                   # kernel warning

    def test_nothing_readable_is_unknown_not_calm(self):
        from devmain_watch import checks
        self.assertIsNone(checks.memory_state(None, None, None, 120.0)[0])          # free pages alone never decide


if __name__ == "__main__":
    unittest.main()
