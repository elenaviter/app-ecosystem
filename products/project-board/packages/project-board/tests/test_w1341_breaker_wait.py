"""A refusal that names its wait is retried when it says, never doubled past it (W1341).

The platform's circuit breaker refuses every caller for up to 60 s and says when it opens again (``retry_after``).
The relay read that wait only on HTTP, so a breaker trip on the Data Bus was a plain transient failure: the channel
backed off for 30 to 60 s, doubling on the next failure, and the next report came 120 to 180 s after the last good
one. The board counted a machine gone after 90 s (three 30 s reports), so every agent looked gone.

A trip that opens just before a report leaves the next good one a cadence plus 60 s after the last, whatever the
client does, so the board's half widens its window to a report plus the trip plus 30 s (120 s at a 30 s cadence;
kdcube/applications ``services/inbox_window.py``). This half keeps the client inside it.
"""

from __future__ import annotations

from project_board.client import relay_pacing
from project_board.contract.errors import DomainError

from relay_helpers import make_host, make_supervisor

CADENCE = 30.0
STALE_AFTER = CADENCE + 60.0 + 30.0   # the board's relay presence window at this cadence (W1341, board half)
WORST_GAP = CADENCE + 60.0 + 10.0     # a report, the breaker's 60 s, the retry's jitter cap


class Clock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _breaker(wait: float) -> DomainError:
    """The breaker's refusal as the relay sees it: the Data Bus client keeps the server's wait."""

    return DomainError("circuit_breaker", "Service temporarily unavailable", status=503,
                       details={"error_type": "circuit_breaker", "status": 503, "retry_after_seconds": wait})


def _publish_limit(wait: float) -> DomainError:
    return DomainError("data_bus_limit", "data bus publish messages rate exceeded", status=429,
                       details={"error_type": "data_bus_limit", "status": 429, "retry_after_seconds": wait})


def test_the_named_wait_is_read_only_from_a_429_or_503_that_names_one():
    assert relay_pacing.named_wait(_breaker(31)) == 31.0
    assert relay_pacing.named_wait(_publish_limit(12)) == 12.0
    assert relay_pacing.named_wait(DomainError("circuit_breaker", "x", status=503, details={"status": 503})) is None
    assert relay_pacing.named_wait(DomainError("x", "x", status=500,
                                               details={"status": 500, "retry_after_seconds": 5})) is None
    assert relay_pacing.named_wait(DomainError("x", "x", status=503,
                                               details={"status": 503, "retry_after_seconds": True})) is None


def test_the_shared_breaker_quiets_the_host_and_one_sessions_publish_limit_does_not():
    assert relay_pacing.rate_limit_wait(_breaker(31)) == 31.0
    assert relay_pacing.rate_limit_wait(_publish_limit(12)) is None, "a limit on one session never quiets the host"


def test_a_named_wait_is_kept_with_a_little_jitter_and_never_doubles():
    clock = Clock()
    pacing = relay_pacing.RelayPacing(None, clock=clock, rng=lambda: 1.0)

    first = pacing.record_failure("a", "circuit_breaker", wait=31.0)
    assert first == 31.0 + 7.75, "the wait plus at most a quarter of it as jitter"
    assert pacing.snapshot()["channels"]["a"]["schedule"] == relay_pacing.WAITED_SCHEDULE
    second = pacing.record_failure("a", "circuit_breaker", wait=60.0)
    assert second == 60.0 + relay_pacing.WAITED_JITTER_CAP_SECONDS, "the jitter is capped; the wait is not doubled"

    low = relay_pacing.RelayPacing(None, clock=clock, rng=lambda: 0.0)
    assert low.record_failure("b", "circuit_breaker", wait=31.0) == 31.0, "never sooner than the server said"

    # Waited attempts don't feed the doubling: the next plain failure starts again at one minute.
    plain = pacing.record_failure("a", "work_relay_transport_unavailable")
    assert plain == relay_pacing.CHANNEL_BACKOFF_BASE_SECONDS


