"""Admission: decide, run the call on the backend, settle. The only place a hold is opened."""

from dataclasses import dataclass

from tollbooth.backend import Backend
from tollbooth.clock import Clock, Seconds
from tollbooth.controller import Controller, LoopParams
from tollbooth.errors import TransportError
from tollbooth.gate import Gate, Limits
from tollbooth.ledger import Ledger, TaskSnapshot
from tollbooth.refusals import Refusal, backend_failed, estimate_exceeded, too_many_in_flight


@dataclass(slots=True, frozen=True)
class Admitted:
    task: TaskSnapshot
    agent_id: str
    cost: int
    consumed: int


type CallResult = Admitted | Refusal


class Admission:
    def __init__(
        self,
        ledger: Ledger,
        backend: Backend,
        clock: Clock,
        *,
        limits: Limits | None = None,
        loop: LoopParams | None = None,
        call_timeout_s: Seconds = 5.0,
        max_in_flight: int = 500,
    ) -> None:
        limits = limits or Limits()
        self._ledger = ledger
        self._gate = Gate(ledger, limits)
        self._loop = Controller(loop or LoopParams(), limits.limit_units_per_s)
        self._backend = backend
        self._clock = clock
        self._call_timeout_s = call_timeout_s
        self._max_in_flight = max_in_flight
        self.in_flight = 0  # backend calls running now

    @property
    def limit(self) -> float:
        """The limit now in force, in units per second."""
        return self._gate.limit

    def task(self, task_id: str) -> TaskSnapshot:
        """The task's ledger as of now: expired promises no longer hold budget."""
        self._gate.sweep(self._clock.monotonic())
        return self._ledger.snapshot(task_id)

    async def call(self, task_id: str, agent_id: str, cost: int) -> CallResult:
        if self.in_flight >= self._max_in_flight:
            # Fail fast, before anything is reserved: no queue forms behind a full backend.
            return too_many_in_flight(self.in_flight, self._max_in_flight)
        now = self._clock.monotonic()
        # The feedback loop has no task of its own: the first call after a window ends closes it.
        limit = self._loop.advance(now)
        if limit != self._gate.limit:
            self._gate.set_limit(now, limit)
        reservation = self._gate.decide(now, task_id, agent_id, cost)
        if isinstance(reservation, Refusal):
            return reservation
        self._loop.admitted(cost)
        consumed, exceeded, failure = 0, False, None
        self.in_flight += 1
        try:
            async with self._clock.timeout(self._call_timeout_s):
                ran = await self._backend.run(cost)
                # The hold is a hard cap whatever the backend reports.
                consumed, exceeded = max(0, min(ran.consumed, cost)), ran.exceeded
        except TimeoutError:
            failure = f"no answer within {self._call_timeout_s:g} s"
        except TransportError as exc:
            failure = str(exc)
        finally:
            # Runs on success, failure and cancellation alike: the hold is released exactly once.
            self.in_flight -= 1
            self._ledger.settle(reservation, consumed)
        self._loop.completed(self._clock.monotonic() - now)  # not reached on cancellation
        task = self._ledger.snapshot(task_id)
        if failure is not None:
            return backend_failed(task, cost, failure)
        if exceeded:
            return estimate_exceeded(task, cost)
        return Admitted(task, agent_id, cost, consumed)
