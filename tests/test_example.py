import asyncio

from fake_clock import FakeClock

from tollbooth.errors import TransportError
from tollbooth.example import Heartbeat, ProbeFailed, probe_all


class FakeTransport:
    """In-memory transport with injectable latency and faults."""

    def __init__(
        self, clock: FakeClock, latency: dict[str, float], failing: frozenset[str] = frozenset()
    ) -> None:
        self._clock = clock
        self._latency = latency
        self._failing = failing

    async def ping(self, name: str) -> None:
        await self._clock.sleep(self._latency.get(name, 0.0))
        if name in self._failing:
            raise TransportError(f"{name} refused connection")


async def test_probes_run_concurrently() -> None:
    clock = FakeClock()
    transport = FakeTransport(clock, {"a": 1.0, "b": 1.0, "c": 1.0})

    task = asyncio.create_task(probe_all(["a", "b", "c"], transport, clock, budget=5.0))
    await clock.advance(1.0)

    # A sequential implementation would still be waiting on "b" here.
    assert task.done()
    assert task.result() == [Heartbeat("a", 1.0), Heartbeat("b", 1.0), Heartbeat("c", 1.0)]


async def test_partial_failures_are_results_not_exceptions() -> None:
    clock = FakeClock()
    transport = FakeTransport(clock, {"ok": 1.0, "hung": 60.0}, failing=frozenset({"down"}))

    task = asyncio.create_task(probe_all(["ok", "down", "hung"], transport, clock, budget=2.0))
    await clock.advance(2.0)

    assert task.result() == [
        Heartbeat("ok", 1.0),
        ProbeFailed("down", "down refused connection"),
        ProbeFailed("hung", "timed out after 2.0s"),
    ]