def test_the_relay_paces_the_channel_by_the_wait_and_pulls_the_cycle_to_it(tmp_path):
    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    clock = Clock()
    pacing = relay_pacing.RelayPacing(None, clock=clock, rng=lambda: 0.0)

    delay = supervisor._record_channel_failure(pacing, channel.worker_name, _breaker(31))
    assert delay == 31.0
    assert pacing.snapshot()["channels"][channel.worker_name]["schedule"] == relay_pacing.WAITED_SCHEDULE
    # A failed cycle would otherwise keep the base interval: the waited channel pulls the next cycle to its retry.
    assert supervisor._cycle_next_poll([30], [_breaker(31)], pacing) == 31
    clock.now += 31
    assert pacing.channel_due(channel.worker_name) is True
    pacing.record_success(channel.worker_name)
    assert supervisor._cycle_next_poll([30], [], pacing) == 30


def test_a_long_named_wait_on_one_channel_never_slows_the_others(tmp_path):
    """A retry only brings the cycle forward. One session's publish limit naming 60 s must not hold a healthy channel
    that asks for 30 s, nor stretch a failed cycle past the base interval (the review of W1341)."""

    host, _identity, channel = make_host(tmp_path)
    supervisor = make_supervisor(host)
    clock = Clock()
    pacing = relay_pacing.RelayPacing(None, clock=clock, rng=lambda: 1.0)
    limited = _publish_limit(60)
    supervisor._record_channel_failure(pacing, "other-channel", limited)
    assert pacing.soonest_runtime_retry_seconds() == 70.0
    # The failed cycle keeps the base interval (None), the healthy channel's 30 s, not the 70 s retry.
    assert supervisor._cycle_next_poll([30], [limited], pacing, 30) is None
    assert supervisor._cycle_next_poll([30], [], pacing, 30) == 30
    # A shorter retry still pulls the cycle forward.
    supervisor._record_channel_failure(pacing, channel.worker_name, _breaker(4))
    assert supervisor._cycle_next_poll([30], [_breaker(4)], pacing, 30) == 5


def _longest_gap(breaker_opens: float, *, rng: float, waits: bool, supervisor) -> float:
    """The longest time between two good reports when a 60 s breaker opens at ``breaker_opens``.

    The relay's loop in miniature: a cycle runs after the relay's own hint (``_cycle_next_poll``, or the base cadence
    when it gives none) and reports only when the host is not quiet and the channel is due. ``waits`` says whether the refusal
    carries its wait, as the Data Bus client now keeps it.
    """

    clock = Clock(0.0)
    pacing = relay_pacing.RelayPacing(None, clock=clock, rng=lambda: rng)
    closes = breaker_opens + 60.0
    last_good, longest, now = 0.0, 0.0, 0.0
    while now < 400.0:
        clock.now = now
        failures: list[BaseException] = []
        if pacing.host_quiet_seconds() <= 0 and pacing.channel_due("a"):
            if breaker_opens <= now < closes:
                left = closes - now
                error = _breaker(left) if waits else DomainError(
                    "circuit_breaker", "x", status=503, details={"status": 503})
                pacing.observe(error)
                pacing.record_failure("a", "circuit_breaker", wait=relay_pacing.named_wait(error))
                failures.append(error)
            else:
                longest = max(longest, now - last_good)
                last_good = now
                pacing.record_success("a")
        hint = supervisor._cycle_next_poll([] if failures else [int(CADENCE)], failures, pacing, int(CADENCE))
        now += max(1.0, float(hint)) if hint else CADENCE
    return longest


def test_a_60_second_breaker_trip_never_makes_an_agent_look_gone(tmp_path):
    supervisor = make_supervisor(make_host(tmp_path)[0])
    for opens in (1.0, 15.0, 29.0, 31.0, 59.0):
        for rng in (0.0, 0.5, 1.0):
            gap = _longest_gap(opens, rng=rng, waits=True, supervisor=supervisor)
            assert gap <= WORST_GAP + 1, f"breaker at {opens} s, jitter {rng}: {gap} s between reports"
            assert gap < STALE_AFTER


def test_without_the_wait_the_same_trip_left_reports_past_the_stale_limit(tmp_path):
    """The defect this item fixes, kept so the simulation above is known to measure something."""

    supervisor = make_supervisor(make_host(tmp_path)[0])
    assert max(_longest_gap(opens, rng=rng, waits=False, supervisor=supervisor)
               for opens in (1.0, 15.0, 29.0) for rng in (0.0, 1.0)) >= STALE_AFTER
