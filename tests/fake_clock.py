"""FakeClock: virtual time for deterministic tests. Test-only; production uses SystemClock."""

import asyncio
import heapq
import itertools
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from types import TracebackType

from tollbooth.clock import Seconds

# Event-loop turns `FakeClock.settle` yields so woken tasks run to their next await.
# Override `settle` for deeper chains of wake-ups (e.g. wait for quiescence instead).
_SETTLE_TURNS = 20


@dataclass(slots=True, order=True)
class _Timer:
    deadline: Seconds
    seq: int  # FIFO among equal deadlines
    fire: Callable[[], object] = field(compare=False)
    cancelled: bool = field(default=False, compare=False)


class FakeClock:
    """Virtual time for deterministic tests. Nothing happens until `advance()` is awaited.

    Matches asyncio where tests can tell: `sleep(0)` and `timeout(0)` need no advance, a
    deadline in the past fires at the current time (time never moves backwards), and a
    timeout racing an outside cancel stays a cancel.
    """

    def __init__(self, start: Seconds = 0.0, wall: Seconds = 1_800_000_000.0) -> None:
        self._now = start
        self._wall_offset = wall - start  # wall time moves with monotonic time unless jumped
        self._timers: list[_Timer] = []
        self._seq = itertools.count()

    def monotonic(self) -> Seconds:
        return self._now

    def now(self) -> Seconds:
        return self._now + self._wall_offset

    def jump_wall(self, seconds: Seconds) -> None:
        """Move only the wall clock (NTP step, manual change), forwards or back."""
        self._wall_offset += seconds

    def pending(self) -> int:
        """Live timers (sleeps and timeouts not yet fired or cancelled)."""
        return sum(1 for timer in self._timers if not timer.cancelled)

    async def sleep(self, seconds: Seconds) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)  # like asyncio: just yield once
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def wake() -> None:
            if not future.done():
                future.set_result(None)

        timer = self._schedule(self._now + seconds, wake)
        try:
            await future
        finally:
            timer.cancelled = True  # cancelled sleeps leave no timer behind

    def timeout(self, seconds: Seconds) -> AbstractAsyncContextManager[object]:
        return _FakeTimeout(self, self._now + seconds)

    async def advance(self, seconds: Seconds) -> None:
        """Move time forward, firing due timers in deadline order, then let woken tasks run."""
        await self.settle()
        target = self._now + max(seconds, 0.0)
        while self._timers and self._timers[0].deadline <= target:
            timer = heapq.heappop(self._timers)
            if timer.cancelled:
                continue
            self._now = max(self._now, timer.deadline)  # a past deadline fires now
            timer.cancelled = True
            timer.fire()
            await self.settle()
        self._now = target

    async def settle(self) -> None:
        """Let woken tasks run to their next await. Override for deeper wake-up chains."""
        for _ in range(_SETTLE_TURNS):
            await asyncio.sleep(0)

    def _schedule(self, deadline: Seconds, fire: Callable[[], object]) -> _Timer:
        timer = _Timer(deadline, next(self._seq), fire)
        heapq.heappush(self._timers, timer)
        if len(self._timers) > 64 and self.pending() < len(self._timers) // 2:
            self._timers = [t for t in self._timers if not t.cancelled]  # compact
            heapq.heapify(self._timers)
        return timer


class _FakeTimeout:
    def __init__(self, clock: FakeClock, deadline: Seconds) -> None:
        self._clock = clock
        self._deadline = deadline
        self._task: asyncio.Task[object] | None = None
        self._timer: _Timer | None = None
        self._cancelling = 0
        self._expired = False

    async def __aenter__(self) -> None:
        self._task = asyncio.current_task()
        if self._task is not None:
            self._cancelling = self._task.cancelling()
        if self._deadline <= self._clock.monotonic():
            # Like asyncio.timeout(0): expire at the block's first await, with no advance.
            asyncio.get_running_loop().call_soon(self._expire)
        else:
            self._timer = self._clock._schedule(self._deadline, self._expire)

    def _expire(self) -> None:
        if self._task is not None:
            self._expired = True
            self._task.cancel()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        task, self._task = self._task, None
        if self._timer is not None:
            self._timer.cancelled = True  # a finished block leaves no timer behind
        if not self._expired or task is None:
            return
        # Our cancel is spent either way; it's a timeout only if nobody else cancelled too.
        if task.uncancel() <= self._cancelling and exc_type is asyncio.CancelledError:
            raise TimeoutError from exc
