"""The decision rules, replaying dev-main's two outages of 2026-12-04 and the limits around them."""
from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_watch.decide import (ACTION_COOLDOWN_SECONDS, MAX_ATTEMPTS_PER_INCIDENT, Checks, State,  # noqa: E402
                                  decide, disk_band, disk_band_lowered)

T0 = 1_796_400_000.0
HEALTHY = Checks(observed_at=T0, engine_answers=True, cert_days_left=90, disk_free_gb=30)


def run(passes, *, state=None, window_open=False):
    """Feed consecutive passes (one minute apart) and return every decision."""
    state, out = state or State(), []
    for i, checks in enumerate(passes):
        d = decide(replace(checks, observed_at=T0 + 60 * i), state, window_open=window_open)
        out.append(d)
        state = d.state
    return out


class HealthyTest(unittest.TestCase):
    def test_a_healthy_pass_is_ok_with_no_incident(self):
        d = decide(HEALTHY, State())
        self.assertEqual((d.verdict, d.action, d.state), ("ok", None, State()))

    def test_warnings_never_act(self):
        d = decide(replace(HEALTHY, cert_days_left=25, vm_disk_free_gb=3.0), State())
        self.assertEqual(d.verdict, "warn")
        self.assertEqual(set(d.warnings), {"vault_cert_expiring", "vm_disk_low"})
        self.assertIsNone(d.action)

    def test_docker_disk_under_the_refresh_gate_warns_and_never_acts(self):
        """2026-12-06 14:58:11Z: 3.3 GB free in Docker's disk at the bottom of a refresh, under the 14 GB one needs."""
        d = decide(replace(HEALTHY, vm_disk_free_gb=3.3), State())
        self.assertEqual((d.verdict, d.warnings, d.action), ("warn", ("vm_disk_low",), None))

    def test_just_under_the_gate_warns(self):
        self.assertEqual(decide(replace(HEALTHY, vm_disk_free_gb=13.9), State()).warnings, ("vm_disk_low",))

    def test_docker_disk_at_the_gate_or_unread_is_no_warning(self):
        for free in (14.0, 16.0, None):
            self.assertEqual(decide(replace(HEALTHY, vm_disk_free_gb=free), State()).warnings, ())


