import asyncio

import pytest
from fake_clock import FakeClock

from tollbooth.clock import Clock, SystemClock


def test_clocks_satisfy_protocol() -> None:
    clocks: list[Clock] = [SystemClock(), FakeClock()]

    assert len(clocks) == 2


async def test_concurrent_sleepers_wake_in_deadline_order() -> None:
    clock = FakeClock()
    woke: list[tuple[str, float]] = []

    async def sleeper(name: str, seconds: float) -> None:
        await clock.sleep(seconds)
        woke.append((name, clock.monotonic()))

    async with asyncio.TaskGroup() as tg:
        tg.create_task(sleeper("slow", 2.0))
        tg.create_task(sleeper("fast", 1.0))
        await clock.advance(2.0)

    assert woke == [("fast", 1.0), ("slow", 2.0)]


async def test_timeout_fires_on_virtual_time_only() -> None:
    clock = FakeClock()

    async def stuck() -> None:
        async with clock.timeout(5.0):
            await clock.sleep(60.0)

    task = asyncio.create_task(stuck())
    await clock.advance(4.9)
    assert not task.done()

    await clock.advance(0.1)
    with pytest.raises(TimeoutError):
        await task


async def test_timeout_does_not_fire_after_block_exits() -> None:
    clock = FakeClock()

    async with clock.timeout(1.0):
        pass
    await clock.advance(5.0)

    assert clock.monotonic() == 5.0


async def test_wall_time_follows_monotonic_time_until_jumped() -> None:
    clock = FakeClock(wall=1_000.0)

    await clock.advance(5.0)
    assert clock.now() == 1_005.0
    clock.jump_wall(-600.0)  # an NTP step back: monotonic time is unaffected
    assert (clock.now(), clock.monotonic()) == (405.0, 5.0)


async def test_an_outside_cancel_racing_the_deadline_stays_a_cancel() -> None:
    task: asyncio.Task[None] | None = None

    class Racing(FakeClock):
        async def settle(self) -> None:
            if self.monotonic() == 1.0 and task is not None and not task.done():
                task.cancel()  # the owner cancels in the same instant the deadline fired
            await super().settle()

    clock = Racing()

    async def guarded() -> None:
        async with clock.timeout(1.0):
            await clock.sleep(60.0)

    task = asyncio.create_task(guarded())
    await clock.advance(1.0)

    with pytest.raises(asyncio.CancelledError):  # not TimeoutError: like asyncio.timeout
        await task


async def test_timeout_zero_and_sleep_zero_need_no_advance() -> None:
    clock = FakeClock()

    with pytest.raises(TimeoutError):
        async with clock.timeout(0.0):
            await asyncio.Event().wait()  # asyncio.timeout(0) cancels at the first await
    await clock.sleep(0.0)  # yields once, like asyncio.sleep(0)


async def test_time_never_moves_backwards() -> None:
    clock = FakeClock(start=10.0)
    woke: list[float] = []

    async def late() -> None:
        await clock.sleep(-5.0)
        woke.append(clock.monotonic())

    async with asyncio.TaskGroup() as tg:
        tg.create_task(late())
        await clock.advance(1.0)

    assert woke == [10.0] and clock.monotonic() == 11.0


async def test_finished_timeouts_and_cancelled_sleeps_leave_no_timers() -> None:
    clock = FakeClock()
    for _ in range(100):
        async with clock.timeout(10.0):
            pass
    sleeper = asyncio.create_task(clock.sleep(10.0))
    await clock.advance(0.0)
    sleeper.cancel()
    await clock.advance(0.0)

    assert clock.pending() == 0


async def test_settle_can_be_overridden() -> None:
    calls: list[float] = []

    class Counting(FakeClock):
        async def settle(self) -> None:
            calls.append(self.monotonic())
            await super().settle()

    clock = Counting()
    sleeper = asyncio.create_task(clock.sleep(1.0))
    await clock.advance(2.0)

    assert sleeper.done() and calls == [0.0, 1.0]
