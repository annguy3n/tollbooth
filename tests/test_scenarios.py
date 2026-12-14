import itertools
from functools import partial

import pytest

from tollbooth.backend import BackendParams
from tollbooth.errors import BadScenario
from tollbooth.gate import Gate, Limits
from tollbooth.ledger import Hold
from tollbooth.refusals import Refusal, overloaded
from tollbooth.scenarios import SCENARIOS, ScenarioResult, _World, run_scenario

FAST, REST = range(10), range(10, 200)  # the gate runs FAST; `pytest -m slow` runs the REST


def _failed(result: ScenarioResult) -> list[str]:
    return [f"{c.id}: {c.observed}" for c in result.checks if not c.passed]


def test_the_scenarios_for_this_slice_exist() -> None:
    assert {"fanout", "herd", "overload", "brownout", "outage"} <= set(SCENARIOS)


@pytest.mark.parametrize("seed", FAST)
def test_fanout_holds_the_budget_criteria(seed: int) -> None:
    """S1: 50 subagents against one 1000-unit budget at once."""
    result = run_scenario("fanout", seed)

    assert _failed(result) == []
    assert {"S1a", "S1b", "S1c"} <= {c.id for c in result.checks}
    assert result.summary["max_overspend_units"] == 0
    assert result.summary["held_at_end_units"] == 0
    assert result.summary["agents_told_budget_empty"] == 50
    assert 0 < result.summary["spent_units"] <= 1000
    assert result.refusals_by_kind.get("budget_exhausted", 0) >= 50  # every agent is told


@pytest.mark.parametrize("seed", FAST)
def test_herd_keeps_every_promise_without_overloading_the_backend(seed: int) -> None:
    """S2: 1000 agents at the same instant, at a fixed limit."""
    result = run_scenario("herd", seed)

    assert _failed(result) == []
    assert {"S2a", "S2b", "I5"} <= {c.id for c in result.checks}
    assert result.summary["agents"] == 1000
    assert result.summary["admitted_agents"] == 1000
    assert result.summary["returns_on_promise"] >= 990
    assert result.summary["first_return_admitted_pct"] == 100.0
    assert result.summary["backend_timeouts"] == 0
    assert result.summary["max_utilization_pct"] <= 100.0


def test_herd_compares_against_a_plain_limiter() -> None:
    result = run_scenario("herd", 1)

    assert result.baseline is not None
    assert result.baseline["waited_then_refused_again"] > 1000  # hints are not promises
    assert result.baseline["first_return_admitted_pct"] < 50.0
    assert result.summary["waited_then_refused_again"] == 0


def test_a_scenario_is_a_pure_function_of_name_seed_and_params() -> None:
    """I7."""
    assert run_scenario("herd", 11) == run_scenario("herd", 11)
    assert run_scenario("fanout", 11) == run_scenario("fanout", 11)
    assert run_scenario("fanout", 11) != run_scenario("fanout", 12)
    small = run_scenario("herd", 11, {"agents": 200})
    assert small.summary["agents"] == 200
    assert small.params["agents"] == 200


def test_the_largest_allowed_run_is_cut_short_instead_of_running_long() -> None:
    """The endpoint is public: a run is bounded in events, and says when it was cut."""
    biggest = run_scenario("herd", 1, {"agents": 2000, "cost": 2})

    assert biggest.summary["stopped_early"] == 1
    assert biggest.summary["requests_total"] <= 60_000
    assert run_scenario("herd", 1).summary["stopped_early"] == 0
    assert run_scenario("fanout", 1).summary["stopped_early"] == 0


def test_results_carry_a_timeline_and_sample_refusals() -> None:
    result = run_scenario("fanout", 5)

    assert len(result.timeline) > 5
    assert result.timeline[0].t == 0.0
    assert sum(b.admitted_units for b in result.timeline) >= result.summary["spent_units"]
    assert {r.kind.value for r in result.samples} >= {"rate_limited", "budget_exhausted"}


