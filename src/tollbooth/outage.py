"""The outage block: stop sending traffic to a backend that is failing, and probe for recovery.

When at least `failure_share` of the backend calls in the last `window_s` failed, traffic is
blocked. One real call per `check_interval_s` is let through as the health check; the first one
that succeeds reopens. Synchronous and clock-free, like the gate: callers pass `now`.
"""

import math
from collections import deque
from dataclasses import dataclass
from typing import Literal

from tollbooth.clock import Seconds

_EPS: Seconds = 1e-6


@dataclass(slots=True, frozen=True)
class OutageParams:
    window_s: Seconds = 10.0
    failure_share: float = 0.5
    min_calls: int = 10  # fewer calls than this in the window is too few to judge
    check_interval_s: Seconds = 2.0

    def __post_init__(self) -> None:
        if min(self.window_s, self.check_interval_s) <= 0 or self.min_calls < 1:
            raise ValueError("window_s and check_interval_s must be positive, min_calls >= 1")
        if not 0 < self.failure_share <= 1:
            raise ValueError("failure_share must be within (0, 1]")


class Breaker:
    def __init__(self, params: OutageParams) -> None:
        self._params = params
        self._calls: deque[tuple[Seconds, bool]] = deque()
        self._failures = 0
        self._next_check: Seconds | None = None  # None while traffic flows

    @property
    def blocked(self) -> bool:
        return self._next_check is not None

    def gate(self, now: Seconds) -> Seconds | None:
        """None: go ahead (while blocked, as the health check). Else: seconds to the next check."""
        if self._next_check is None:
            return None
        if now >= self._next_check - _EPS:
            self._next_check = now + self._params.check_interval_s
            return None
        return self._next_check - now

    def next_check_in(self, now: Seconds) -> Seconds:
        """Seconds until the next health check; 0 when one is due or traffic flows. No effect."""
        return 0.0 if self._next_check is None else max(0.0, self._next_check - now)

    def probe_unused(self) -> None:
        """The caller let through as the health check never reached the backend: the next may."""
        if self._next_check is not None:
            self._next_check = -math.inf

    def record(
        self, now: Seconds, *, ok: bool, probe: bool, timed_out: bool = False
    ) -> Literal["blocked", "reopened"] | None:
        """One backend call finished. Returns what changed, if anything.

        A timeout (`ok` false, `timed_out` true) is overload, which the feedback loop handles:
        it never counts towards blocking. It is not an answer either, so it never reopens.
        """
        if self._next_check is not None:
            if probe and ok:  # calls admitted before the block prove nothing either way
                self._next_check = None
                self._calls.clear()
                self._failures = 0
                return "reopened"
            return None
        ok = ok or timed_out
        self._calls.append((now, ok))
        self._failures += not ok
        while self._calls[0][0] <= now - self._params.window_s:
            self._failures -= not self._calls.popleft()[1]
        enough = len(self._calls) >= self._params.min_calls
        if enough and self._failures >= self._params.failure_share * len(self._calls):
            self._next_check = now + self._params.check_interval_s
            return "blocked"
        return None
