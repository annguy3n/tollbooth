"""Scenarios: seeded runs in simulated time on a heap-based event loop.

A scenario drives the real Gate and Ledger and the backend model directly, taking `now` from
the loop, so 30 simulated seconds cost milliseconds and a run is a pure function of
(name, seed, params). Each run ends with checks of the design's success criteria.
"""

import heapq
import itertools
import math
import random
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial

from tollbooth.backend import BackendModel, BackendParams, Outcome
from tollbooth.clock import Seconds
from tollbooth.controller import Controller, LoopParams
from tollbooth.errors import BadScenario
from tollbooth.gate import Gate, Limits
from tollbooth.ledger import Caps, Ledger
from tollbooth.outage import Breaker, OutageParams
from tollbooth.refusals import (
    Kind,
    LostPromise,
    Refusal,
    RetryKind,
    backend_failed,
    backend_unavailable,
    estimate_exceeded,
)

type Number = int | float
type GateFactory = Callable[[Ledger, Limits], Gate]

_LATE_S: Seconds = 0.5  # agents come back up to this long after the time they were given
_HORIZON_S: Seconds = 900.0  # nothing is simulated past this
_MAX_EVENTS = 60_000  # nor past this many events: a run on the public service stays cheap
# A scenario models each client as an agent of one task, so its cap sits above anything a run
# can create: every agent costs at least one event.
_SCENARIO_CAPS = Caps(max_tasks=10, max_agents_per_task=100_000, max_agents_total=100_000)


@dataclass(slots=True, frozen=True)
class Check:
    id: str
    claim: str
    passed: bool
    observed: str


@dataclass(slots=True, frozen=True)
class Bucket:
    """One simulated second."""

    t: Seconds
    admitted_units: int
    refused_calls: int
    offered_units: int  # asked for by new arrivals (scenarios with an arrival stream)
    completed_units: int  # finished within 1 s on the backend
    limit_units_per_s: float  # the feedback loop's limit during this second
    # The tracked task's ledger at the end of this second; None unless the scenario tracks one.
    spent_units: int | None = None
    held_units: int | None = None
    remaining_units: int | None = None


@dataclass(slots=True, frozen=True)
class ScenarioResult:
    name: str
    seed: int
    params: dict[str, int]
    checks: tuple[Check, ...]
    summary: dict[str, Number]
    refusals_by_kind: dict[str, int]
    timeline: tuple[Bucket, ...]
    samples: tuple[Refusal, ...]  # the first refusal of each kind seen
    baseline: dict[str, Number] | None = None  # the same run against something simpler
    baseline_name: str = ""


@dataclass(slots=True, frozen=True)
class Param:
    default: int
    low: int
    high: int
    description: str


@dataclass(slots=True, frozen=True)
class Scenario:
    description: str
    params: dict[str, Param]
    run: Callable[[int, dict[str, int], GateFactory], ScenarioResult]


class _Loop:
    """A discrete-event loop: actions on a heap, run in time order, FIFO among equal times."""

    def __init__(self) -> None:
        self.now: Seconds = 0.0
        self._events: list[tuple[Seconds, int, Callable[[], None]]] = []
        self._seq = itertools.count()
        self.stopped_early = False  # hit the horizon or the event cap with work still queued

    def at(self, when: Seconds, action: Callable[[], None]) -> None:
        heapq.heappush(self._events, (when, next(self._seq), action))

    def run(self) -> None:
        for _ in range(_MAX_EVENTS):
            if not self._events or self._events[0][0] > _HORIZON_S:
                break
            self.now, _, action = heapq.heappop(self._events)
            action()
        self.stopped_early = bool(self._events)


