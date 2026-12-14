"""I8: state is bounded. Reaching a cap is an explicit refusal or an eviction, never growth."""

import asyncio

import httpx
import pytest
from fake_clock import FakeClock

from tollbooth.api import create_app
from tollbooth.backend import InstantBackend, Ran
from tollbooth.errors import TaskLimitReached, TaskNotFound
from tollbooth.gate import Gate, Limits
from tollbooth.ledger import AgentsRefused, Caps, Hold, Ledger
from tollbooth.refusals import Kind, Refusal, RetryKind
from tollbooth.scenarios import _MAX_EVENTS, _SCENARIO_CAPS, run_scenario
from tollbooth.service import Admission, Admitted

AMPLE = Limits(limit_units_per_s=1e6, burst_units=1e6)


def test_a_task_at_its_agent_cap_refuses_new_agents_but_still_serves_known_ones() -> None:
    ledger = Ledger(Caps(max_agents_per_task=2))
    task = ledger.create(100).task_id
    first = ledger.reserve(task, "a", 1)
    assert isinstance(first, Hold)
    assert isinstance(ledger.reserve(task, "b", 1), Hold)

    refused = ledger.reserve(task, "c", 1)

    assert refused == AgentsRefused(agents=2, max_agents=2)
    assert ledger.snapshot(task).held == 2  # nothing was held for c
    assert isinstance(ledger.reserve(task, "a", 1), Hold)  # a is not new
    ledger.settle(first, 1)
    assert isinstance(ledger.reserve(task, "b", 1), Hold)


def test_the_gate_turns_the_agent_cap_into_a_refusal_a_model_can_act_on() -> None:
    ledger = Ledger(Caps(max_agents_per_task=1))
    gate, task = Gate(ledger, AMPLE), ledger.create(100).task_id
    assert isinstance(gate.decide(0.0, task, "a", 1), Hold)

    refusal = gate.decide(0.0, task, "b", 1)

    assert isinstance(refusal, Refusal)
    assert refusal.kind is Kind.TOO_MANY_AGENTS
    assert (refusal.retry_after_kind, refusal.retry_after_s) == (RetryKind.NONE, None)
    assert refusal.numbers == {"agents": 1, "max_agents_per_task": 1}
    assert [s.action for s in refusal.next_steps] == ["reuse_agent_id", "report_upward"]
    assert isinstance(gate.decide(0.0, task, "a", 1), Hold)


def test_creating_a_task_at_the_cap_evicts_the_oldest_idle_one() -> None:
    ledger = Ledger(Caps(max_tasks=2))
    oldest, busy = ledger.create(10).task_id, ledger.create(10).task_id

    newer = ledger.create(10).task_id

    with pytest.raises(TaskNotFound):
        ledger.snapshot(oldest)
    assert ledger.snapshot(busy).budget == ledger.snapshot(newer).budget == 10


def test_a_task_with_budget_reserved_is_never_evicted() -> None:
    ledger = Ledger(Caps(max_tasks=2))
    in_flight = ledger.create(10).task_id
    hold = ledger.reserve(in_flight, "a", 5)
    assert isinstance(hold, Hold)
    idle = ledger.create(10).task_id

    ledger.create(10)  # the oldest task is busy, so the idle one goes instead

    with pytest.raises(TaskNotFound):
        ledger.snapshot(idle)
    ledger.settle(hold, 5)
    assert ledger.snapshot(in_flight).spent == 5


def test_when_every_task_is_busy_creation_is_refused() -> None:
    ledger = Ledger(Caps(max_tasks=1))
    ledger.reserve(ledger.create(10).task_id, "a", 5)

    with pytest.raises(TaskLimitReached, match="1 tasks"):
        ledger.create(10)


def test_lost_promise_notes_evict_the_oldest_on_insert() -> None:
    limits = Limits(limit_units_per_s=10.0, burst_units=1.0, promise_window_s=1.0)
    ledger = Ledger()
    gate, task = Gate(ledger, limits, max_notes=2), ledger.create(1000).task_id
    gate.decide(0.0, task, "burst", 1)
    for agent in ("a", "b", "c"):
        gate.decide(0.0, task, agent, 1)  # three promises that nobody comes back for

    gate.sweep(60.0)  # all three expired; only the two newest notes are kept

    assert gate.notes == 2
    assert ledger.snapshot(task).held == 1  # the expired promises' holds were all released
    assert isinstance(gate.decide(60.0, task, "a", 1), Hold)  # a's note is gone: a new caller
    late = gate.decide(60.0, task, "c", 1)
    assert isinstance(late, Refusal) and late.lost_promise is not None  # c's was kept


class _Gated:
    def __init__(self) -> None:
        self.open = asyncio.Event()

    async def run(self, cost: int) -> Ran:
        await self.open.wait()
        return Ran(cost)


async def test_calls_past_the_in_flight_cap_are_refused_at_once() -> None:
    ledger, backend, clock = Ledger(), _Gated(), FakeClock()
    admission = Admission(ledger, backend, clock, limits=AMPLE, max_in_flight=2)
    task = ledger.create(100).task_id

    async with asyncio.TaskGroup() as tg:
        running = [tg.create_task(admission.call(task, f"a{i}", 1)) for i in range(2)]
        await clock.advance(0)
        third = await admission.call(task, "a2", 1)  # returns without waiting for the backend

        assert isinstance(third, Refusal)
        assert third.kind is Kind.TOO_MANY_IN_FLIGHT
        assert third.retry_after_kind is RetryKind.HINT
        assert third.numbers == {"in_flight": 2, "max_in_flight": 2}
        assert ledger.snapshot(task).held == 2  # nothing reserved for the refused call
        backend.open.set()

    assert all(isinstance(call.result(), Admitted) for call in running)
    assert admission.in_flight == 0
    assert isinstance(await admission.call(task, "a2", 1), Admitted)


