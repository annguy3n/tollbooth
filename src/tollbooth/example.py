"""Example slice in the house style. Delete it and tests/test_example.py once real code lands.

- Seams (Clock, Transport) are Protocols injected by the caller.
- Expected failures are structured results, so one bad probe never cancels its siblings.
- Concurrency is owned by a TaskGroup; deadlines go through the injected clock.
"""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from tollbooth.clock import Clock, Seconds
from tollbooth.errors import TransportError


class Transport(Protocol):
    async def ping(self, name: str) -> None: ...


@dataclass(slots=True, frozen=True)
class Heartbeat:
    name: str
    latency: Seconds


@dataclass(slots=True, frozen=True)
class ProbeFailed:
    name: str
    reason: str


type ProbeResult = Heartbeat | ProbeFailed


async def probe(name: str, transport: Transport, clock: Clock, *, budget: Seconds) -> ProbeResult:
    start = clock.monotonic()
    try:
        async with clock.timeout(budget):
            await transport.ping(name)
    except TimeoutError:
        return ProbeFailed(name, f"timed out after {budget}s")
    except TransportError as exc:
        return ProbeFailed(name, str(exc))
    return Heartbeat(name, clock.monotonic() - start)


async def probe_all(
    names: Iterable[str], transport: Transport, clock: Clock, *, budget: Seconds
) -> list[ProbeResult]:
    """Probe every name concurrently; results keep input order."""
    async with asyncio.TaskGroup() as tg:
        tasks = [tg.create_task(probe(name, transport, clock, budget=budget)) for name in names]
    return [task.result() for task in tasks]