class _World(_Loop):
    """The real admission core and the backend model, driven by the loop."""

    def __init__(
        self, seed: int, gate_factory: GateFactory, limits: Limits, backend: BackendParams
    ) -> None:
        super().__init__()
        self.rng = random.Random(seed)
        self.ledger = Ledger(_SCENARIO_CAPS)
        self.gate = gate_factory(self.ledger, limits)
        self.model = BackendModel(backend, random.Random(self.rng.getrandbits(64)))
        self.controller = Controller(LoopParams(), limits.limit_units_per_s)
        self.breaker = Breaker(OutageParams())
        self.breaker_log: list[tuple[Seconds, str]] = []  # when traffic was blocked and reopened
        self.probes = 0  # backend calls made as health checks
        self.revoked_at_block = 0  # promises withdrawn when traffic was blocked
        self.timeouts_at: Counter[int] = Counter()  # timed-out calls, by the second they returned
        self.offered: Counter[int] = Counter()
        self.completed: Counter[int] = Counter()
        self._limit_at: dict[int, float] = {}
        self.budget_task: str | None = None  # set by a scenario whose story is one task's budget
        self._ledger_at: dict[int, tuple[int, int, int]] = {}  # at the start of each second
        self.at(0.0, self._tick)
        self.requests = 0
        self.admissions: list[tuple[Seconds, int]] = []
        self.refusals: Counter[str] = Counter()
        self.samples: dict[Kind, Refusal] = {}
        self._refused_at: Counter[int] = Counter()

    def late(self) -> Seconds:
        return self.rng.uniform(0.0, _LATE_S)

    def _tick(self) -> None:
        """The feedback loop, once a simulated second, for as long as anything else is queued."""
        limit = self.controller.advance(self.now)
        if limit != self.gate.limit:
            self.gate.set_limit(self.now, limit)
        self._limit_at[int(self.now)] = limit
        if self.budget_task is not None:
            self._ledger_at[int(self.now)] = self._budget()
        if self._events:
            self.at(self.now + 1.0, self._tick)

    def call(
        self, task_id: str, agent_id: str, cost: int, done: Callable[[Outcome], None]
    ) -> Refusal | None:
        """One request, as `Admission.call` handles it: decide, run on the backend, settle."""
        self.requests += 1
        probing = self.breaker.blocked
        next_check_in = self.breaker.gate(self.now)
        if next_check_in is not None:
            blocked = self.gate.blocked(self.now, task_id, agent_id, next_check_in)
            self._record(blocked)
            return blocked
        hold = self.gate.decide(self.now, task_id, agent_id, cost)
        if isinstance(hold, Refusal):
            if probing:
                self.breaker.probe_unused()
            self._record(hold)
            return hold
        self.probes += probing
        outcome = self.model.start(self.now, cost)
        self.admissions.append((self.now, cost))
        self.controller.admitted(cost)

        def finish() -> None:
            self.ledger.settle(hold, outcome.consumed)
            if outcome.status != "failed":  # a failure says nothing about load
                self.controller.completed(outcome.duration_s)
            # Work the caller got: a call stopped at its estimate, failed or timed out is not.
            if outcome.status == "ok" and outcome.duration_s <= 1.0:
                self.completed[int(self.now)] += cost
            failed = outcome.status == "failed"
            timed_out = outcome.status == "timeout"
            change = self.breaker.record(
                self.now, ok=not failed and not timed_out, probe=probing, timed_out=timed_out
            )
            if change is not None:
                self.breaker_log.append((self.now, change))
            if change == "blocked":
                self.revoked_at_block += self.gate.revoke_all(self.now)
            if outcome.status == "timeout":
                self.timeouts_at[int(self.now)] += 1
            if outcome.status == "estimate_exceeded":
                self._record(estimate_exceeded(self.ledger.snapshot(task_id), cost))
            elif failed and self.breaker.blocked and (probing or change == "blocked"):
                self._record(backend_unavailable(self.breaker.next_check_in(self.now), None))
            elif outcome.status != "ok":
                self._record(backend_failed(self.ledger.snapshot(task_id), cost, outcome.status))
            done(outcome)

        self.at(self.now + outcome.duration_s, finish)
        return None

    def _budget(self) -> tuple[int, int, int]:
        assert self.budget_task is not None
        task = self.ledger.snapshot(self.budget_task)
        return task.spent, task.held, task.remaining

    def _record(self, refusal: Refusal) -> None:
        self.refusals[refusal.kind.value] += 1
        self.samples.setdefault(refusal.kind, refusal)
        self._refused_at[int(self.now)] += 1

    def peak_units(self, window: Seconds = 1.0) -> int:
        """The most units admitted in any `window` seconds."""
        peak = units = first = 0
        for when, cost in self.admissions:
            units += cost
            while self.admissions[first][0] <= when - window:
                units -= self.admissions[first][1]
                first += 1
            peak = max(peak, units)
        return peak

    def timeline(self) -> tuple[Bucket, ...]:
        admitted: Counter[int] = Counter()
        for when, cost in self.admissions:
            admitted[int(when)] += cost
        last = max([0, *admitted, *self._refused_at, *self.offered, *self.completed])
        limit = self.controller.limit
        final = (None, None, None) if self.budget_task is None else self._budget()
        buckets = []
        for s in range(last + 1):
            limit = self._limit_at.get(s, limit)
            ledger = final if self.budget_task is None else self._ledger_at.get(s + 1, final)
            buckets.append(
                Bucket(
                    float(s),
                    admitted[s],
                    self._refused_at[s],
                    self.offered[s],
                    self.completed[s],
                    round(limit, 1),
                    *ledger,
                )
            )
        return tuple(buckets)

    def result(
        self,
        name: str,
        seed: int,
        params: dict[str, int],
        checks: tuple[Check, ...],
        summary: dict[str, Number],
        baseline: dict[str, Number] | None = None,
        baseline_name: str = "",
    ) -> ScenarioResult:
        return ScenarioResult(
            name,
            seed,
            params,
            checks,
            {**summary, "stopped_early": int(self.stopped_early)},
            dict(sorted(self.refusals.items())),
            self.timeline(),
            tuple(self.samples[kind] for kind in sorted(self.samples)),
            baseline,
            baseline_name,
        )


