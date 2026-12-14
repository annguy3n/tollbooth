"""Injected time: production uses SystemClock; tests use FakeClock (tests/fake_clock.py)."""

import asyncio
import time
from contextlib import AbstractAsyncContextManager
from typing import Protocol

type Seconds = float


class Clock(Protocol):
    def monotonic(self) -> Seconds:
        """For durations and in-process deadlines: never jumps."""
        ...

    def now(self) -> Seconds:
        """Wall-clock time (Unix seconds), for deadlines that must survive a restart."""
        ...

    async def sleep(self, seconds: Seconds) -> None: ...

    def timeout(self, seconds: Seconds) -> AbstractAsyncContextManager[object]:
        """Raise TimeoutError if the block runs longer than `seconds` of this clock's time."""
        ...


class SystemClock:
    def monotonic(self) -> Seconds:
        return time.monotonic()

    def now(self) -> Seconds:
        return time.time()

    async def sleep(self, seconds: Seconds) -> None:
        await asyncio.sleep(seconds)

    def timeout(self, seconds: Seconds) -> AbstractAsyncContextManager[object]:
        return asyncio.timeout(seconds)