async def test_the_in_flight_count_comes_back_after_failure_and_cancellation() -> None:
    ledger, backend, clock = Ledger(), _Gated(), FakeClock()
    admission = Admission(ledger, backend, clock, limits=AMPLE, max_in_flight=1)
    task = ledger.create(100).task_id

    async with asyncio.TaskGroup() as tg:
        call = tg.create_task(admission.call(task, "a", 1))
        await clock.advance(0)
        assert admission.in_flight == 1
        call.cancel()
    assert call.cancelled()

    assert admission.in_flight == 0
    backend.open.set()
    assert isinstance(await admission.call(task, "a", 1), Admitted)


async def test_caps_over_http() -> None:
    app = create_app(
        clock=FakeClock(),
        backend=InstantBackend(),
        limits=AMPLE,
        caps=Caps(max_tasks=1, max_agents_per_task=1, max_scenario_runs=0),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = (await client.post("/v1/tasks", json={"budget": 10})).json()["task_id"]
        calls = f"/v1/tasks/{first}/calls"
        assert (await client.post(calls, json={"agent_id": "a", "cost": 1})).status_code == 200

        new_agent = await client.post(calls, json={"agent_id": "b", "cost": 1})
        assert (new_agent.status_code, new_agent.json()["kind"]) == (409, "too_many_agents")
        assert (await client.post(calls, json={"agent_id": "a", "cost": 1})).status_code == 200

        second = await client.post("/v1/tasks", json={"budget": 10})  # evicts the first
        assert second.status_code == 201
        assert (await client.get(f"/v1/tasks/{first}")).status_code == 404

        busy = await client.post("/v1/scenarios/fanout/run", json={"seed": 1})
        assert busy.status_code == 429
        assert "scenario" in busy.json()["detail"]


async def test_scenario_runs_release_their_slot() -> None:
    app = create_app(clock=FakeClock(), backend=InstantBackend(), caps=Caps(max_scenario_runs=1))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for params in ({}, {"agents": 10**9}, {}):  # a rejected run gives its slot back too
            response = await client.post("/v1/scenarios/fanout/run", json={"params": params})
            assert response.status_code in (200, 422)
        assert response.status_code == 200


def test_no_scenario_can_reach_the_agent_cap() -> None:
    """Every scenario agent costs at least one event, and events are capped lower."""
    assert _SCENARIO_CAPS.max_agents_per_task > _MAX_EVENTS
    assert Caps().max_agents_per_task >= 1000  # the live default still fits a big fan-out
    biggest = run_scenario("overload", 1, {"load_x": 4})
    assert "too_many_agents" not in biggest.refusals_by_kind
    assert "too_many_agents" not in run_scenario("herd", 1, {"agents": 2000}).refusals_by_kind


def test_at_the_total_agent_cap_the_oldest_idle_task_makes_room() -> None:
    ledger = Ledger(Caps(max_agents_total=3))
    oldest, newer = ledger.create(100).task_id, ledger.create(100).task_id
    for task, agent in ((oldest, "a"), (oldest, "b"), (newer, "c")):
        hold = ledger.reserve(task, agent, 1)
        assert isinstance(hold, Hold)
        ledger.settle(hold, 1)

    fourth = ledger.reserve(newer, "d", 1)  # a fourth id: the oldest idle task is evicted

    assert isinstance(fourth, Hold)
    with pytest.raises(TaskNotFound):
        ledger.snapshot(oldest)
    assert ledger.agents_total == 2  # c and d: the evicted task's ids are gone with it
    assert ledger.snapshot(newer).spent == 1


def test_at_the_total_agent_cap_with_nothing_to_evict_only_new_agents_are_refused() -> None:
    ledger = Ledger(Caps(max_agents_total=2))
    busy, caller = ledger.create(100).task_id, ledger.create(100).task_id
    assert isinstance(ledger.reserve(busy, "a", 1), Hold)  # held: this task cannot be evicted
    first = ledger.reserve(caller, "b", 1)
    assert isinstance(first, Hold)
    ledger.settle(first, 1)

    refused = ledger.reserve(caller, "c", 1)  # the caller's own task is never evicted either

    assert refused == AgentsRefused(agents=2, max_agents=2, service_wide=True)
    assert ledger.snapshot(busy).held == 1
    assert isinstance(ledger.reserve(caller, "b", 1), Hold)  # a known agent is still served


def test_the_service_wide_agent_refusal_says_which_cap_it_is() -> None:
    ledger = Ledger(Caps(max_agents_total=1))
    gate, task = Gate(ledger, AMPLE), ledger.create(100).task_id
    assert isinstance(gate.decide(0.0, task, "a", 1), Hold)

    refusal = gate.decide(0.0, task, "b", 1)

    assert isinstance(refusal, Refusal)
    assert refusal.kind is Kind.TOO_MANY_AGENTS
    assert refusal.numbers == {"agents_total": 1, "max_agents_total": 1}
    assert "service" in refusal.message


def test_evicting_a_task_at_the_task_cap_releases_its_agent_ids() -> None:
    ledger = Ledger(Caps(max_tasks=1))
    hold = ledger.reserve(ledger.create(100).task_id, "a", 1)
    assert isinstance(hold, Hold)
    ledger.settle(hold, 1)

    ledger.create(100)

    assert ledger.agents_total == 0