def _pct(part: int, whole: int) -> float:
    return 100.0 if whole == 0 else round(100.0 * part / whole, 1)


def _fanout(seed: int, params: dict[str, int], gate_factory: GateFactory) -> ScenarioResult:
    agents, budget = params["agents"], params["budget"]
    world = _World(seed, gate_factory, Limits(), BackendParams(estimate_error=0.3))
    task = world.budget_task = world.ledger.create(budget).task_id
    tally: Counter[str] = Counter()
    told: set[str] = set()
    peak = -budget  # the most `spent + held` ever exceeded the budget by

    def audit() -> None:
        nonlocal peak
        snap = world.ledger.snapshot(task)
        peak = max(peak, snap.spent + snap.held - budget, snap.spent - budget)

    def finished(agent: str, outcome: Outcome) -> None:
        audit()
        tally[outcome.status] += 1
        think = world.rng.uniform(0.05, 0.3)
        world.at(world.now + think, partial(attempt, agent, world.rng.randint(1, 10)))

    def attempt(agent: str, cost: int) -> None:
        refusal = world.call(task, agent, cost, partial(finished, agent))
        audit()
        if refusal is None:
            return
        if refusal.kind is Kind.BUDGET_EXHAUSTED:
            remaining = int(refusal.numbers["remaining"])
            if remaining == 0:  # told the budget is empty: this agent stops
                told.add(agent)
                tally["empty"] += 1
                tally["empty_said_so"] += "budget is empty" in refusal.message
            else:  # the narrow_query next step: ask for what is left
                world.at(world.now + 0.05, partial(attempt, agent, remaining))
        elif refusal.retry_after_s is not None:
            world.at(
                world.now + refusal.retry_after_s + world.late(), partial(attempt, agent, cost)
            )

    for i in range(agents):
        world.at(0.0, partial(attempt, f"sub-{i}", world.rng.randint(1, 10)))
    world.run()
    world.gate.sweep(world.now)
    end = world.ledger.snapshot(task)

    checks = (
        Check(
            "S1a",
            "Total spend never goes over the budget by more than one call's estimate error.",
            peak <= 0 and end.spent <= budget,
            f"spent + reserved peaked at {budget + peak} of {budget} units; "
            f"{tally['estimate_exceeded']} calls were stopped at their estimate",
        ),
        Check(
            "S1b",
            "No reserved budget is stuck at the end.",
            end.held == 0,
            f"{end.held} units still reserved after the last event",
        ),
        Check(
            "S1c",
            "When the budget is empty, the refusal says the budget is empty.",
            len(told) == agents and tally["empty"] == tally["empty_said_so"],
            f"{len(told)} of {agents} agents were told; {tally['empty_said_so']} of "
            f"{tally['empty']} such refusals say so",
        ),
    )
    summary: dict[str, Number] = {
        "agents": agents,
        "budget_units": budget,
        "spent_units": end.spent,
        "held_at_end_units": end.held,
        "max_overspend_units": max(0, peak),
        "agents_told_budget_empty": len(told),
        "requests_total": world.requests,
        "calls_admitted": len(world.admissions),
        "calls_stopped_at_estimate": tally["estimate_exceeded"],
        "backend_timeouts": world.model.timeouts,
        "finished_at_s": round(world.now, 2),
    }
    return world.result("fanout", seed, params, checks, summary)


