"""The backend seam and its simulated model: visible parameters, seeded, no real I/O."""

import random
from collections import deque
from dataclasses import dataclass
from typing import Literal, Protocol

from tollbooth.clock import Clock, Seconds
from tollbooth.errors import BackendTimeout, TransportError


@dataclass(slots=True, frozen=True)
class Ran:
    """What one backend call did. `exceeded`: it needed more than its estimate and was stopped."""

    consumed: int
    exceeded: bool = False


class Backend(Protocol):
    async def run(self, cost: int) -> Ran:
        """Run one call estimated at `cost` units. Raises TransportError when the call fails."""
        ...


class InstantBackend:
    """Finishes at once and consumes exactly the estimate."""

    async def run(self, cost: int) -> Ran:
        return Ran(cost)


@dataclass(slots=True, frozen=True)
class BackendParams:
    capacity_units_per_s: float = 100.0
    base_latency_ms: float = 20.0
    latency_ms_per_unit: float = 2.0
    max_latency_ms: float = 2000.0  # a call that would take this long times out instead
    estimate_error: float = 0.1  # real need is the estimate times uniform(1 - e, 1 + e)
    error_rate: float = 0.0
    outage: bool = False


@dataclass(slots=True, frozen=True)
class Outcome:
    duration_s: Seconds
    consumed: int
    status: Literal["ok", "estimate_exceeded", "failed", "timeout"]


class BackendModel:
    """Latency grows as 1 / (1 - utilization); at or above 100 % a call just times out.

    Utilization is the units started in the trailing second, this call included, over capacity.
    Synchronous and clock-free: scenarios call `start` from their event loop, the live service
    through `SimulatedBackend`.
    """

    def __init__(self, params: BackendParams, rng: random.Random) -> None:
        self.params = params
        self._rng = rng
        self._recent: deque[tuple[Seconds, int]] = deque()
        self._recent_units = 0
        self.max_utilization = 0.0
        self.timeouts = 0

    def start(self, now: Seconds, cost: int) -> Outcome:
        p = self.params
        # Always three draws, in this order, so a run is a pure function of the seed.
        jitter = self._rng.uniform(0.9, 1.1)
        fails = self._rng.random() < p.error_rate
        need = round(cost * (1 + self._rng.uniform(-p.estimate_error, p.estimate_error)))
        if p.outage:
            return Outcome(p.base_latency_ms / 1000, 0, "failed")
        while self._recent and self._recent[0][0] <= now - 1.0:
            self._recent_units -= self._recent.popleft()[1]
        self._recent.append((now, cost))
        self._recent_units += cost
        utilization = self._recent_units / p.capacity_units_per_s
        self.max_utilization = max(self.max_utilization, utilization)
        if fails:
            return Outcome(p.base_latency_ms / 1000, 0, "failed")
        cap = p.max_latency_ms / 1000
        if utilization < 1.0:
            unloaded = (p.base_latency_ms + p.latency_ms_per_unit * cost) / 1000
            duration = unloaded / (1 - utilization) * jitter
            if duration < cap:
                if need > cost:
                    return Outcome(duration, cost, "estimate_exceeded")
                return Outcome(duration, max(1, need), "ok")
        self.timeouts += 1
        return Outcome(cap, 0, "timeout")


class SimulatedBackend:
    """The model behind the live service: each call takes its modelled time on the clock."""

    def __init__(self, model: BackendModel, clock: Clock) -> None:
        self._model = model
        self._clock = clock

    async def run(self, cost: int) -> Ran:
        outcome = self._model.start(self._clock.monotonic(), cost)
        await self._clock.sleep(outcome.duration_s)
        match outcome.status:
            case "failed":
                raise TransportError("the backend failed the call")
            case "timeout":
                raise BackendTimeout(f"the backend timed out after {outcome.duration_s:g} s")
            case "estimate_exceeded":
                return Ran(outcome.consumed, exceeded=True)
            case "ok":
                return Ran(outcome.consumed)
