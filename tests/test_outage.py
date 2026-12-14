import asyncio

import pytest
from fake_clock import FakeClock

from tollbooth.backend import Ran
from tollbooth.errors import TaskNotFound, TransportError
from tollbooth.gate import Gate, Limits
from tollbooth.ledger import Ledger
from tollbooth.outage import Breaker, OutageParams
from tollbooth.refusals import Kind, LostPromise, Refusal, RetryKind
from tollbooth.service import Admission, Admitted

PARAMS = OutageParams(window_s=10.0, failure_share=0.5, min_calls=10, check_interval_s=2.0)


def _tripped(now: float = 5.0) -> Breaker:
    breaker = Breaker(PARAMS)
    for i in range(5):
        breaker.record(now - 1.0 + i * 0.1, ok=True, probe=False)
    for i in range(4):
        assert breaker.record(now - 0.5 + i * 0.1, ok=False, probe=False) is None
    assert breaker.record(now, ok=False, probe=False) == "blocked"  # 5 of 10 failed
    return breaker


def test_half_the_calls_failing_in_the_window_blocks_traffic() -> None:
    breaker = _tripped(5.0)

    assert breaker.blocked
    assert breaker.gate(5.5) == pytest.approx(1.5)  # until the next check, 2 s after the block


def test_too_few_calls_or_old_failures_do_not_block() -> None:
    few = Breaker(PARAMS)
    for i in range(9):
        few.record(float(i) * 0.1, ok=False, probe=False)
    old = Breaker(PARAMS)
    for i in range(9):
        old.record(float(i) * 0.1, ok=False, probe=False)  # these leave the 10 s window
    for i in range(20):
        old.record(11.0 + i * 0.1, ok=True, probe=False)

    assert not few.blocked and few.gate(1.0) is None
    assert not old.blocked


def test_one_call_per_check_interval_goes_through_as_the_probe() -> None:
    breaker = _tripped(5.0)

    assert breaker.gate(6.9) == pytest.approx(0.1)
    assert breaker.gate(7.0) is None  # this caller is the probe
    assert breaker.gate(7.0) == pytest.approx(2.0)  # everyone else waits for the next check
    assert breaker.record(7.1, ok=False, probe=True) is None  # the probe failed: still blocked
    assert breaker.gate(8.0) == pytest.approx(1.0)


def test_the_first_successful_probe_reopens_and_nothing_else_does() -> None:
    breaker = _tripped(5.0)

    assert breaker.record(5.2, ok=True, probe=False) is None  # a call admitted before the block
    assert breaker.blocked
    assert breaker.gate(7.0) is None
    assert breaker.record(7.1, ok=True, probe=True) == "reopened"
    assert not breaker.blocked and breaker.gate(7.2) is None
    assert breaker.record(7.3, ok=False, probe=False) is None  # old failures were forgotten


def test_a_probe_that_never_reached_the_backend_hands_its_turn_on() -> None:
    breaker = _tripped(5.0)
    assert breaker.gate(7.0) is None

    breaker.probe_unused()

    assert breaker.gate(7.1) is None


def test_revoking_every_promise_releases_its_hold_and_tells_its_owner() -> None:
    limits = Limits(limit_units_per_s=10.0, burst_units=2.0, promise_window_s=5.0)
    ledger = Ledger()
    gate, task = Gate(ledger, limits), ledger.create(1000).task_id
    gate.decide(0.0, task, "a", 2)
    gate.decide(0.0, task, "b", 7)
    gate.decide(0.0, task, "c", 7)

    gate.revoke_all(0.5)

    assert ledger.snapshot(task).held == 2  # only a's running call
    told = gate.blocked(1.0, task, "b", 1.5)
    assert told.kind is Kind.BACKEND_UNAVAILABLE
    assert told.lost_promise is LostPromise.REVOKED
    assert (told.retry_after_kind, told.retry_after_s) == (RetryKind.HINT, 1.5)
    assert gate.blocked(1.1, task, "b", 1.4).lost_promise is None  # told once
    fresh = gate.decide(3.0, task, "d", 7)  # the revoked slots went back to the limit
    assert isinstance(fresh, Refusal) and fresh.retry_after_s == pytest.approx(1.0)