def _herd(seed: int, params: dict[str, int], gate_factory: GateFactory) -> ScenarioResult:
    agents, cost = params["agents"], params["cost"]
    limits, backend = Limits(), BackendParams(estimate_error=0.0)
    world = _World(seed, gate_factory, limits, backend)
    task = world.ledger.create(agents * cost).task_id
    tally: Counter[str] = Counter()
    last_admission = 0.0

    def attempt(agent: str, waited: RetryKind | None) -> None:
        nonlocal last_admission
        refusal = world.call(task, agent, cost, lambda outcome: None)
        on_promise = waited is RetryKind.PROMISE
        tally["promise_returns"] += on_promise
        if refusal is None:
            tally["admitted"] += 1
            tally["promise_kept"] += on_promise
            last_admission = world.now
            return
        tally["refused_again"] += waited is not None
        if refusal.retry_after_s is not None:
            back = world.now + refusal.retry_after_s + world.late()
            world.at(back, partial(attempt, agent, refusal.retry_after_kind))

    for i in range(agents):
        world.at(0.0, partial(attempt, f"agent-{i}", None))
    world.run()

    peak = world.peak_units()
    bound = limits.burst_units + limits.limit_units_per_s * (1.0 + _LATE_S)
    checks = (
        Check(
            "S2a",
            "The backend is never overloaded.",
            world.model.timeouts == 0 and world.model.max_utilization < 1.0,
            f"utilization peaked at {world.model.max_utilization:.0%}; "
            f"{world.model.timeouts} backend calls timed out",
        ),
        Check(
            "S2b",
            "Every agent that waits as told is let in on its first return.",
            tally["promise_kept"] == tally["promise_returns"],
            f"{tally['promise_kept']} of {tally['promise_returns']} returns on a promise "
            "were admitted",
        ),
        Check(
            "I5",
            "Admissions in any second stay within burst + limit x (1 s + the "
            f"{_LATE_S:g} s agents may be late).",
            peak <= bound,
            f"at most {peak} units admitted in any 1 s; the bound is {bound:g}",
        ),
    )
    summary: dict[str, Number] = {
        "agents": agents,
        "admitted_agents": tally["admitted"],
        "requests_total": world.requests,
        "returns_on_promise": tally["promise_returns"],
        "first_return_admitted_pct": _pct(tally["promise_kept"], tally["promise_returns"]),
        "waited_then_refused_again": tally["refused_again"],
        "backend_timeouts": world.model.timeouts,
        "max_utilization_pct": round(100 * world.model.max_utilization, 1),
        "last_admission_s": round(last_admission, 2),
    }
    baseline = _herd_baseline(seed, agents, cost, limits, backend)
    return world.result("herd", seed, params, checks, summary, baseline, "Plain rate limiter")


def _herd_baseline(
    seed: int, agents: int, cost: int, limits: Limits, backend: BackendParams
) -> dict[str, Number]:
    """The same herd against a plain token bucket: same limit and burst, but a refusal carries
    only a whole-second Retry-After computed for that caller alone. Nothing is reserved."""
    loop = _Loop()
    rng = random.Random(seed)
    model = BackendModel(backend, random.Random(rng.getrandbits(64)))
    tally: Counter[str] = Counter()
    tokens, refilled, last_admission = limits.burst_units, 0.0, 0.0

    def attempt(returns: int) -> None:
        nonlocal tokens, refilled, last_admission
        spare = limits.limit_units_per_s * (loop.now - refilled)
        tokens, refilled = min(limits.burst_units, tokens + spare), loop.now
        tally["requests"] += 1
        tally["first_returns"] += returns == 1
        if tokens >= cost:
            tokens -= cost
            model.start(loop.now, cost)
            tally["admitted"] += 1
            tally["first_return_kept"] += returns == 1
            last_admission = loop.now
            return
        tally["refused_again"] += returns >= 1
        retry_after = max(1, math.ceil((cost - tokens) / limits.limit_units_per_s))
        loop.at(loop.now + retry_after + rng.uniform(0.0, _LATE_S), partial(attempt, returns + 1))

    for _ in range(agents):
        loop.at(0.0, partial(attempt, 0))
    loop.run()
    return {
        "admitted_agents": tally["admitted"],
        "requests_total": tally["requests"],
        "first_return_admitted_pct": _pct(tally["first_return_kept"], tally["first_returns"]),
        "waited_then_refused_again": tally["refused_again"],
        "backend_timeouts": model.timeouts,
        "max_utilization_pct": round(100 * model.max_utilization, 1),
        "last_admission_s": round(last_admission, 2),
    }


