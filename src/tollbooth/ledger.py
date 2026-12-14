"""Task budgets: one ledger per task, shared by all of its subagents.

Synchronous and free of I/O, so every method is atomic on the event loop: the budget check and
the hold happen in one step, with no await between them.
"""

import itertools
from dataclasses import dataclass, field

from tollbooth.errors import TaskNotFound, UnknownHold


@dataclass(slots=True, frozen=True)
class TaskSnapshot:
    task_id: str
    budget: int
    spent: int
    held: int
    spent_by_agent: dict[str, int]

    @property
    def remaining(self) -> int:
        return self.budget - self.spent - self.held


@dataclass(slots=True, frozen=True)
class Hold:
    """Budget set aside for one call: the most that call may be charged."""

    hold_id: int
    task_id: str
    agent_id: str
    cost: int


@dataclass(slots=True, frozen=True)
class BudgetRefused:
    task: TaskSnapshot
    cost: int


type Reservation = Hold | BudgetRefused


@dataclass(slots=True)
class _Task:
    budget: int
    spent: int = 0
    held: int = 0
    spent_by_agent: dict[str, int] = field(default_factory=dict)


class Ledger:
    def __init__(self) -> None:
        self._tasks: dict[str, _Task] = {}
        self._holds: dict[int, Hold] = {}
        self._ids = itertools.count(1)

    def create(self, budget: int) -> TaskSnapshot:
        if budget <= 0:
            raise ValueError(f"budget must be positive, got {budget}")
        task_id = f"t_{next(self._ids)}"
        self._tasks[task_id] = _Task(budget)
        return self.snapshot(task_id)

    def require(self, task_id: str) -> None:
        """Raise TaskNotFound unless the task exists."""
        self._task(task_id)

    def snapshot(self, task_id: str) -> TaskSnapshot:
        task = self._task(task_id)
        return TaskSnapshot(task_id, task.budget, task.spent, task.held, dict(task.spent_by_agent))

    def reserve(self, task_id: str, agent_id: str, cost: int) -> Reservation:
        """Hold `cost` for one call, or refuse: strict, `spent + held + cost <= budget`."""
        if cost <= 0:
            raise ValueError(f"cost must be positive, got {cost}")
        task = self._task(task_id)
        if task.spent + task.held + cost > task.budget:
            return BudgetRefused(self.snapshot(task_id), cost)
        task.held += cost
        hold = Hold(next(self._ids), task_id, agent_id, cost)
        self._holds[hold.hold_id] = hold
        return hold

    def settle(self, hold: Hold, consumed: int) -> None:
        """Release the hold: charge what the call consumed, refund the rest."""
        if not 0 <= consumed <= hold.cost:
            raise ValueError(f"consumed must be within 0..{hold.cost}, got {consumed}")
        if self._holds.pop(hold.hold_id, None) is None:
            raise UnknownHold(f"hold {hold.hold_id} was already released")
        task = self._task(hold.task_id)
        task.held -= hold.cost
        task.spent += consumed
        if consumed:
            task.spent_by_agent[hold.agent_id] = (
                task.spent_by_agent.get(hold.agent_id, 0) + consumed
            )

    def _task(self, task_id: str) -> _Task:
        try:
            return self._tasks[task_id]
        except KeyError as exc:
            raise TaskNotFound(f"no task {task_id!r}") from exc
