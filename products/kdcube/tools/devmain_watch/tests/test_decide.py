"""The decision rules, replaying dev-main's two outages of 2026-12-04 and the limits around them."""
from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from devmain_watch.decide import (ACTION_COOLDOWN_SECONDS, MAX_ATTEMPTS_PER_INCIDENT, Checks, State,  # noqa: E402
                                  decide)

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
        d = decide(replace(HEALTHY, cert_days_left=25, disk_free_gb=14), State())
        self.assertEqual(d.verdict, "warn")
        self.assertEqual(set(d.warnings), {"vault_cert_expiring", "disk_low"})
        self.assertIsNone(d.action)


class TodaysOutagesTest(unittest.TestCase):
    def test_docker_vm_network_hang_restarts_docker_on_the_second_pass(self):
        """11:35Z: the engine stops answering (virtio_net TX timeout). One pass is not enough; the second acts."""
        hung = replace(HEALTHY, engine_answers=False, vm_network_hung=True, board_answers=False)
        first, second = run([hung, hung])
        self.assertEqual((first.verdict, first.action), ("incident", None))
        self.assertEqual(second.action, "docker_restart")
        self.assertEqual(second.problems[0], "docker_unreachable")

    def test_after_docker_comes_back_with_exited_apps_the_stack_is_started(self):
        """11:49Z: the engine is back, chat-proc/ingress/metrics exited: kdcube start on the current images."""
        hung = replace(HEALTHY, engine_answers=False, vm_network_hung=True, board_answers=False)
        apps_down = replace(HEALTHY, app_containers_running=False, chat_proc_healthy=False, board_answers=False)
        decisions = run([hung, hung] + [apps_down] * 16)   # 15 min cooldown after the docker restart
        actions = [d.action for d in decisions if d.action]
        self.assertEqual(actions, ["docker_restart", "kdcube_start"])

    def test_board_down_with_a_healthy_stack_and_relay_backoff_kicks_the_relay(self):
        """11:53Z: everything healthy, channels in backoff until 12:05Z."""
        d = decide(replace(HEALTHY, board_answers=False, relay_in_backoff=True), State())
        self.assertEqual(d.action, "relay_kickstart")

    def test_expired_vault_certificates_go_to_a_person_not_an_action(self):
        """10:50Z: the certificates had expired. No safe action renews them; a person decides."""
        d = decide(replace(HEALTHY, cert_days_left=-0.5, secrets_healthy=False, board_answers=False), State())
        self.assertIsNone(d.action)
        self.assertIn("vault_cert_critical", d.problems)
        self.assertEqual(d.verdict, "incident")


class LimitsTest(unittest.TestCase):
    def test_redis_pool_exhaustion_restarts_ingress_only_when_it_persists(self):
        bad = replace(HEALTHY, pool_exhaustion=True)
        first, second = run([bad, bad])
        self.assertIsNone(first.action)
        self.assertEqual(second.action, "ingress_restart")

    def test_cooldown_blocks_a_second_action_within_15_minutes(self):
        down = replace(HEALTHY, app_containers_running=False, board_answers=False)
        decisions = run([down] * 3)
        self.assertEqual([d.action for d in decisions], ["kdcube_start", None, None])
        self.assertIn("cooling down", decisions[1].reason)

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
        self.assertEqual(module.ACTIONS, ("docker_restart", "kdcube_start", "ingress_restart", "relay_kickstart"))
        source = Path(module.__file__).read_text()
        for forbidden in ("refresh", "rollback", "prune", "descriptor_apply"):
            self.assertNotIn(f'"{forbidden}"', source)


if __name__ == "__main__":
    unittest.main()