class _Switchable:
    def __init__(self) -> None:
        self.down = True
        self.calls = 0

    async def run(self, cost: int) -> Ran:
        self.calls += 1
        if self.down:
            raise TransportError("connection refused")
        return Ran(cost)


async def test_the_service_blocks_on_an_outage_and_reopens_on_a_good_probe() -> None:
    clock, ledger, backend = FakeClock(), Ledger(), _Switchable()
    limits = Limits(limit_units_per_s=1e6, burst_units=1e6)
    admission = Admission(ledger, backend, clock, limits=limits, outage=PARAMS)
    task = ledger.create(1000).task_id

    for i in range(9):
        failed = await admission.call(task, f"a{i}", 1)
        assert isinstance(failed, Refusal) and failed.kind is Kind.BACKEND_FAILED
    tripping = await admission.call(task, "a9", 1)  # the failure that blocks traffic says so
    assert isinstance(tripping, Refusal) and tripping.kind is Kind.BACKEND_UNAVAILABLE
    blocked = await admission.call(task, "x", 1)

    assert isinstance(blocked, Refusal)
    assert blocked.kind is Kind.BACKEND_UNAVAILABLE
    assert blocked.retry_after_kind is RetryKind.HINT
    assert blocked.retry_after_s == pytest.approx(2.0)
    assert backend.calls == 10  # the blocked call never reached the backend
    assert ledger.snapshot(task).held == 0

    await clock.advance(2.0)
    probe = await admission.call(task, "x", 1)  # the health check: one real call, and it fails
    assert isinstance(probe, Refusal) and probe.kind is Kind.BACKEND_UNAVAILABLE
    assert backend.calls == 11
    assert isinstance(await admission.call(task, "y", 1), Refusal)
    assert backend.calls == 11

    backend.down = False
    await clock.advance(2.0)
    assert isinstance(await admission.call(task, "x", 1), Admitted)  # the probe succeeds
    assert isinstance(await admission.call(task, "y", 1), Admitted)  # and traffic is back
    assert (backend.calls, ledger.snapshot(task).spent) == (13, 2)


class _HangsOnItsEleventhCall(_Switchable):
    async def run(self, cost: int) -> Ran:
        if self.calls == 10:
            self.calls += 1
            await asyncio.Event().wait()
        self.down = self.calls < 10
        return await super().run(cost)


async def test_a_cancelled_probe_hands_the_health_check_to_the_next_caller() -> None:
    clock, ledger, backend = FakeClock(), Ledger(), _HangsOnItsEleventhCall()
    limits = Limits(limit_units_per_s=1e6, burst_units=1e6)
    admission = Admission(ledger, backend, clock, limits=limits, outage=PARAMS)
    task = ledger.create(1000).task_id
    for i in range(10):
        await admission.call(task, f"a{i}", 1)
    await clock.advance(2.0)

    async with asyncio.TaskGroup() as tg:
        probe = tg.create_task(admission.call(task, "x", 1))  # the health check hangs
        await clock.advance(0)
        probe.cancel()  # its client goes away

    assert probe.cancelled()
    assert ledger.snapshot(task).held == 0
    # No wait for another interval: the very next caller is the health check, and it succeeds.
    assert isinstance(await admission.call(task, "y", 1), Admitted)
    assert isinstance(await admission.call(task, "z", 1), Admitted)


class _Scripted:
    """Fails ten calls at once, then does whatever `then` says, taking `takes` seconds."""

    def __init__(self, clock: FakeClock, then: str, takes: float = 0.0) -> None:
        self.clock, self.then, self.takes, self.calls = clock, then, takes, 0

    async def run(self, cost: int) -> Ran:
        self.calls += 1
        if self.calls <= 10:
            raise TransportError("connection refused")
        if self.then == "hang":
            await asyncio.Event().wait()
        await self.clock.sleep(self.takes)
        if self.then == "fail":
            raise TransportError("connection refused")
        return Ran(cost)


