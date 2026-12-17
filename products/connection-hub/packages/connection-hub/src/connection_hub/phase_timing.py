# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Where one slow call spends its time, phase by phase.

A handler starts a :class:`PhaseTimer` with :func:`timing_phases`; the code it
calls laps it through :func:`current_phase_timer` and never needs a parameter
for it. Without a running timer every lap and count is a no-op.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import time
from typing import Iterator


class PhaseTimer:
    """Milliseconds per named phase, and counts, of one call."""

    def __init__(self) -> None:
        self.phases: dict[str, float] = {}
        self.counts: dict[str, int] = {}
        self._started = self._last = time.perf_counter()

    def lap(self, phase: str) -> None:
        """Add the time since the previous lap to ``phase``."""
        now = time.perf_counter()
        self.phases[phase] = self.phases.get(phase, 0.0) + (now - self._last) * 1000.0
        self._last = now

    def count(self, name: str, amount: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + amount

    @property
    def total_ms(self) -> float:
        return (time.perf_counter() - self._started) * 1000.0

    def summary(self) -> str:
        """One log line's worth: counts, then each phase, then the total."""
        parts = [f"{name}={value}" for name, value in self.counts.items()]
        parts += [f"{name}_ms={value:.1f}" for name, value in self.phases.items()]
        parts.append(f"total_ms={self.total_ms:.1f}")
        return " ".join(parts)


class _NoTimer:
    def lap(self, phase: str) -> None:
        return None

    def count(self, name: str, amount: int = 1) -> None:
        return None


_NO_TIMER = _NoTimer()
_CURRENT: ContextVar[PhaseTimer | None] = ContextVar("connection_hub_phase_timer", default=None)


def current_phase_timer() -> PhaseTimer | _NoTimer:
    """The timer the calling handler started, or one that records nothing."""
    return _CURRENT.get() or _NO_TIMER


@contextmanager
def timing_phases() -> Iterator[PhaseTimer]:
    """Run a block with a fresh timer that the code it calls can lap."""
    timer = PhaseTimer()
    token = _CURRENT.set(timer)
    try:
        yield timer
    finally:
        _CURRENT.reset(token)
