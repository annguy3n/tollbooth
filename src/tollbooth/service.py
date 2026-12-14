"""Admission: decide, run the call on the backend, settle. The only place a hold is opened."""

from dataclasses import dataclass

from tollbooth.backend import Backend
from tollbooth.clock import Clock, Seconds
from tollbooth.errors import TransportError
from tollbooth.ledger import BudgetRefused, Ledger, TaskSnapshot
from tollbooth.refusals import Refusal, backend_failed, budget_exhausted


@dataclass(slots=True, frozen=True)
class Admitted:
    task: TaskSnapshot
    agent_id: str
    cost: int
    consumed: int


type CallResult = Admitted | Refusal


class Admission:
    def __init__(
        self, ledger: Ledger, backend: Backend, clock: Clock, *, call_timeout_s: Seconds = 5.0
    ) -> None:
        self._ledger = ledger
        self._backend = backend
        self._clock = clock
        self._call_timeout_s = call_timeout_s

    async def call(self, task_id: str, agent_id: str, cost: int) -> CallResult:
        reservation = self._ledger.reserve(task_id, agent_id, cost)
        if isinstance(reservation, BudgetRefused):
            return budget_exhausted(reservation.task, cost)
        consumed, failure = 0, None
        try:
            async with self._clock.timeout(self._call_timeout_s):
                # shortcut: clamps an overrun to the hold; slice 3 cancels the call at the hold
                # and answers estimate_exceeded instead.
                consumed = max(0, min(await self._backend.run(cost), cost))
        except TimeoutError:
            failure = f"no answer within {self._call_timeout_s:g} s"
        except TransportError as exc:
            failure = str(exc)
        finally:
            # Runs on success, failure and cancellation alike: the hold is released exactly once.
            self._ledger.settle(reservation, consumed)
        task = self._ledger.snapshot(task_id)
        if failure is not None:
            return backend_failed(task, cost, failure)
        return Admitted(task, agent_id, cost, consumed)
