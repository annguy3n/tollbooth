import pytest

from tollbooth.gate import Gate
from tollbooth.ledger import Hold
from tollbooth.refusals import Refusal, overloaded
from tollbooth.scenarios import SCENARIOS, ScenarioResult, run_scenario


def _failed(result: ScenarioResult) -> list[str]:
    return [f"{c.id}: {c.observed}" for c in result.checks if not c.passed]


def test_the_scenarios_for_this_slice_exist() -> None:
    assert {"fanout", "herd"} <= set(SCENARIOS)


@pytest.mark.parametrize("seed", range(200))
def test_fanout_holds_the_budget_criteria(seed: int) -> None:
    """S1: 50 subagents against one 1000-unit budget at once."""
    result = run_scenario("fanout", seed)

    assert _failed(result) == []
    assert {"S1a", "S1b", "S1c"} <= {c.id for c in result.checks}
    assert result.summary["max_overspend_units"] == 0
    assert result.summary["held_at_end_units"] == 0
    assert 0 < result.summary["spent_units"] <= 1000
    assert result.refusals_by_kind.get("budget_exhausted", 0) >= 50  # every agent is told


@pytest.mark.parametrize("seed", range(200))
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
    biggest = run_scenario("herd", 1, {"agents": 2000, "cost": 5})

    assert biggest.summary["stopped_early"] == 1
    assert biggest.summary["requests_total"] <= 30_000
    assert run_scenario("herd", 1).summary["stopped_early"] == 0
    assert run_scenario("fanout", 1).summary["stopped_early"] == 0


def test_results_carry_a_timeline_and_sample_refusals() -> None:
    result = run_scenario("fanout", 5)

    assert len(result.timeline) > 5
    assert result.timeline[0].t == 0.0
    assert sum(b.admitted_units for b in result.timeline) >= result.summary["spent_units"]
    assert {r.kind.value for r in result.samples} >= {"rate_limited", "budget_exhausted"}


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