class TodaysOutagesTest(unittest.TestCase):
    def test_docker_vm_network_hang_restarts_docker_desktop_on_the_third_pass(self):
        """11:35Z: the engine stops answering (virtio_net TX timeout). W129: the operator answered "yes"; the restart
        comes on the third consecutive failed pass."""
        hung = replace(HEALTHY, engine_answers=False, vm_network_hung=True, board_answers=False)
        decisions = run([hung] * 3)
        self.assertEqual([d.action for d in decisions], [None, None, "docker_restart"])
        self.assertEqual(decisions[-1].problems[0], "docker_unreachable")

    def test_after_a_host_restart_docker_comes_back_and_then_the_stack(self):
        """22 Dec 2026, 23:49Z: the watch started Docker on its third pass, then refused to start the stack, because one
        cooldown covered both actions."""
        off = replace(HEALTHY, engine_answers=False, board_answers=False, tunnel_up=False)
        down = replace(HEALTHY, app_containers_running=False, board_answers=False, tunnel_up=False)
        decisions = run([off] * 3 + [down] * 4)
        self.assertEqual([d.action for d in decisions],
                         [None, None, "docker_restart", None, None, "kdcube_start", None])
        self.assertIn("kdcube_start ran 60 s ago", decisions[-1].reason)
        self.assertEqual(decisions[-1].state.attempts, 2)

    def test_docker_is_not_restarted_again_soon_because_the_stack_was_started_between(self):
        off = replace(HEALTHY, engine_answers=False)
        down = replace(HEALTHY, app_containers_running=False)
        decisions = run([off] * 3 + [down] * 3 + [off] * 4)
        self.assertEqual([d.action for d in decisions if d.action], ["docker_restart", "kdcube_start"])
        self.assertIn("docker_restart ran", decisions[-1].reason)

    def test_a_short_recovery_does_not_end_the_cooldown(self):
        """Docker down for three passes, well for two, down again: one restart within 15 minutes, not two."""
        off = replace(HEALTHY, engine_answers=False)
        low_disk = replace(HEALTHY, disk_free_gb=5)
        for between in (HEALTHY, low_disk):
            decisions = run([off] * 3 + [between] * 2 + [off] * 13)
            self.assertEqual([i for i, d in enumerate(decisions) if d.action], [2, 17])
            self.assertIn("docker_restart ran", decisions[10].reason)

    def test_a_state_saved_before_the_change_keeps_its_cooldown(self):
        old = State(incident_id="devmain-1", incident_opened_at=T0 - 60, consecutive={"docker_unreachable": 5},
                    attempts=1, last_action="docker_restart", last_action_at=T0 - 60)
        self.assertIn("cooling down", run([replace(HEALTHY, engine_answers=False)], state=old)[0].reason)

    def test_a_tunnel_that_is_down_alerts_and_never_acts(self):
        d = run([replace(HEALTHY, tunnel_up=False)] * 5)[-1]
        self.assertEqual((d.verdict, d.problems, d.action), ("incident", ("tunnel_down",), None))
        self.assertEqual(decide(replace(HEALTHY, tunnel_up=None), State()).verdict, "ok")

    def test_a_tunnel_that_stays_down_does_not_use_up_the_actions_of_a_later_outage(self):
        no_tunnel = replace(HEALTHY, tunnel_up=False)
        off = replace(no_tunnel, engine_answers=False, board_answers=False)
        down = replace(no_tunnel, app_containers_running=False, board_answers=False)
        now, state, acted = 0.0, State(), []
        for outage in range(5):   # each outage takes one action, then only the tunnel stays down for an hour
            for c in [off if outage % 2 else down] * 3 + [no_tunnel] * 2:
                now += 60
                d = decide(replace(c, observed_at=now), state)
                state = d.state
                acted.append(d.action)
            self.assertEqual((d.verdict, d.problems), ("incident", ("tunnel_down",)))
            now += 3600
        self.assertEqual([a for a in acted if a], ["kdcube_start", "docker_restart"] * 2 + ["kdcube_start"])

    def test_with_the_file_table_short_no_outage_leads_to_an_action(self):
        short = dict(open_files=230_000, max_files=368_640, tunnel_up=False, board_answers=False)
        for broken in (dict(engine_answers=False), dict(app_containers_running=False),
                       dict(engine_answers=False, app_containers_running=False)):
            passes = run([replace(HEALTHY, **short, **broken)] * 6)
            self.assertEqual([d.action for d in passes], [None] * 6)
            self.assertIn("file_handles_high", passes[-1].problems)

    def test_memory_pressure_alerts_and_never_restarts_docker(self):
        """Quickstart's condition 1, the 2-3 Dec case: about 50 MB free, swap 18 of 19.5 GB, fseventsd at 7 GB. A Docker
        restart did not relieve it; a person restarts fseventsd."""
        readings = ("swap_used_pct=92", "fseventsd_mb=7100", "pressure_level=4", "free_mb=50")
        hung = replace(HEALTHY, engine_answers=False, board_answers=False, memory_pressure=True, memory_readings=readings)
        decisions = run([hung] * 4)
        self.assertEqual([d.action for d in decisions], [None] * 4)
        self.assertEqual(decisions[-1].problems[:2], ("docker_unreachable", "memory_pressure"))
        self.assertIn("a person restarts fseventsd", decisions[-1].reason)
        self.assertIn("swap_used_pct=92", decisions[-1].reason)

    def test_unread_memory_withholds_the_restart(self):
        hung = replace(HEALTHY, engine_answers=False, board_answers=False, memory_pressure=None)
        decisions = run([hung] * 3)
        self.assertIsNone(decisions[-1].action)
        self.assertIn("memory could not be read", decisions[-1].reason)

    def test_memory_pressure_alone_alerts_and_never_acts(self):
        d = run([replace(HEALTHY, memory_pressure=True, memory_readings=("pressure_level=4",))] * 3)[-1]
        self.assertEqual((d.verdict, d.problems, d.action), ("incident", ("memory_pressure",), None))

    def test_a_docker_restart_never_runs_under_a_window_lock(self):
        hung = replace(HEALTHY, engine_answers=False, board_answers=False)
        self.assertEqual([d.action for d in run([hung] * 4, window_open=True)], [None] * 4)
        self.assertEqual([d.action for d in run([replace(hung, window_process=True)] * 4)], [None] * 4)

    def test_passes_under_a_window_never_count_toward_an_action(self):
        """4 Dec, 21:46Z to 22:01Z: eight window passes with Docker down, then one pass between Quickstart's two locks.
        That pass must alert, never restart; the restart needs three passes outside any window."""
        hung = replace(HEALTHY, engine_answers=False, board_answers=False)
        state = State()
        for i in range(8):
            d = decide(replace(hung, observed_at=T0 + 60 * i), state, window_open=True)
            state = d.state
        self.assertEqual(state.consecutive, {})
        after = run([hung] * 3, state=state)
        self.assertEqual([d.action for d in after], [None, None, "docker_restart"])
        stack = replace(HEALTHY, app_containers_running=False)
        state = run([stack] * 5, window_open=True)[-1].state
        self.assertEqual([d.action for d in run([stack] * 3, state=state)], [None, None, "kdcube_start"])
        state = run([replace(hung, window_process=True)] * 5)[-1].state
        self.assertEqual(run([hung], state=state)[-1].action, None)

    def test_a_docker_restart_keeps_the_cooldown_and_the_attempt_limit(self):
        hung = replace(HEALTHY, engine_answers=False, board_answers=False)
        decisions = run([hung] * 6)                                   # passes 3 to 6 fall inside 15 minutes
        self.assertEqual([d.action for d in decisions].count("docker_restart"), 1)
        many = run([hung] * (3 + (ACTION_COOLDOWN_SECONDS // 60 + 1) * 3 + 2))
        self.assertEqual([d.action for d in many].count("docker_restart"), MAX_ATTEMPTS_PER_INCIDENT)
        self.assertEqual(many[-1].verdict, "handed_off")

    def test_after_docker_comes_back_with_exited_apps_the_stack_is_started(self):
        """11:49Z: the engine is back, chat-proc/ingress/metrics exited: kdcube start on the current images."""
        hung = replace(HEALTHY, engine_answers=False, vm_network_hung=True, board_answers=False)
        apps_down = replace(HEALTHY, app_containers_running=False, chat_proc_healthy=False, board_answers=False)
        decisions = run([hung, hung] + [apps_down] * 3)
        actions = [d.action for d in decisions if d.action]
        self.assertEqual(actions, ["kdcube_start"])                   # two hung passes: no Docker restart yet

    def test_stack_down_acts_only_on_the_third_consecutive_pass(self):
        down = replace(HEALTHY, app_containers_running=False, board_answers=False)
        self.assertEqual([d.action for d in run([down] * 3)], [None, None, "kdcube_start"])

    def test_board_down_with_a_healthy_stack_only_alerts(self):
        """11:53Z: everything healthy, the board unreachable: in v1 a person decides (no relay kickstart)."""
        d = decide(replace(HEALTHY, board_answers=False), State())
        self.assertEqual((d.problems, d.action), (("board_down",), None))

    def test_a_board_that_could_not_be_checked_is_not_down(self):
        d = decide(replace(HEALTHY, board_answers=None), State())
        self.assertEqual((d.verdict, d.problems), ("ok", ()))

    def test_expired_vault_certificates_go_to_a_person_not_an_action(self):
        """10:50Z: the certificates had expired. No safe action renews them; a person decides."""
        d = decide(replace(HEALTHY, cert_days_left=-0.5, secrets_healthy=False, board_answers=False), State())
        self.assertIsNone(d.action)
        self.assertIn("vault_cert_critical", d.problems)
        self.assertEqual(d.verdict, "incident")


class NoActionReasonTest(unittest.TestCase):
    """A pass with no action says, per problem, whether a safe action is still counting passes or none exists. The
    4 Dec record read "no safe action for docker_unreachable; a person decides" for one pass between two window
    locks, although a Docker restart would follow on the third pass."""

    def test_a_problem_still_counting_passes_is_waiting_not_without_an_action(self):
        hung = replace(HEALTHY, engine_answers=False, vm_network_hung=True, board_answers=False)
        first = run([hung])[0]
        self.assertIsNone(first.action)
        self.assertIn("waiting: docker_unreachable pass 1 of 3 before docker_restart", first.reason)
        self.assertNotIn("no safe action for docker_unreachable", first.reason)

    def test_stack_down_says_how_many_passes_remain(self):
        down = replace(HEALTHY, app_containers_running=False, board_answers=False)
        second = run([down] * 2)[1]
        self.assertIn("stack_down pass 2 of 3 before kdcube_start", second.reason)
        self.assertIn("no safe action for board_down; a person decides", second.reason)

    def test_under_memory_pressure_no_docker_restart_is_promised(self):
        """Passes 1 and 2 under memory pressure must not read "before docker_restart": the restart never comes."""
        hung = replace(HEALTHY, engine_answers=False, board_answers=False, memory_pressure=True,
                       memory_readings=("swap_percent=95",))
        first = run([hung])[0]
        self.assertNotIn("before docker_restart", first.reason)
        self.assertIn("docker_unreachable (no Docker restart while memory is under pressure or unread)", first.reason)
        unread = run([replace(hung, memory_pressure=None, memory_readings=())])[0]
        self.assertNotIn("before docker_restart", unread.reason)

    def test_a_problem_without_a_safe_action_still_goes_to_a_person(self):
        d = decide(replace(HEALTHY, board_answers=False), State())
        self.assertEqual(d.reason, "no safe action for board_down; a person decides")


class LimitsTest(unittest.TestCase):
    def test_redis_pool_exhaustion_only_alerts(self):
        bad = replace(HEALTHY, pool_exhaustion=True)
        decisions = run([bad] * 3)
        self.assertEqual([d.action for d in decisions], [None, None, None])
        self.assertEqual(decisions[-1].problems, ("redis_pool_exhausted",))

    def test_cooldown_blocks_a_second_action_within_15_minutes(self):
        down = replace(HEALTHY, app_containers_running=False, board_answers=False)
        decisions = run([down] * 5)
        self.assertEqual([d.action for d in decisions], [None, None, "kdcube_start", None, None])
        self.assertIn("cooling down", decisions[3].reason)

    def test_a_running_kdcube_or_build_process_is_an_implicit_window(self):
        """Another team may be mid-refresh: observe, never start the stack under it."""
        down = replace(HEALTHY, app_containers_running=False, board_answers=False, window_process=True)
        decisions = run([down] * 4)
        self.assertEqual({d.verdict for d in decisions}, {"window"})
        self.assertFalse(any(d.action for d in decisions))

    def test_stops_after_three_attempts_and_hands_to_a_person(self):
        down = replace(HEALTHY, app_containers_running=False, board_answers=False)
        per_pass = ACTION_COOLDOWN_SECONDS // 60 + 1
        decisions = run([down] * (per_pass * (MAX_ATTEMPTS_PER_INCIDENT + 1) + 2))
        self.assertEqual(sum(1 for d in decisions if d.action), MAX_ATTEMPTS_PER_INCIDENT)
        self.assertEqual(decisions[-1].verdict, "handed_off")
        self.assertTrue(decisions[-1].state.handed_off)

    def test_an_announced_window_only_observes(self):
        down = replace(HEALTHY, app_containers_running=False, board_answers=False)
        d = run([down, down], window_open=True)[-1]
        self.assertEqual((d.verdict, d.action), ("window", None))

    def test_recovery_closes_the_incident_and_resets_counters(self):
        down = replace(HEALTHY, app_containers_running=False, board_answers=False)
        decisions = run([down, HEALTHY])
        self.assertIsNotNone(decisions[0].state.incident_id)
        self.assertEqual((decisions[1].verdict, decisions[1].reason, decisions[1].state), ("ok", "recovered", State()))

    def test_an_unhealthy_service_with_containers_up_goes_to_a_person(self):
        d = decide(replace(HEALTHY, chat_proc_healthy=False), State())
        self.assertEqual(d.problems, ("service_unhealthy",))
        self.assertIsNone(d.action)

    def test_no_action_name_outside_the_safe_set(self):
        from devmain_watch import decide as module
        self.assertEqual(module.ACTIONS, ("kdcube_start", "docker_restart"))
        source = Path(module.__file__).read_text()
        for forbidden in ("refresh", "rollback", "prune", "descriptor_apply"):
            self.assertNotIn(f'"{forbidden}"', source)



def gb(gib):
    """The check reads decimal GB; the bands are GiB."""
    return gib * 2 ** 30 / 1e9


class DiskBandTest(unittest.TestCase):
    """W288: free space on the host's data volume below 20 GiB is an incident, raised again at 10 and at 5 GiB."""

    def test_each_band_is_an_incident_that_never_acts(self):
        for gib, band in ((19.9, 20.0), (9.9, 10.0), (4.9, 5.0), (0.3, 5.0)):
            d = decide(replace(HEALTHY, disk_free_gb=gb(gib)), State())
            self.assertEqual((d.verdict, d.problems, d.action, d.state.disk_band), ("incident", ("disk_low",), None, band))
            self.assertNotIn("disk_low", d.warnings)

    def test_each_crossing_into_a_lower_band_raises_and_a_pass_in_the_same_band_does_not(self):
        out = run([replace(HEALTHY, disk_free_gb=gb(g)) for g in (19.0, 18.0, 9.0, 8.0, 4.0, 0.3)])
        bands = [d.state.disk_band for d in out]
        self.assertEqual(bands, [20.0, 20.0, 10.0, 10.0, 5.0, 5.0])
        raised = [disk_band_lowered(prev, cur) for prev, cur in zip([None] + bands[:-1], bands)]
        self.assertEqual(raised, [True, False, True, False, True, False])
        self.assertEqual(len({d.state.incident_id for d in out}), 1)   # one incident, raised three times

    def test_recovery_above_the_first_band_clears_the_incident(self):
        out = run([replace(HEALTHY, disk_free_gb=gb(g)) for g in (9.0, 15.0, 21.5)])
        self.assertEqual([d.verdict for d in out], ["incident", "incident", "ok"])
        self.assertEqual(out[1].state.disk_band, 20.0)    # rising back into a higher band raises nothing new
        self.assertFalse(disk_band_lowered(10.0, 20.0))
        self.assertEqual(out[2].reason, "recovered")
        self.assertEqual(out[2].state, State())

    def test_a_reading_that_wobbles_at_a_threshold_keeps_its_band(self):
        out = run([replace(HEALTHY, disk_free_gb=gb(g)) for g in (19.9, 20.2, 19.9, 20.9, 21.0)])
        self.assertEqual([d.state.disk_band for d in out], [20.0, 20.0, 20.0, 20.0, None])
        self.assertEqual(disk_band(replace(HEALTHY, disk_free_gb=gb(10.5)), previous=10.0), 10.0)
        self.assertEqual(disk_band(replace(HEALTHY, disk_free_gb=gb(10.5)), previous=20.0), 20.0)

    def test_the_reason_names_the_band_the_state_holds(self):
        """Review of W288: at 10.5 GiB, still in band 10 by the hysteresis, the text said 'under 20 GiB'."""
        out = run([replace(HEALTHY, disk_free_gb=gb(g)) for g in (9.0, 10.5)])
        self.assertEqual(out[1].state.disk_band, 10.0)
        self.assertIn("under 10 GiB", out[1].reason)
        self.assertNotIn("under 20 GiB", out[1].reason)

    def test_an_unread_disk_keeps_the_band_it_had(self):
        self.assertIsNone(disk_band(replace(HEALTHY, disk_free_gb=None)))
        self.assertEqual(disk_band(replace(HEALTHY, disk_free_gb=None), previous=10.0), 10.0)

    def test_a_low_disk_does_not_carry_action_limits_from_one_outage_into_the_next(self):
        low = gb(9.0)
        down = replace(HEALTHY, app_containers_running=False, disk_free_gb=low)
        out = run([down] * 3)
        self.assertEqual(out[-1].action, "kdcube_start")
        recovered = run([replace(HEALTHY, disk_free_gb=low)], state=out[-1].state)[0]
        self.assertEqual(recovered.state.incident_id, out[-1].state.incident_id)   # still open for the disk
        self.assertEqual((recovered.state.attempts, recovered.state.last_action), (0, None))

    def test_low_disk_under_a_window_is_still_reported_and_never_acts(self):
        d = decide(replace(HEALTHY, disk_free_gb=gb(4.0)), State(), window_open=True)
        self.assertEqual((d.verdict, d.problems, d.action, d.state.disk_band), ("window", ("disk_low",), None, 5.0))


if __name__ == "__main__":
    unittest.main()
