"""Refusals a model can act on: why (kind), the numbers behind it, and what to do next."""

from dataclasses import dataclass
from enum import StrEnum

from tollbooth.clock import Seconds
from tollbooth.ledger import TaskSnapshot


class Kind(StrEnum):
    """Why the call was refused."""

    BUDGET_EXHAUSTED = "budget_exhausted"
    BACKEND_FAILED = "backend_failed"


class RetryKind(StrEnum):
    """What the `retry_after_s` next to it is worth."""

    PROMISE = "promise"  # a slot and the budget are reserved
    HINT = "hint"  # a best estimate, not guaranteed
    NONE = "none"  # waiting will not help


@dataclass(slots=True, frozen=True)
class NextStep:
    action: str
    detail: str
    after_s: Seconds | None = None


@dataclass(slots=True, frozen=True)
class Refusal:
    kind: Kind
    message: str
    numbers: dict[str, int | float]
    retry_after_s: Seconds | None
    retry_after_kind: RetryKind
    next_steps: tuple[NextStep, ...]

    def __post_init__(self) -> None:
        if not self.numbers:
            raise ValueError("a refusal must carry numbers")
        if not self.next_steps:
            raise ValueError("a refusal must carry next_steps")
        if (self.retry_after_s is None) != (self.retry_after_kind is RetryKind.NONE):
            raise ValueError("retry_after_s is null exactly when retry_after_kind is none")


_BACKEND_RETRY_HINT: Seconds = 1.0


def budget_exhausted(task: TaskSnapshot, cost: int) -> Refusal:
    numbers: dict[str, int | float] = {
        "cost": cost,
        "budget": task.budget,
        "spent": task.spent,
        "held": task.held,
        "remaining": task.remaining,
    }
    report = NextStep(
        "report_upward", "Tell the parent agent the task budget is used up; retrying will not help."
    )
    if task.remaining == 0:
        in_flight = (
            f" ({task.held} of them are reserved by calls still in flight)" if task.held else ""
        )
        message = (
            f"The task's budget is empty: all {task.budget} units are spent or reserved"
            f"{in_flight}. No call of any size can be admitted for this task now."
        )
        steps: tuple[NextStep, ...] = (report,)
    else:
        message = (
            f"The task's budget cannot cover this call: {task.remaining} units remain "
            f"and you asked for {cost}."
        )
        narrow = NextStep(
            "narrow_query",
            f"A query that needs {task.remaining} units or less would pass the budget check now.",
        )
        steps = (narrow, report)
    return Refusal(Kind.BUDGET_EXHAUSTED, message, numbers, None, RetryKind.NONE, steps)


def backend_failed(task: TaskSnapshot, cost: int, failure: str) -> Refusal:
    return Refusal(
        Kind.BACKEND_FAILED,
        f"The call was admitted but the backend failed ({failure}). Nothing was charged; "
        f"the {cost} reserved units are back in the budget. The retry time is an estimate.",
        {"cost": cost, "charged": 0, "remaining": task.remaining},
        _BACKEND_RETRY_HINT,
        RetryKind.HINT,
        (
            NextStep(
                "wait_then_retry",
                "Resend the same request; admission is not guaranteed.",
                _BACKEND_RETRY_HINT,
            ),
            NextStep("report_upward", "If it keeps failing, tell the parent agent."),
        ),
    )
