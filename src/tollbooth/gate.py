"""The admission decision: budget, then capacity in two lanes, with promises.

Synchronous and clock-free: every method takes `now`. The live service passes
`clock.monotonic()`; scenarios pass simulated time.

The limit is never handed out twice. The promise lane is a timeline of slots laid end to end,
each `cost / (headroom * limit)` long. The immediate lane is a small bucket that refills only
with what the promise lane is not using at that moment.
"""

import heapq
import itertools
import math
from collections import deque
from dataclasses import dataclass, replace

from tollbooth.clock import Seconds
from tollbooth.ledger import AgentsRefused, BudgetRefused, Hold, Ledger
from tollbooth.refusals import (
    Lost,
    LostPromise,
    Refusal,
    backend_unavailable,
    budget_exhausted,
    capacity_reduced,
    cost_too_large,
    overloaded,
    rate_limited,
    too_early,
    too_many_agents,
)

_EPS: Seconds = 1e-6  # a client that waits exactly its retry_after is on time, despite floats
_NOTE_TTL: Seconds = 300.0  # how long a lost promise is remembered for its owner's next contact


@dataclass(slots=True, frozen=True)
class Limits:
    limit_units_per_s: float = 80.0
    burst_units: float = 5.0
    max_wait_s: Seconds = 30.0
    promise_window_s: Seconds = 15.0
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
    owner: tuple[str, str]  # the (task_id, agent_id) it was promised to


@dataclass(slots=True)
class _Promise:
    cost: int
    not_before: Seconds
    expires_at: Seconds
    hold: Hold
    slot: _Slot
    times_rescheduled: int = 0
    untold: bool = False  # moved by a cut, and its owner has not been told yet


@dataclass(slots=True, frozen=True)
class _Lost:
    why: LostPromise
    expired_at: Seconds | None
    noted_at: Seconds


type _Key = tuple[str, str]  # (task_id, agent_id)


