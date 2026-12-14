"""Refusals a model can act on: why (kind), the numbers behind it, and what to do next."""

from dataclasses import dataclass
from enum import StrEnum

from tollbooth.clock import Seconds
from tollbooth.ledger import TaskSnapshot


class Kind(StrEnum):
    """Why the call was refused."""

    RATE_LIMITED = "rate_limited"
    TOO_EARLY = "too_early"
    OVERLOADED = "overloaded"
    BUDGET_EXHAUSTED = "budget_exhausted"
    COST_TOO_LARGE = "cost_too_large"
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
class PromiseInfo:
    """The reservation behind a `promise` retry: come back inside the window and get in."""

    id: str
    expires_in_s: Seconds
    cost: int


@dataclass(slots=True, frozen=True)
class PreviousPromise:
    """A promise this caller held and lost, reported on its next contact."""

    id: str
    outcome: str  # "expired" | "forfeited"
    late_by_s: Seconds | None = None


@dataclass(slots=True, frozen=True)
class Refusal:
    kind: Kind
    message: str
    numbers: dict[str, int | float]
    retry_after_s: Seconds | None
    retry_after_kind: RetryKind
    next_steps: tuple[NextStep, ...]
    promise: PromiseInfo | None = None
    previous_promise: PreviousPromise | None = None

    def __post_init__(self) -> None:
        if not self.numbers:
            raise ValueError("a refusal must carry numbers")
        if not self.next_steps:
            raise ValueError("a refusal must carry next_steps")
        if (self.retry_after_s is None) != (self.retry_after_kind is RetryKind.NONE):
            raise ValueError("retry_after_s is null exactly when retry_after_kind is none")
        if (self.promise is None) != (self.retry_after_kind is not RetryKind.PROMISE):
            raise ValueError("a promise is attached exactly when retry_after_kind is promise")


_BACKEND_RETRY_HINT: Seconds = 1.0


def budget_exhausted(
    task: TaskSnapshot, cost: int, previous: PreviousPromise | None = None
) -> Refusal:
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
    return Refusal(
        Kind.BUDGET_EXHAUSTED, message, numbers, None, RetryKind.NONE, steps, None, previous
    )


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


_RESEND = "Resend the same request; it will be admitted."


def rate_limited(
    cost: int,
    wait: Seconds,
    limit: float,
    queued_units_ahead: int,
    promise: PromiseInfo,
    previous: PreviousPromise | None,
) -> Refusal:
    return Refusal(
        Kind.RATE_LIMITED,
        f"Backend capacity is committed to earlier callers for the next {wait:.2f} s. "
        "A slot and the budget for this call are reserved for you.",
        {
            "cost": cost,
            "limit_units_per_s": limit,
            "queued_units_ahead": queued_units_ahead,
            "wait_s": wait,
        },
        wait,
        RetryKind.PROMISE,
        (NextStep("wait_then_retry", _RESEND, wait),),
        promise,
        previous,
    )


def too_early(cost: int, remaining_wait: Seconds, promise: PromiseInfo) -> Refusal:
    return Refusal(
        Kind.TOO_EARLY,
        f"You hold a reserved slot that opens in {remaining_wait:.2f} s. "
        "Nothing was lost by asking early.",
        {"cost": cost, "promised_cost": promise.cost, "remaining_wait_s": remaining_wait},
        remaining_wait,
        RetryKind.PROMISE,
        (NextStep("wait_then_retry", _RESEND, remaining_wait),),
        promise,
    )


def overloaded(
    cost: int, wait: Seconds, max_wait: Seconds, limit: float, previous: PreviousPromise | None
) -> Refusal:
    hint = wait - max_wait
    return Refusal(
        Kind.OVERLOADED,
        f"The queue is too long: this call would wait {wait:.1f} s and the longest wait that "
        f"can be promised is {max_wait:g} s. Nothing was reserved. In about {hint:.1f} s the "
        "queue should be short enough to ask again; that is an estimate.",
        {"cost": cost, "wait_needed_s": wait, "max_wait_s": max_wait, "limit_units_per_s": limit},
        hint,
        RetryKind.HINT,
        (
            NextStep("wait_then_retry", "Ask again; admission is not guaranteed.", hint),
            NextStep("narrow_query", "A cheaper query needs a shorter slot and may fit sooner."),
            NextStep("report_upward", "If the work is urgent, tell the parent agent."),
        ),
        None,
        previous,
    )


def cost_too_large(cost: int, max_cost: int, previous: PreviousPromise | None) -> Refusal:
    return Refusal(
        Kind.COST_TOO_LARGE,
        f"A single call may cost at most {max_cost} units; you asked for {cost}. "
        "Waiting will not change this.",
        {"cost": cost, "max_cost": max_cost},
        None,
        RetryKind.NONE,
        (
            NextStep("narrow_query", f"Split or narrow the query to {max_cost} units or less."),
            NextStep("report_upward", "Tell the parent agent the query is too large to run."),
        ),
        None,
        previous,
    )