async def _blocked(then: str, takes: float = 0.0) -> tuple[Admission, Ledger, FakeClock, str]:
    clock, ledger = FakeClock(), Ledger()
    limits = Limits(limit_units_per_s=50.0, burst_units=1e6)
    admission = Admission(
        ledger, _Scripted(clock, then, takes), clock, limits=limits, outage=PARAMS
    )
    task = ledger.create(1000).task_id
    for i in range(10):
        await admission.call(task, f"a{i}", 1)
    await clock.advance(2.0)
    return admission, ledger, clock, task


async def test_a_failed_probe_is_refunded_in_full_and_leaves_the_limit_alone() -> None:
    admission, ledger, clock, task = await _blocked("fail", takes=3.0)  # slow, then fails
    before = admission.limit

    async with asyncio.TaskGroup() as tg:
        probe = tg.create_task(admission.call(task, "x", 7))
        await clock.advance(0)
        assert ledger.snapshot(task).held == 7  # the probe is a real call with a real hold
        await clock.advance(3.0)

    refusal = probe.result()
    assert isinstance(refusal, Refusal)
    assert refusal.kind is Kind.BACKEND_UNAVAILABLE  # not backend_failed, not estimate_exceeded
    task_now = ledger.snapshot(task)
    assert (task_now.spent, task_now.held, task_now.remaining) == (0, 0, 1000)  # 100 % refunded
    for _ in range(4):  # later checks close the loop's windows: slow failures cut nothing
        async with asyncio.TaskGroup() as tg:
            tg.create_task(admission.call(task, "x", 7))
            await clock.advance(3.0)
    assert admission.limit == before
    assert ledger.snapshot(task).remaining == 1000


async def test_a_probe_that_times_out_does_not_reopen_traffic() -> None:
    admission, ledger, clock, task = await _blocked("hang")

    async with asyncio.TaskGroup() as tg:
        probe = tg.create_task(admission.call(task, "x", 1))
        await clock.advance(5.0)  # the call timeout

    refusal = probe.result()
    assert isinstance(refusal, Refusal) and refusal.kind is Kind.BACKEND_UNAVAILABLE
    assert ledger.snapshot(task).held == 0
    async with asyncio.TaskGroup() as tg:
        nxt = tg.create_task(admission.call(task, "y", 1))  # the next check is due: it probes
        await clock.advance(0)
        still = await admission.call(task, "z", 1)  # everyone else is still turned away
        nxt.cancel()
    assert isinstance(still, Refusal) and still.kind is Kind.BACKEND_UNAVAILABLE


async def test_a_call_for_an_unknown_task_does_not_use_up_the_health_check() -> None:
    admission, _, _, task = await _blocked("ok")

    with pytest.raises(TaskNotFound):
        await admission.call("t_nope", "x", 1)  # arrives exactly when the check is due

    assert isinstance(await admission.call(task, "x", 1), Admitted)  # the check still happens


async def test_failed_calls_are_not_latency_samples_for_the_feedback_loop() -> None:
    """A backend that fails fast must not look healthy and push the limit up."""
    clock, ledger = FakeClock(), Ledger()
    limits = Limits(limit_units_per_s=20.0, burst_units=1e6)
    never_block = OutageParams(min_calls=10**6)
    admission = Admission(ledger, _Switchable(), clock, limits=limits, outage=never_block)
    task = ledger.create(10**6).task_id

    for _ in range(5):  # five windows, each with 15 fast failures and well over half the limit
        for i in range(15):
            await admission.call(task, f"a{i}", 1)
        await clock.advance(1.0)
    await admission.call(task, "a0", 1)

    assert admission.limit == 20.0
