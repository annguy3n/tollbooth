import asyncio

import pytest
from fake_clock import FakeClock

from tollbooth.backend import Ran
from tollbooth.errors import TransportError
from tollbooth.gate import Limits
from tollbooth.ledger import Ledger
from tollbooth.refusals import Kind, Refusal, RetryKind
from tollbooth.service import Admission, Admitted, CallResult

AMPLE = Limits(limit_units_per_s=1e6, burst_units=1e6)  # capacity never binds


class GatedBackend:
    """Holds every call in flight until the test opens the gate."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.in_flight = 0

    async def run(self, cost: int) -> Ran:
        self.in_flight += 1
        await self.gate.wait()
        return Ran(cost)


class HangingBackend:
    async def run(self, cost: int) -> Ran:
        await asyncio.Event().wait()
        return Ran(cost)


class FailingBackend:
    async def run(self, cost: int) -> Ran:
        raise TransportError("connection reset")


async def test_50_concurrent_subagents_cannot_pass_the_budget() -> None:
    """I1 with calls held in flight: all 50 decide before any call settles."""
    clock, ledger, backend = FakeClock(), Ledger(), GatedBackend()
    admission = Admission(ledger, backend, clock, limits=AMPLE)
    task_id = ledger.create(budget=1000).task_id

    async with asyncio.TaskGroup() as tg:
        calls = [tg.create_task(admission.call(task_id, f"a{i}", 30)) for i in range(50)]
        await clock.settle()
        mid = ledger.snapshot(task_id)
        assert backend.in_flight == 33  # 33 * 30 = 990; a 34th would reach 1020
        assert (mid.spent, mid.held) == (0, 990)
        backend.gate.set()

    results: list[CallResult] = [c.result() for c in calls]
    refused = [r for r in results if isinstance(r, Refusal)]
    assert sum(isinstance(r, Admitted) for r in results) == 33
    assert len(refused) == 17
    assert all(r.kind is Kind.BUDGET_EXHAUSTED for r in refused)
    end = ledger.snapshot(task_id)
    assert (end.spent, end.held) == (990, 0)


async def test_budget_refusal_says_when_the_budget_is_empty() -> None:
    ledger = Ledger()
    admission = Admission(ledger, GatedBackend(), FakeClock(), limits=AMPLE)
    task_id = ledger.create(budget=10).task_id
    hold = ledger.reserve(task_id, "a1", 10)
    assert not isinstance(hold, Refusal)

    refusal = await admission.call(task_id, "a2", 5)

    assert isinstance(refusal, Refusal)
    assert refusal.kind is Kind.BUDGET_EXHAUSTED
    assert "empty" in refusal.message
    assert refusal.numbers == {"cost": 5, "budget": 10, "spent": 0, "held": 10, "remaining": 0}
    assert (refusal.retry_after_kind, refusal.retry_after_s) == (RetryKind.NONE, None)
    assert [s.action for s in refusal.next_steps] == ["report_upward"]


async def test_budget_refusal_offers_a_smaller_query_when_some_budget_remains() -> None:
    ledger = Ledger()
    admission = Admission(ledger, GatedBackend(), FakeClock(), limits=AMPLE)
    task_id = ledger.create(budget=3).task_id

    refusal = await admission.call(task_id, "a1", 5)

    assert isinstance(refusal, Refusal)
    assert "empty" not in refusal.message
    assert refusal.numbers["remaining"] == 3
    assert [s.action for s in refusal.next_steps] == ["narrow_query", "report_upward"]


async def test_hung_backend_times_out_and_releases_the_hold() -> None:
    clock, ledger = FakeClock(), Ledger()
    admission = Admission(ledger, HangingBackend(), clock, limits=AMPLE, call_timeout_s=5.0)
    task_id = ledger.create(budget=100).task_id

    async with asyncio.TaskGroup() as tg:
        call = tg.create_task(admission.call(task_id, "a1", 30))
        await clock.advance(4.9)
        assert ledger.snapshot(task_id).held == 30
        await clock.advance(0.2)

    refusal = call.result()
    assert isinstance(refusal, Refusal)
    assert refusal.kind is Kind.BACKEND_FAILED
    assert refusal.retry_after_kind is RetryKind.HINT
    end = ledger.snapshot(task_id)
    assert (end.spent, end.held) == (0, 0)


async def test_backend_error_refunds_the_hold() -> None:
    ledger = Ledger()
    admission = Admission(ledger, FailingBackend(), FakeClock(), limits=AMPLE)
    task_id = ledger.create(budget=100).task_id

    refusal = await admission.call(task_id, "a1", 30)

    assert isinstance(refusal, Refusal)
    assert refusal.kind is Kind.BACKEND_FAILED
    assert "connection reset" in refusal.message
    end = ledger.snapshot(task_id)
    assert (end.spent, end.held) == (0, 0)


async def test_cancelled_call_releases_the_hold() -> None:
    """A client that disconnects mid-call must not leave budget reserved."""
    clock, ledger, backend = FakeClock(), Ledger(), GatedBackend()
    admission = Admission(ledger, backend, clock, limits=AMPLE)
    task_id = ledger.create(budget=100).task_id

    call = asyncio.ensure_future(admission.call(task_id, "a1", 30))
    await clock.settle()
    assert ledger.snapshot(task_id).held == 30
    call.cancel()
    await clock.settle()

    assert call.cancelled()
    end = ledger.snapshot(task_id)
    assert (end.spent, end.held) == (0, 0)


class OverrunningBackend:
    """The query needed more than its estimate, so the backend stopped it at the estimate."""

    async def run(self, cost: int) -> Ran:
        return Ran(consumed=cost, exceeded=True)


class PartialBackend:
    async def run(self, cost: int) -> Ran:
        return Ran(consumed=cost - 2)


async def test_a_call_stopped_at_its_estimate_is_charged_the_hold_and_told_why() -> None:
    ledger = Ledger()
    admission = Admission(ledger, OverrunningBackend(), FakeClock(), limits=AMPLE)
    task_id = ledger.create(budget=100).task_id

    refusal = await admission.call(task_id, "a1", 30)

    assert isinstance(refusal, Refusal)
    assert refusal.kind is Kind.ESTIMATE_EXCEEDED
    assert refusal.retry_after_kind is RetryKind.HINT
    assert refusal.numbers["consumed"] == 30
    assert refusal.numbers["remaining"] == 70
    assert refusal.next_steps[0].action == "raise_estimate"
    end = ledger.snapshot(task_id)
    assert (end.spent, end.held) == (30, 0)  # one wrong guess costs that call, nothing more


async def test_a_call_that_uses_less_than_its_estimate_is_refunded_the_rest() -> None:
    ledger = Ledger()
    admission = Admission(ledger, PartialBackend(), FakeClock(), limits=AMPLE)
    task_id = ledger.create(budget=100).task_id

    admitted = await admission.call(task_id, "a1", 30)

    assert isinstance(admitted, Admitted)
    assert admitted.consumed == 28
    assert ledger.snapshot(task_id).remaining == 72


class SlowBackend:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock

    async def run(self, cost: int) -> Ran:
        await self.clock.sleep(0.5)
        return Ran(cost)


async def test_slow_backend_calls_make_the_service_cut_its_limit() -> None:
    clock, ledger = FakeClock(), Ledger()
    limits = Limits(limit_units_per_s=100.0, burst_units=100.0)
    admission = Admission(ledger, SlowBackend(clock), clock, limits=limits)
    task_id = ledger.create(budget=1000).task_id

    async with asyncio.TaskGroup() as tg:
        for i in range(20):
            tg.create_task(admission.call(task_id, f"a{i}", 1))
        await clock.advance(1.2)  # every call took 0.5 s, far over the 220 ms target
    assert admission.limit == 100.0  # nothing is decided until the next call arrives

    async with asyncio.TaskGroup() as tg:
        tg.create_task(admission.call(task_id, "later", 1))
        await clock.advance(0.6)

    assert admission.limit == pytest.approx(70.0)