_RAMP_S: Seconds = 10.0  # overload: arrivals climb from half of capacity to the full load
_WARM_UP_S: Seconds = 15.0  # overload: measured from here on


def _arrivals(
    loop: _Loop, rng: random.Random, peak_per_s: float, start_per_s: float, until: Seconds
) -> Callable[[Callable[[], None]], None]:
    """Poisson arrivals whose rate ramps from `start_per_s` to `peak_per_s`, then holds."""

    def begin(on_arrival: Callable[[], None]) -> None:
        def arrive() -> None:
            on_arrival()
            schedule()

        def schedule() -> None:
            ramp = min(1.0, loop.now / _RAMP_S)
            when = loop.now + rng.expovariate(start_per_s + (peak_per_s - start_per_s) * ramp)
            if when < until:
                loop.at(when, arrive)

        schedule()

    return begin


def _overload(seed: int, params: dict[str, int], gate_factory: GateFactory) -> ScenarioResult:
    duration, blind_share = float(params["duration_s"]), params["blind_pct"] / 100
    backend = BackendParams(estimate_error=0.0)
    capacity = backend.capacity_units_per_s
    peak = capacity * params["load_x"]
    world = _World(seed, gate_factory, Limits(), backend)
    task = world.ledger.create(10**9).task_id
    tally: Counter[str] = Counter()
    ids = itertools.count()

    def attempt(agent: str, blind: bool, tries: int, on_promise: bool) -> None:
        refusal = world.call(task, agent, 1, lambda outcome: None)
        tally["promise_returns"] += on_promise
        if refusal is None:
            tally["promise_kept"] += on_promise
        elif blind:  # ignores what it was told: hammers twice more, then goes away
            if tries < 2:
                again = world.now + world.rng.uniform(0.05, 0.25)
                world.at(again, partial(attempt, agent, True, tries + 1, False))
        elif refusal.retry_after_kind is RetryKind.PROMISE and refusal.retry_after_s is not None:
            back = world.now + refusal.retry_after_s + world.late()
            world.at(back, partial(attempt, agent, False, tries + 1, True))
        else:
            tally["shed"] += 1  # told the queue is too long: this client goes elsewhere

    def arrive() -> None:
        world.offered[int(world.now)] += 1
        attempt(f"c{next(ids)}", world.rng.random() < blind_share, 0, False)

    _arrivals(world, world.rng, peak, capacity / 2, duration)(arrive)
    world.run()

    measured = range(int(_WARM_UP_S), int(duration))
    good = sum(world.completed[s] for s in measured) / len(measured) / capacity
    offered = sum(world.offered[s] for s in measured) / len(measured) / capacity
    limits = [world._limit_at.get(s, world.controller.limit) for s in measured]
    checks = (
        Check(
            "S3",
            f"At {params['load_x']}x the traffic the backend can handle, requests still complete "
            "within 1 s at more than 65 % of capacity.",
            good > 0.65,
            f"after warm-up, {good:.0%} of capacity completed within 1 s on the backend while "
            f"{offered:.0%} of capacity was offered",
        ),
        Check(
            "I3",
            "Every client that waits as told is let in on its return, overload or not.",
            tally["promise_kept"] == tally["promise_returns"],
            f"{tally['promise_kept']} of {tally['promise_returns']} returns on a promise "
            "were admitted",
        ),
    )
    summary: dict[str, Number] = {
        "offered_pct_of_capacity": round(100 * offered, 1),
        "completed_within_1s_pct_of_capacity": round(100 * good, 1),
        "backend_timeouts": world.model.timeouts,
        "max_utilization_pct": round(100 * world.model.max_utilization, 1),
        "limit_lowest_units_per_s": round(min(limits), 1),
        "limit_highest_units_per_s": round(max(limits), 1),
        "requests_total": world.requests,
        "clients_turned_away": tally["shed"],
    }
    baseline = _overload_unprotected(seed, peak, capacity, duration, backend)
    return world.result("overload", seed, params, checks, summary, baseline, "No admission control")


