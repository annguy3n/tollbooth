"""The admission decision: budget, then capacity in two lanes, with promises.

Synchronous and clock-free: every method takes `now`. The live service passes
`clock.monotonic()`; scenarios pass simulated time.

The limit is never handed out twice. The promise lane is a timeline of slots laid end to end,
each `cost / (headroom * limit)` long. The immediate lane is a small bucket that refills only
with what the promise lane is not using at that moment.
"""

import itertools
import math
from dataclasses import dataclass

from tollbooth.clock import Seconds
from tollbooth.ledger import BudgetRefused, Hold, Ledger
from tollbooth.refusals import (
    PreviousPromise,
    PromiseInfo,
    Refusal,
    budget_exhausted,
    cost_too_large,
    overloaded,
    rate_limited,
    too_early,
)

_EPS: Seconds = 1e-6  # a client that waits exactly its retry_after is on time, despite floats
_NOTE_TTL: Seconds = 300.0  # how long a lost promise is remembered for its owner's next contact


@dataclass(slots=True, frozen=True)
class Limits:
    limit_units_per_s: float = 80.0
    burst_units: float = 5.0
    max_wait_s: Seconds = 30.0
    promise_window_s: Seconds = 5.0
    headroom: float = 0.7  # promise slots are quoted against headroom * limit

    def __post_init__(self) -> None:
        if min(self.limit_units_per_s, self.burst_units, self.max_wait_s) <= 0:
            raise ValueError("limit, burst and max_wait must be positive")
        if self.promise_window_s <= 0 or not 0 < self.headroom <= 1:
            raise ValueError("promise_window must be positive and headroom within (0, 1]")

    @property
    def lane_rate(self) -> float:
        return self.headroom * self.limit_units_per_s

    @property
    def max_cost(self) -> int:
        """The largest call a promise could ever cover."""
        return math.floor(self.lane_rate * self.max_wait_s + 1e-9)


@dataclass(slots=True)
class _Slot:
    start: Seconds
    end: Seconds
    cost: int


@dataclass(slots=True)
class _Promise:
    promise_id: str
    cost: int
    not_before: Seconds
    expires_at: Seconds
    hold: Hold
    slot: _Slot


@dataclass(slots=True, frozen=True)
class _Lost:
    promise_id: str
    outcome: str
    expired_at: Seconds | None
    noted_at: Seconds


type _Key = tuple[str, str]  # (task_id, agent_id)


class Gate:
    def __init__(self, ledger: Ledger, limits: Limits) -> None:
        self._ledger = ledger
        self._limits = limits
        self._tokens = limits.burst_units
        self._refilled_at: Seconds | None = None
        self._slots: list[_Slot] = []
        self._promises: dict[_Key, _Promise] = {}
        self._lost: dict[_Key, _Lost] = {}
        self._ids = itertools.count(1)

    def decide(self, now: Seconds, task_id: str, agent_id: str, cost: int) -> Hold | Refusal:
        """Return the hold of an admitted call, or the refusal. Raises TaskNotFound."""
        if cost <= 0:
            raise ValueError(f"cost must be positive, got {cost}")
        self._ledger.snapshot(task_id)  # unknown task: raise before touching any state
        self.sweep(now)
        self._refill(now)
        key = (task_id, agent_id)
        limits = self._limits

        promise = self._promises.get(key)
        if promise is not None:
            if cost > promise.cost:
                self._drop(key, promise, now, "forfeited")
            elif now < promise.not_before - _EPS:
                return too_early(cost, promise.not_before - now, self._info(promise, now))
            else:
                return self._redeem(key, promise, cost)

        previous = self._previous(key, now)
        if cost > limits.max_cost:
            return cost_too_large(cost, limits.max_cost, previous)
        hold = self._ledger.reserve(task_id, agent_id, cost)
        if isinstance(hold, BudgetRefused):
            return budget_exhausted(hold.task, cost, previous)
        if self._tokens >= cost:
            self._tokens -= cost
            return hold

        queued = sum(slot.cost for slot in self._slots)
        start = max(now, self._slots[-1].end) if self._slots else now
        end = start + cost / limits.lane_rate
        wait = end - now
        if wait > limits.max_wait_s:
            self._ledger.settle(hold, 0)
            return overloaded(cost, wait, limits.max_wait_s, limits.limit_units_per_s, previous)
        slot = _Slot(start, end, cost)
        self._slots.append(slot)
        promise = _Promise(
            f"p_{next(self._ids)}", cost, end, end + limits.promise_window_s, hold, slot
        )
        self._promises[key] = promise
        return rate_limited(
            cost, wait, limits.limit_units_per_s, queued, self._info(promise, now), previous
        )

    def _redeem(self, key: _Key, promise: _Promise, cost: int) -> Hold | Refusal:
        del self._promises[key]
        self._lost.pop(key, None)
        if cost == promise.cost:
            return promise.hold
        # Asked for less than promised: swap the hold for a smaller one. Nothing can run between
        # the release and the reserve, so the smaller reserve always fits.
        self._ledger.settle(promise.hold, 0)
        hold = self._ledger.reserve(promise.hold.task_id, promise.hold.agent_id, cost)
        if isinstance(hold, BudgetRefused):
            return budget_exhausted(hold.task, cost)
        return hold

    def _info(self, promise: _Promise, now: Seconds) -> PromiseInfo:
        return PromiseInfo(promise.promise_id, promise.expires_at - now, promise.cost)

    def _previous(self, key: _Key, now: Seconds) -> PreviousPromise | None:
        lost = self._lost.pop(key, None)
        if lost is None:
            return None
        late_by = None if lost.expired_at is None else now - lost.expired_at
        return PreviousPromise(lost.promise_id, lost.outcome, late_by)

    def _drop(self, key: _Key, promise: _Promise, now: Seconds, outcome: str) -> None:
        """Release everything a promise holds and remember why, for its owner's next contact."""
        del self._promises[key]
        self._ledger.settle(promise.hold, 0)
        if promise.slot.end > now and promise.slot in self._slots:
            self._slots.remove(promise.slot)  # an unused future slot goes back to the limit
        expired_at = promise.expires_at if outcome == "expired" else None
        self._lost[key] = _Lost(promise.promise_id, outcome, expired_at, now)

    def sweep(self, now: Seconds) -> None:
        """Expire promises whose window has closed, releasing their budget holds."""
        for key, promise in list(self._promises.items()):
            if promise.expires_at < now - _EPS:
                self._drop(key, promise, now, "expired")
        for key, lost in list(self._lost.items()):
            if now - lost.noted_at > _NOTE_TTL:
                del self._lost[key]

    def _refill(self, now: Seconds) -> None:
        last = now if self._refilled_at is None else self._refilled_at
        if now > last:
            promised = sum(
                slot.cost
                * max(0.0, min(now, slot.end) - max(last, slot.start))
                / (slot.end - slot.start)
                for slot in self._slots
            )
            spare = self._limits.limit_units_per_s * (now - last) - promised
            self._tokens = min(self._limits.burst_units, self._tokens + max(0.0, spare))
            self._slots = [slot for slot in self._slots if slot.end > now]
        self._refilled_at = max(now, last)
