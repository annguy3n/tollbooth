"""The feedback loop: find the limit from the latency of the calls we made, nothing else.

Once per window: p99 above the target multiplies the limit by `cut_factor`, otherwise the limit
grows by `step_units_per_s`. Synchronous and clock-free, like the gate: callers pass `now`.
"""

import math
from dataclasses import dataclass

from tollbooth.clock import Seconds


@dataclass(slots=True, frozen=True)
class LoopParams:
    target_p99_ms: float = 220.0  # 10x the simulated backend's unloaded latency for a 1-unit call
    window_s: Seconds = 1.0
    cut_factor: float = 0.7
    step_units_per_s: float = 1.0
    min_limit_units_per_s: float = 5.0
    min_calls: int = 10  # fewer completed calls than this is too thin a window to judge

    def __post_init__(self) -> None:
        if min(self.target_p99_ms, self.window_s, self.min_limit_units_per_s) <= 0:
            raise ValueError("target_p99_ms, window_s and min_limit must be positive")
        if not 0 < self.cut_factor < 1:
            raise ValueError("cut_factor must be within (0, 1)")


class Controller:
    def __init__(self, params: LoopParams, limit_units_per_s: float) -> None:
        self._params = params
        self.limit = limit_units_per_s
        self._window_start: Seconds | None = None
        self._latencies: list[Seconds] = []
        self._admitted_units = 0
        self._skip = False

    def admitted(self, cost: int) -> None:
        self._admitted_units += cost

    def completed(self, latency_s: Seconds) -> None:
        """One backend call answered or timed out after `latency_s`. Failed calls are left out."""
        self._latencies.append(latency_s)

    def advance(self, now: Seconds) -> float:
        """Close the window if it has run its length, and return the limit now in force."""
        if self._window_start is None:
            self._window_start = now
        if now - self._window_start < self._params.window_s:
            return self.limit
        p = self._params
        latencies, used = sorted(self._latencies), self._admitted_units
        self._window_start, self._latencies, self._admitted_units = now, [], 0
        if self._skip:
            # The window after a cut: its calls were admitted before the cut took effect.
            self._skip = False
        elif len(latencies) >= p.min_calls:
            p99 = latencies[math.ceil(0.99 * len(latencies)) - 1]
            if p99 * 1000 > p.target_p99_ms:
                self.limit = max(p.min_limit_units_per_s, self.limit * p.cut_factor)
                self._skip = True
            elif used > self.limit * p.window_s / 2:
                # Only under real load: an idle system must not climb without bound.
                self.limit += p.step_units_per_s
        return self.limit