def test_fanout_timeline_carries_the_budget_ledger_second_by_second() -> None:
    result = run_scenario("fanout", 5)

    spent = [b.spent_units for b in result.timeline]
    assert None not in spent and spent == sorted(spent, key=lambda v: v or 0)  # only ever grows
    for bucket in result.timeline:
        assert bucket.spent_units is not None and bucket.held_units is not None
        assert bucket.spent_units + bucket.held_units + (bucket.remaining_units or 0) == 1000
    last = result.timeline[-1]
    assert (last.spent_units, last.held_units) == (result.summary["spent_units"], 0)
    assert result.timeline[0].held_units  # budget is reserved from the first second
    assert (
        run_scenario("herd", 5, {"agents": 50}).timeline[0].spent_units is None
    )  # no budget story


class _PromiseBreakingGate(Gate):
    """A deliberately broken core: it refuses callers who come back on their promise."""

    def decide(self, now: float, task_id: str, agent_id: str, cost: int) -> Hold | Refusal:
        had_promise = (task_id, agent_id) in self._promises
        result = super().decide(now, task_id, agent_id, cost)
        if had_promise and isinstance(result, Hold):
            self._ledger.settle(result, 0)
            return overloaded(cost, 99.0, 30.0, 80.0, None)
        return result


def test_the_checker_catches_a_core_that_breaks_promises() -> None:
    result = run_scenario("herd", 1, {"agents": 200}, gate_factory=_PromiseBreakingGate)

    assert any(c.id == "S2b" and not c.passed for c in result.checks)


