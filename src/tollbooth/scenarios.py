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
from dataclasses import dataclass
from functools import partial

from tollbooth.backend import BackendModel, BackendParams, Outcome
from tollbooth.clock import Seconds
from tollbooth.errors import BadScenario
from tollbooth.gate import Gate, Limits
from tollbooth.ledger import Ledger
from tollbooth.refusals import Kind, Refusal, RetryKind, backend_failed, estimate_exceeded

type Number = int | float
type GateFactory = Callable[[Ledger, Limits], Gate]

_LATE_S: Seconds = 0.5  # agents come back up to this long after the time they were given
_HORIZON_S: Seconds = 900.0  # nothing is simulated past this
_MAX_EVENTS = 30_000  # nor past this many events: a run on the public service stays cheap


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
    baseline: dict[str, Number] | None = None  # the same run against a plain rate limiter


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
        self.ledger = Ledger()
        self.gate = gate_factory(self.ledger, limits)
        self.model = BackendModel(backend, random.Random(self.rng.getrandbits(64)))
        self.requests = 0
        self.admissions: list[tuple[Seconds, int]] = []
        self.refusals: Counter[str] = Counter()
        self.samples: dict[Kind, Refusal] = {}
        self._refused_at: Counter[int] = Counter()

    def late(self) -> Seconds:
        return self.rng.uniform(0.0, _LATE_S)

    def call(
        self, task_id: str, agent_id: str, cost: int, done: Callable[[Outcome], None]
    ) -> Refusal | None:
        """One request, as `Admission.call` handles it: decide, run on the backend, settle."""
        self.requests += 1
        hold = self.gate.decide(self.now, task_id, agent_id, cost)
        if isinstance(hold, Refusal):
            self._record(hold)
            return hold
        outcome = self.model.start(self.now, cost)
        self.admissions.append((self.now, cost))

        def finish() -> None:
            self.ledger.settle(hold, outcome.consumed)
            task = self.ledger.snapshot(task_id)
            if outcome.status == "estimate_exceeded":
                self._record(estimate_exceeded(task, cost))
            elif outcome.status != "ok":
                self._record(backend_failed(task, cost, outcome.status))
            done(outcome)

        self.at(self.now + outcome.duration_s, finish)
        return None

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
        last = max([0, *admitted, *self._refused_at])
        return tuple(Bucket(float(s), admitted[s], self._refused_at[s]) for s in range(last + 1))

    def result(
        self,
        name: str,
        seed: int,
        params: dict[str, int],
        checks: tuple[Check, ...],
        summary: dict[str, Number],
        baseline: dict[str, Number] | None = None,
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
        )


def _pct(part: int, whole: int) -> float:
    return 100.0 if whole == 0 else round(100.0 * part / whole, 1)


def _fanout(seed: int, params: dict[str, int], gate_factory: GateFactory) -> ScenarioResult:
    agents, budget = params["agents"], params["budget"]
    world = _World(seed, gate_factory, Limits(), BackendParams(estimate_error=0.3))
    task = world.ledger.create(budget).task_id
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
    return world.result("herd", seed, params, checks, summary, baseline)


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
            "cost": Param(1, 1, 5, "Units per call."),
        },
        _herd,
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