def _overload_unprotected(
    seed: int, peak: float, capacity: float, duration: Seconds, backend: BackendParams
) -> dict[str, Number]:
    """The same arrivals sent straight to the backend, with nothing in front of it."""
    loop = _Loop()
    rng = random.Random(seed)
    model = BackendModel(backend, random.Random(rng.getrandbits(64)))
    tally: Counter[str] = Counter()

    def arrive() -> None:
        outcome = model.start(loop.now, 1)
        measured = _WARM_UP_S <= loop.now + outcome.duration_s < duration
        tally["offered"] += _WARM_UP_S <= loop.now < duration
        tally["good"] += measured and outcome.status == "ok" and outcome.duration_s <= 1.0

    _arrivals(loop, rng, peak, capacity / 2, duration)(arrive)
    loop.run()
    span = (duration - _WARM_UP_S) * capacity
    return {
        "offered_pct_of_capacity": round(100 * tally["offered"] / span, 1),
        "completed_within_1s_pct_of_capacity": round(100 * tally["good"] / span, 1),
        "backend_timeouts": model.timeouts,
        "max_utilization_pct": round(100 * model.max_utilization, 1),
    }


_DROP_AT_S: Seconds = 15.0  # brownout: when the backend loses capacity


def _brownout(seed: int, params: dict[str, int], gate_factory: GateFactory) -> ScenarioResult:
    duration, after = 40.0, float(params["capacity_after"])
    backend = BackendParams(estimate_error=0.0)
    capacity = backend.capacity_units_per_s
    world = _World(seed, gate_factory, Limits(), backend)
    task = world.ledger.create(10**9).task_id
    tally: Counter[str] = Counter()
    ids = itertools.count()

    def drop() -> None:
        world.model.params = replace(backend, capacity_units_per_s=after)

    def attempt(agent: str, on_promise: bool) -> None:
        refusal = world.call(task, agent, 1, lambda outcome: None)
        tally["promise_returns"] += on_promise
        if refusal is None:
            tally["promise_kept"] += on_promise
            return
        told = refusal.kind is Kind.CAPACITY_REDUCED or refusal.lost_promise is not None
        tally["told"] += told
        tally["silent"] += on_promise and not told
        if refusal.retry_after_kind is RetryKind.PROMISE and refusal.retry_after_s is not None:
            back = world.now + refusal.retry_after_s + world.late()
            world.at(back, partial(attempt, agent, True))
        else:
            tally["shed"] += 1

    def arrive() -> None:
        world.offered[int(world.now)] += 1
        attempt(f"c{next(ids)}", False)

    world.at(_DROP_AT_S, drop)
    _arrivals(world, world.rng, 1.5 * capacity, 1.5 * capacity, duration)(arrive)
    world.run()

    limit_before = world._limit_at.get(int(_DROP_AT_S) - 1, world.controller.limit)
    limit_end = world._limit_at.get(int(duration), world.controller.limit)
    # Recovery: the first whole second after the drop in which no timed-out call came back,
    # once any had (a call that times out returns 2 s after it started). The work finished is
    # counted from then until arrivals stop; timeouts after that second are reported apart.
    first = min((s for s in world.timeouts_at if s >= _DROP_AT_S), default=None)
    recovered = int(_DROP_AT_S)
    if first is not None:
        recovered = next(s for s in itertools.count(first) if s not in world.timeouts_at)
    later = sum(n for s, n in world.timeouts_at.items() if s > recovered)
    settled = range(recovered, int(duration))
    done_after = sum(world.completed[s] for s in settled) / max(1, len(settled))
    checks = (
        Check(
            "S4a",
            "In a brownout no promise is broken silently, and the limit is cut to below what "
            "the backend can now handle.",
            tally["silent"] == 0 and limit_end < after,
            f"{tally['silent']} silent refusals of clients returning on a promise; the limit "
            f"went from {limit_before:.0f} to {limit_end:.0f} units/s against a capacity of "
            f"{after:g}",
        ),
        Check(
            "I4",
            "A client whose promise was moved or withdrawn is told so on its next contact.",
            tally["promise_kept"] + tally["told"] >= tally["promise_returns"],
            f"of {tally['promise_returns']} returns on a promise, {tally['promise_kept']} were "
            f"admitted and {tally['told']} were told their slot had moved or been withdrawn",
        ),
    )
    summary: dict[str, Number] = {
        "capacity_before_units_per_s": capacity,
        "capacity_after_units_per_s": after,
        "limit_before_drop_units_per_s": round(limit_before, 1),
        "limit_at_end_units_per_s": round(limit_end, 1),
        "returns_on_promise": tally["promise_returns"],
        "admitted_on_return": tally["promise_kept"],
        "promises_moved_or_revoked": tally["told"],
        "silent_refusals": tally["silent"],
        "clients_turned_away": tally["shed"],
        "backend_timeouts": world.model.timeouts,
        "timeouts_stopped_after_s": recovered - _DROP_AT_S,
        "timeouts_after_recovery": later,
        "completed_after_recovery_units_per_s": round(done_after, 1),
        "completed_after_recovery_pct_of_capacity": round(100 * done_after / after, 1),
        "requests_total": world.requests,
    }
    return world.result("brownout", seed, params, checks, summary)