@pytest.mark.parametrize(
    ("name", "params", "message"),
    [
        ("nope", {}, "unknown scenario"),
        ("herd", {"agents": 10**9}, "agents"),
        ("herd", {"agents": 0}, "agents"),
        ("fanout", {"colour": 3}, "colour"),
    ],
)
def test_bad_scenario_requests_are_rejected(
    name: str, params: dict[str, float], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        run_scenario(name, 1, params)


@pytest.mark.parametrize("seed", FAST)
def test_overload_keeps_the_backend_useful_at_three_times_capacity(seed: int) -> None:
    """S3: at 3x load, more than 65 % of capacity still completes within 1 s on the backend."""
    result = run_scenario("overload", seed)

    assert _failed(result) == []
    assert {"S3", "I3"} <= {c.id for c in result.checks}
    assert result.summary["stopped_early"] == 0
    assert result.summary["completed_within_1s_pct_of_capacity"] > 65.0
    assert result.summary["offered_pct_of_capacity"] > 270.0  # it really was about 3x


def test_overload_shows_the_loop_moving_the_limit_and_the_unprotected_collapse() -> None:
    result = run_scenario("overload", 3)

    limits = [b.limit_units_per_s for b in result.timeline]
    assert max(limits) > 80.0  # it climbed from its starting value under load
    assert any(later < 0.75 * earlier for earlier, later in itertools.pairwise(limits))  # and cut
    assert max(b.offered_units for b in result.timeline) > 250
    assert sum(b.completed_units for b in result.timeline) > 0
    assert {"overloaded", "rate_limited"} <= set(result.refusals_by_kind)
    assert result.baseline is not None and result.baseline_name
    assert result.baseline["completed_within_1s_pct_of_capacity"] < 20.0
    assert run_scenario("overload", 3) == result


def test_clients_that_ignore_refusals_cost_capacity_but_break_no_promise() -> None:
    """A known limit, kept visible: a no-show's slot is wasted, so throughput drops."""
    blind = run_scenario("overload", 1, {"blind_pct": 50})
    waiting = run_scenario("overload", 1)

    key = "completed_within_1s_pct_of_capacity"
    assert 45.0 < blind.summary[key] < waiting.summary[key]
    assert "too_early" in blind.refusals_by_kind
    assert next(c for c in blind.checks if c.id == "I3").passed


@pytest.mark.parametrize("seed", FAST)
def test_brownout_never_breaks_a_promise_silently(seed: int) -> None:
    """S4a: the backend loses most of its capacity mid-run."""
    result = run_scenario("brownout", seed)

    assert _failed(result) == []
    assert {"S4a", "I4"} <= {c.id for c in result.checks}
    assert result.summary["stopped_early"] == 0
    assert result.summary["silent_refusals"] == 0
    assert result.summary["promises_moved_or_revoked"] > 0  # the drop really bit
    assert result.summary["limit_at_end_units_per_s"] < result.summary["capacity_after_units_per_s"]
    assert result.refusals_by_kind.get("capacity_reduced", 0) > 0
    # Recovery is reported: when the last backend timeout came back, and the work done after it.
    assert result.summary["backend_timeouts"] > 0
    assert 0 < result.summary["timeouts_stopped_after_s"] <= 10
    assert result.summary["timeouts_after_recovery"] <= 20  # the burst ends; strays are counted
    assert 40 < result.summary["completed_after_recovery_pct_of_capacity"] <= 100
    rate, after = "completed_after_recovery_units_per_s", "capacity_after_units_per_s"
    assert result.summary[rate] <= result.summary[after]


@pytest.mark.parametrize("seed", FAST)
def test_outage_blocks_traffic_and_reopens_on_the_first_good_check(seed: int) -> None:
    """S4b: the backend fails every call for 10 s, then recovers."""
    result = run_scenario("outage", seed)

    assert _failed(result) == []
    assert {"S4b", "I4"} <= {c.id for c in result.checks}
    summary = result.summary
    assert summary["stopped_early"] == 0
    assert 0 < summary["blocked_after_s"] <= 10.0
    assert 0 <= summary["reopened_after_s"] <= 2.5  # within one check interval of recovery
    assert summary["backend_calls_while_blocked"] <= 6  # health checks only
    assert summary["silent_refusals"] == 0
    assert result.refusals_by_kind["backend_unavailable"] > 0
    # Arrivals exceed capacity, so a queue of promises is waiting when the block trips.
    assert summary["promises_withdrawn_at_block"] >= 100
    assert summary["told_promise_withdrawn"] >= 100
    after = [b.completed_units for b in result.timeline if 30 <= b.t < 38]
    assert min(after) > 30  # traffic really came back


@pytest.mark.slow
@pytest.mark.parametrize("seed", REST)
def test_all_criteria_hold_over_the_remaining_seeds(seed: int) -> None:
    """With the FAST seeds above, the 200 seeds the design's acceptance asks for."""
    test_fanout_holds_the_budget_criteria(seed)
    test_herd_keeps_every_promise_without_overloading_the_backend(seed)
    test_overload_keeps_the_backend_useful_at_three_times_capacity(seed)
    test_brownout_never_breaks_a_promise_silently(seed)
    test_outage_blocks_traffic_and_reopens_on_the_first_good_check(seed)


def test_herd_cost_is_limited_to_the_range_the_promise_holds_in() -> None:
    assert SCENARIOS["herd"].params["cost"].high == 2
    with pytest.raises(BadScenario):
        run_scenario("herd", 1, {"cost": 3})
    assert _failed(run_scenario("herd", 1, {"cost": 2})) == []


def test_overload_says_why_its_target_is_65_percent_and_what_blind_clients_cost() -> None:
    about = SCENARIOS["overload"].description
    assert "65 %" in about and "hint instead of a promise" in about


def test_calls_stopped_at_their_estimate_are_not_counted_as_completed_work() -> None:
    world = _World(3, Gate, Limits(1e6, 1e6), BackendParams(estimate_error=0.9))
    task = world.ledger.create(10**9).task_id
    outcomes: list[tuple[int, str]] = []
    for i in range(200):
        world.at(i * 0.01, partial(_one_call, world, task, i, outcomes))
    world.run()

    statuses = {status for _, status in outcomes}
    assert {"ok", "estimate_exceeded"} <= statuses  # the run really has both
    assert sum(world.completed.values()) == sum(c for c, status in outcomes if status == "ok")


def _one_call(world: _World, task: str, i: int, outcomes: list[tuple[int, str]]) -> None:
    cost = 2 + i % 5
    world.call(task, f"a{i}", cost, lambda outcome: outcomes.append((cost, outcome.status)))
