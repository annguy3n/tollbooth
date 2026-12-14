"""Task budgets: one ledger per task, shared by all of its subagents.

Synchronous and free of I/O, so every method is atomic on the event loop: the budget check and
the hold happen in one step, with no await between them.
"""

import itertools
from dataclasses import dataclass, field

from tollbooth.errors import TaskLimitReached, TaskNotFound, UnknownHold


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


@dataclass(slots=True, frozen=True)
class AgentsRefused:
    """This agent would be new, and the task (or the whole service) has its maximum already."""

    agents: int
    max_agents: int
    service_wide: bool = False  # the cap across all tasks, with no idle task left to evict


type Reservation = Hold | BudgetRefused | AgentsRefused


@dataclass(slots=True, frozen=True)
class Caps:
    """Bounds on what the service keeps (I8). Reaching one is explicit, never silent growth."""

    max_tasks: int = 1000  # creating one more evicts the oldest task with nothing reserved
    max_agents_per_task: int = 1000  # new agents are refused; known ones are still served
    # Agent ids across all tasks: one more evicts the oldest idle task, the caller's excepted.
    max_agents_total: int = 100_000
    max_in_flight: int = 500  # backend calls running at once
    max_scenario_runs: int = 2  # scenario runs at once

    def __post_init__(self) -> None:
        if min(self.max_tasks, self.max_agents_per_task, self.max_in_flight) < 1:
            raise ValueError("max_tasks, max_agents_per_task and max_in_flight must be at least 1")
        if self.max_agents_total < 1:
            raise ValueError("max_agents_total must be at least 1")
        if self.max_scenario_runs < 0:
            raise ValueError("max_scenario_runs cannot be negative")


@dataclass(slots=True)
class _Task:
    budget: int
    spent: int = 0
    held: int = 0
    spent_by_agent: dict[str, int] = field(default_factory=dict)
    agents: set[str] = field(default_factory=set)  # every agent that has reserved budget here


class Ledger:
    def __init__(self, caps: Caps | None = None) -> None:
        self._caps = caps or Caps()
        self._tasks: dict[str, _Task] = {}
        self._holds: dict[int, Hold] = {}
        self._ids = itertools.count(1)
        self.agents_total = 0  # agent ids remembered across all tasks

    def create(self, budget: int) -> TaskSnapshot:
        if budget <= 0:
            raise ValueError(f"budget must be positive, got {budget}")
        if len(self._tasks) >= self._caps.max_tasks and not self._evict_oldest_idle():
            raise TaskLimitReached(
                f"the service holds its maximum of {self._caps.max_tasks} tasks and every "
                "one has budget reserved; try again shortly"
            )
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
        if agent_id not in task.agents:
            if len(task.agents) >= self._caps.max_agents_per_task:
                return AgentsRefused(len(task.agents), self._caps.max_agents_per_task)
            while self.agents_total >= self._caps.max_agents_total:
                if not self._evict_oldest_idle(keep=task_id):
                    return AgentsRefused(self.agents_total, self._caps.max_agents_total, True)
            task.agents.add(agent_id)
            self.agents_total += 1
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

    def _evict_oldest_idle(self, keep: str | None = None) -> bool:
        """Drop the oldest task with nothing reserved, and its agent ids. False if there is none.

        Oldest first: dicts keep insertion order. A task with budget reserved has a call in
        flight or a promise outstanding, and its hold must still be able to settle.
        """
        for key, task in self._tasks.items():
            if task.held == 0 and key != keep:
                self.agents_total -= len(task.agents)
                del self._tasks[key]
                return True
        return False

    def _task(self, task_id: str) -> _Task:
        try:
            return self._tasks[task_id]
        except KeyError as exc:
            raise TaskNotFound(f"no task {task_id!r}") from exc