def _outage(seed: int, params: dict[str, int], gate_factory: GateFactory) -> ScenarioResult:
    duration, start, length = 40.0, _DROP_AT_S, float(params["outage_s"])
    backend = BackendParams(estimate_error=0.0)
    rate = 1.5 * backend.capacity_units_per_s  # above capacity, so promises are queued
    world = _World(seed, gate_factory, Limits(), backend)
    task = world.ledger.create(10**9).task_id
    tally: Counter[str] = Counter()
    ids = itertools.count()

    def switch(down: bool) -> None:
        world.model.params = replace(backend, outage=down)

    def attempt(agent: str, tries: int, on_promise: bool) -> None:
        refusal = world.call(task, agent, 1, lambda outcome: None)
        tally["promise_returns"] += on_promise
        if refusal is None:
            tally["promise_kept"] += on_promise
            return
        told = (
            refusal.kind in (Kind.CAPACITY_REDUCED, Kind.BACKEND_UNAVAILABLE)
            or refusal.lost_promise is not None
        )
        tally["told"] += on_promise and told
        tally["silent"] += on_promise and not told
        tally["withdrawn"] += refusal.lost_promise is LostPromise.REVOKED
        promised = refusal.retry_after_kind is RetryKind.PROMISE
        waits = promised or refusal.kind is Kind.BACKEND_UNAVAILABLE  # until the next check
        if waits and refusal.retry_after_s is not None and tries < 12:
            back = world.now + refusal.retry_after_s + world.late()
            world.at(back, partial(attempt, agent, tries + 1, promised))
        elif refusal.kind is Kind.OVERLOADED:
            tally["shed"] += 1  # told the queue is too long: this client goes elsewhere
        else:
            tally["gave_up"] += 1

    def arrive() -> None:
        world.offered[int(world.now)] += 1
        attempt(f"c{next(ids)}", 0, False)

    world.at(start, partial(switch, True))
    world.at(start + length, partial(switch, False))
    _arrivals(world, world.rng, rate, rate, duration)(arrive)
    world.run()

    blocked_at = next((t for t, what in world.breaker_log if what == "blocked"), None)
    reopened_at = next((t for t, what in world.breaker_log if what == "reopened"), None)
    blocked_after = -1.0 if blocked_at is None else blocked_at - start
    reopened_after = -1.0 if reopened_at is None else reopened_at - (start + length)
    window, interval = OutageParams().window_s, OutageParams().check_interval_s
    checks = (
        Check(
            "S4b",
            "When half the calls fail over 10 s, traffic is blocked; it reopens at the first "
            "successful check.",
            0 <= blocked_after <= window and 0 <= reopened_after <= interval + _LATE_S,
            f"blocked {blocked_after:.1f} s into the outage and reopened {reopened_after:.1f} s "
            f"after the backend recovered; {world.probes} backend calls were made while "
            "blocked, all of them health checks",
        ),
        Check(
            "I4",
            "A client whose promise was withdrawn is told so on its next contact.",
            tally["silent"] == 0,
            f"of {tally['promise_returns']} returns on a promise, {tally['promise_kept']} were "
            f"admitted, {tally['told']} were told why not, {tally['silent']} were not told",
        ),
    )
    summary: dict[str, Number] = {
        "outage_starts_at_s": start,
        "outage_lasts_s": length,
        "blocked_after_s": round(blocked_after, 2),
        "reopened_after_s": round(reopened_after, 2),
        "backend_calls_while_blocked": world.probes,
        "calls_failed_before_the_block": world.refusals["backend_failed"],
        "promises_withdrawn_at_block": world.revoked_at_block,
        "told_promise_withdrawn": tally["withdrawn"],
        "returns_on_promise": tally["promise_returns"],
        "silent_refusals": tally["silent"],
        "clients_turned_away": tally["shed"],
        "clients_gave_up": tally["gave_up"],
        "requests_total": world.requests,
    }
    return world.result("outage", seed, params, checks, summary)