class Gate:
    def __init__(self, ledger: Ledger, limits: Limits, *, max_notes: int = 10_000) -> None:
        self._ledger = ledger
        self._limits = limits
        self._max_notes = max_notes
        self._tokens = limits.burst_units
        self._refilled_at: Seconds | None = None
        self._slots: deque[_Slot] = deque()  # in time order: laid end to end
        self._queued_units = 0  # the sum of the slots' costs
        self._promises: dict[_Key, _Promise] = {}
        self._expiries: list[tuple[Seconds, int, _Key, _Promise]] = []  # a heap, by expiry
        self._seq = itertools.count()
        self._lost: dict[_Key, _Lost] = {}

    def decide(self, now: Seconds, task_id: str, agent_id: str, cost: int) -> Hold | Refusal:
        """Return the hold of an admitted call, or the refusal. Raises TaskNotFound."""
        if cost <= 0:
            raise ValueError(f"cost must be positive, got {cost}")
        self._ledger.require(task_id)  # unknown task: raise before touching any state
        self.sweep(now)
        self._refill(now)
        key = (task_id, agent_id)
        limits = self._limits

        promise = self._promises.get(key)
        if promise is not None:
            if cost > promise.cost:
                self._drop(key, promise, now, LostPromise.FORFEITED)
            elif now < promise.not_before - _EPS and promise.untold:
                promise.untold = False
                return capacity_reduced(
                    cost,
                    promise.not_before - now,
                    promise.expires_at - now,
                    limits.limit_units_per_s,
                    promise.times_rescheduled,
                )
            elif now < promise.not_before - _EPS:
                return too_early(
                    cost, promise.cost, promise.not_before - now, promise.expires_at - now
                )
            else:
                return self._redeem(key, promise, cost)

        lost = self._lost_note(key, now)
        if cost > limits.max_cost:
            return cost_too_large(cost, limits.max_cost, lost)
        hold = self._ledger.reserve(task_id, agent_id, cost)
        if isinstance(hold, AgentsRefused):
            return too_many_agents(hold.agents, hold.max_agents, lost, hold.service_wide)
        if isinstance(hold, BudgetRefused):
            return budget_exhausted(hold.task, cost, lost)
        available = self._tokens
        if available >= cost:
            self._tokens -= cost
            return hold

        queued = self._queued_units
        start = max(now, self._slots[-1].end) if self._slots else now
        end = start + cost / limits.lane_rate
        wait = end - now
        if wait > limits.max_wait_s:
            self._ledger.settle(hold, 0)
            return overloaded(cost, wait, limits.max_wait_s, limits.limit_units_per_s, lost)
        slot = _Slot(start, end, cost, key)
        self._slots.append(slot)
        self._queued_units += cost
        promise = _Promise(cost, end, end + limits.promise_window_s, hold, slot)
        self._promises[key] = promise
        heapq.heappush(self._expiries, (promise.expires_at, next(self._seq), key, promise))
        return rate_limited(
            cost,
            wait,
            limits.promise_window_s,
            limits.limit_units_per_s,
            available,
            queued,
            lost,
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
        if isinstance(hold, AgentsRefused):  # cannot happen: this agent already holds a promise
            return too_many_agents(hold.agents, hold.max_agents, None)
        if isinstance(hold, BudgetRefused):
            return budget_exhausted(hold.task, cost)
        return hold

    def _lost_note(self, key: _Key, now: Seconds) -> Lost | None:
        lost = self._lost.pop(key, None)
        if lost is None:
            return None
        return Lost(lost.why, None if lost.expired_at is None else now - lost.expired_at)

    def _drop(
        self,
        key: _Key,
        promise: _Promise,
        now: Seconds,
        why: LostPromise,
        *,
        keep_slot: bool = False,  # the caller removes the slots itself, all at once
    ) -> None:
        """Release everything a promise holds and remember why, for its owner's next contact."""
        del self._promises[key]
        self._ledger.settle(promise.hold, 0)
        if not keep_slot and promise.slot.end > now and promise.slot in self._slots:
            self._slots.remove(promise.slot)  # an unused future slot goes back to the limit
            self._queued_units -= promise.slot.cost
        expired_at = promise.expires_at if why is LostPromise.EXPIRED else None
        self._lost.pop(key, None)  # re-inserted last, so the notes stay in time order
        self._lost[key] = _Lost(why, expired_at, now)
        while len(self._lost) > self._max_notes:  # bounded: the oldest note goes first
            del self._lost[next(iter(self._lost))]

    def sweep(self, now: Seconds) -> None:
        """Expire promises whose window has closed, releasing their budget holds."""
        while self._expiries and self._expiries[0][0] < now - _EPS:
            _, _, key, promise = heapq.heappop(self._expiries)
            # Skip entries for promises redeemed, dropped or moved to a later expiry since.
            if self._promises.get(key) is promise and promise.expires_at < now - _EPS:
                self._drop(key, promise, now, LostPromise.EXPIRED)
        while self._lost:
            key = next(iter(self._lost))
            if now - self._lost[key].noted_at <= _NOTE_TTL:
                break
            del self._lost[key]

    def revoke_all(self, now: Seconds) -> int:
        """The backend is down: withdraw every promise and release its hold. Returns how many."""
        self._refill(now)
        revoked = len(self._promises)
        for key, promise in list(self._promises.items()):
            self._drop(key, promise, now, LostPromise.REVOKED, keep_slot=True)
        self._slots = deque(slot for slot in self._slots if slot.end <= now)
        self._queued_units = sum(slot.cost for slot in self._slots)
        return revoked

    def blocked(self, now: Seconds, task_id: str, agent_id: str, next_check_in: Seconds) -> Refusal:
        """The refusal while traffic is blocked. Tells a caller whose promise was revoked."""
        self._ledger.require(task_id)
        return backend_unavailable(next_check_in, self._lost_note((task_id, agent_id), now))

    @property
    def notes(self) -> int:
        """How many lost promises are being remembered for their owners."""
        return len(self._lost)

    @property
    def limit(self) -> float:
        return self._limits.limit_units_per_s

    def set_limit(self, now: Seconds, limit_units_per_s: float) -> None:
        """Change the limit from `now` on. Slots already promised keep their times."""
        self._refill(now)  # what accrued up to now accrued at the old limit
        cut = limit_units_per_s < self._limits.limit_units_per_s
        self._limits = replace(self._limits, limit_units_per_s=limit_units_per_s)
        if cut:
            self._replay(now)

    def _replay(self, now: Seconds) -> None:
        """After a cut, replay the promised slots oldest first against the new limit.

        A slot that is still ready on time is untouched. One that is not keeps its place in
        line and gets a later time, and its owner is told on its next contact. One that would
        now wait past `max_wait_s` is revoked and its budget hold released.
        """
        limits = self._limits
        ready = now  # when the new limit has paid for every slot replayed so far
        for slot in list(self._slots):
            promise = self._promises.get(slot.owner)
            if promise is None or promise.slot is not slot or slot.end <= now:
                continue  # already redeemable, or no longer anyone's
            begin = max(ready, slot.start, now)
            # The share of the slot not yet accrued, paid for at the full new limit.
            owed = slot.cost * (slot.end - max(now, slot.start)) / (slot.end - slot.start)
            end = max(now, slot.start) + owed / limits.limit_units_per_s
            end = max(end, ready + owed / limits.limit_units_per_s)
            if end <= slot.end + _EPS:
                ready = slot.end
            elif end - now > limits.max_wait_s:
                self._drop(slot.owner, promise, now, LostPromise.REVOKED)
            else:
                # shortcut: the slot's accrual is re-spread over its new span from `begin`, so
                # the immediate lane's spare is slightly understated while it is under way.
                slot.start, slot.end, ready = min(begin, end), end, end
                promise.not_before, promise.expires_at = end, end + limits.promise_window_s
                promise.times_rescheduled += 1
                promise.untold = True
                heapq.heappush(
                    self._expiries, (promise.expires_at, next(self._seq), slot.owner, promise)
                )

    def _refill(self, now: Seconds) -> None:
        last = now if self._refilled_at is None else self._refilled_at
        if now > last:
            promised = 0.0
            for slot in self._slots:  # laid end to end, so in time order
                if slot.start >= now:
                    break  # this slot and every later one lie wholly in the future
                overlap = max(0.0, min(now, slot.end) - max(last, slot.start))
                promised += slot.cost * overlap / (slot.end - slot.start)
            spare = self._limits.limit_units_per_s * (now - last) - promised
            self._tokens = min(self._limits.burst_units, self._tokens + max(0.0, spare))
            while self._slots and self._slots[0].end <= now:
                self._queued_units -= self._slots.popleft().cost
        self._refilled_at = max(now, last)