SCENARIOS: dict[str, Scenario] = {
    "fanout": Scenario(
        "Subagents share one task budget and all start at once. Each keeps calling (1 to 10 "
        "units a call, estimates off by up to 30 %) until it is told the budget is empty.",
        {
            "agents": Param(50, 1, 200, "Subagents sharing the budget."),
            "budget": Param(1000, 1, 20_000, "The task's budget, in units."),
        },
        _fanout,
    ),
    "herd": Scenario(
        "Agents all ask at the same instant, then come back when they were told to (up to "
        "0.5 s late). Run again against a plain rate limiter with the same limit.",
        {
            "agents": Param(1000, 1, 2000, "Agents arriving at the same instant."),
            "cost": Param(1, 1, 2, "Units per call."),
        },
        _herd,
    ),
    "overload": Scenario(
        "Arrivals climb over 10 s from half of the backend's capacity to several times it, then "
        "hold. Clients wait as told; `blind_pct` makes a share of them ignore the refusal, "
        "retry twice within a fraction of a second and leave, which wastes the slots promised "
        "to them. The limit is found by the feedback loop alone. "
        "Measured after 15 s, against the same arrivals with nothing in front of the backend. "
        "Why 65 %: latency rises steeply as the backend fills, so the loop holds the limit "
        "where calls stay fast, around 60 to 85 units/s, and 30 % of it is kept free so that "
        "every promise can be honoured. A cooperating client gets a fast call or a promise that "
        "is kept; unprotected, the same load completes nothing in time. Each blind client "
        "leaves a promised slot unused, so the figure falls as `blind_pct` rises. Planned, not "
        "built: an agent that repeatedly fails to return gets a hint instead of a promise.",
        {
            "load_x": Param(3, 1, 4, "Peak arrivals, as a multiple of backend capacity."),
            "blind_pct": Param(0, 0, 100, "Share of clients that ignore refusals (%)."),
            "duration_s": Param(40, 20, 40, "Simulated seconds of arrivals."),
        },
        _overload,
    ),
    "brownout": Scenario(
        "Arrivals hold at 1.5x the backend's capacity and clients wait as told. At 15 s the "
        "backend loses most of its capacity. The feedback loop cuts the limit; promises that "
        "no longer fit are moved or withdrawn, and their owners are told on their next contact.",
        {"capacity_after": Param(40, 20, 80, "Backend capacity after the drop, in units/s.")},
        _brownout,
    ),
    "outage": Scenario(
        "Arrivals hold at 1.5x the backend's capacity, so a queue of promised clients is "
        "waiting, and clients wait as told. At 15 s the backend starts failing every call, "
        "then recovers. Once half the calls of the last "
        "10 s have failed, traffic is blocked and promises are withdrawn; one real call every "
        "2 s checks the backend, and the first that succeeds reopens.",
        {"outage_s": Param(10, 6, 15, "How long the backend fails every call, in seconds.")},
        _outage,
    ),
}


def run_scenario(
    name: str,
    seed: int,
    params: Mapping[str, float] | None = None,
    *,
    gate_factory: GateFactory = Gate,
) -> ScenarioResult:
    """Run one scenario. Raises BadScenario for an unknown name or a bad parameter."""
    scenario = SCENARIOS.get(name)
    if scenario is None:
        raise BadScenario(f"unknown scenario {name!r}; known: {', '.join(SCENARIOS)}")
    resolved = {key: param.default for key, param in scenario.params.items()}
    for key, value in (params or {}).items():
        param = scenario.params.get(key)
        if param is None:
            raise BadScenario(
                f"unknown parameter {key!r} for {name}; known: {', '.join(scenario.params)}"
            )
        if not (math.isfinite(value) and value == int(value) and param.low <= value <= param.high):
            raise BadScenario(
                f"{key} must be a whole number from {param.low} to {param.high}, got {value:g}"
            )
        resolved[key] = int(value)
    return scenario.run(seed, resolved, gate_factory)
